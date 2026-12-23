"""All schedule sources share this execution lifecycle. Chat sessions stay separate."""
import asyncio
from datetime import datetime
import json
from pathlib import Path
from typing import Any, Dict

from .models import ScheduleDefinition
from .provider_models import _resolve_model_for_backend


class TaskRunner:
    def __init__(self, base_dir, config, execution_log):
        self.base_dir = base_dir
        self.defaults = config.get("defaults", {})
        self.notifications = config.get("notifications", {})
        self.execution_log = execution_log

    async def recover(self, schedule):
        if schedule.task.github_result_receipts:
            from .github_result_receipts import GitHubResultReceipts
            await GitHubResultReceipts(schedule).retry_pending()

    async def _execute_triggered_schedule(self, schedule, trigger_data, trigger):
        # Capture the original trigger: YAML reload may replace the engine
        # while this task is running. Ack only after all execution retries.
        outcome = None
        from contextlib import nullcontext
        observation = nullcontext()
        try:
            if schedule.trigger.type.value == "teams_file":
                from .review_hooks import observe_run
                observation = observe_run(trigger, trigger_data)
            with observation:
                outcome = await self._execute_schedule(schedule, trigger_data)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            outcome = False
            print(f"  Task {schedule.name} dispatch failed: {exc}")
        finally:
            try:
                await asyncio.to_thread(trigger.finish, outcome)
            except Exception as exc:
                print(f"  Queue acknowledgment failed for {schedule.name}: {exc}")

    async def _execute_schedule(
        self, schedule: ScheduleDefinition, trigger_data: Dict[str, Any], reply=None
    ):
        receipts = None
        if schedule.task.github_result_receipts:
            from .github_result_receipts import GitHubResultReceipts
            receipts = GitHubResultReceipts(schedule)
        path = receipts.begin(trigger_data) if receipts else None
        try:
            return await self._execute_schedule_body(schedule, trigger_data, receipts, path, reply)
        except BaseException:
            if receipts:
                receipts.defer(path, "interrupted")
            raise

    async def _execute_schedule_body(
        self, schedule, trigger_data, receipts=None, receipt_path=None, reply=None
    ):
        """Execute a scheduled task and handle notifications."""
        start_time = datetime.now()
        run_id = self.execution_log.record_start(schedule.name, start_time)
        try:
            return await self._run(schedule, trigger_data, receipts, receipt_path, reply, start_time, run_id)
        except BaseException as exc:
            self.execution_log.record_end(run_id, success=False, error=type(exc).__name__)
            raise

    async def _run(self, schedule, trigger_data, receipts, receipt_path, reply, start_time, run_id):
        decision = None

        # Build template variables
        template_vars = {
            "today": datetime.now().strftime("%Y-%m-%d"),
            "now": datetime.now().isoformat(),
            "trigger_time": start_time.isoformat(),
        }
        # Add trigger data with "trigger." prefix for template access
        for key, value in trigger_data.items():
            template_vars[f"trigger.{key}"] = value
            template_vars[key] = value  # Also available without prefix

        # Resolve template variables in task params
        resolved_params = {}
        for key, value in schedule.task.params.items():
            if isinstance(value, str):
                for tvar, tval in template_vars.items():
                    value = value.replace(f"{{{{{tvar}}}}}", str(tval))
            resolved_params[key] = value

        # Determine backend/model (schedule > defaults > backend default)
        backend = (
            schedule.task.backend
            or self.defaults.get("backend")
            or self.defaults.get("default_backend")
            or "codex"
        )
        model = _resolve_model_for_backend(
            backend=backend,
            schedule_model=schedule.task.model,
            default_model=self.defaults.get("model"),
        )
        effort = schedule.task.effort or self.defaults.get("effort")

        success = False
        error_msg = None
        iterations = 0
        last_response = ""
        retries = 0
        deferred = False
        action_details = {}

        timeout_minutes = schedule.timeout_minutes or self.defaults.get(
            "timeout_minutes", 60
        )
        print(f"  Timeout: {timeout_minutes} minutes")

        while retries <= schedule.retry.max_retries:
            try:
                if schedule.task.task_type in {"personal_agent", "local_command"}:
                    from .agent_executor import run_process
                    decision = await run_process(schedule.task, self.base_dir, timeout_minutes * 60)
                    success, iterations, error_msg = True, 1, None
                    # Legacy success templates may be group webhooks. Never give
                    # them a PA summary or the personal delivery destination.
                    last_response = "Personal agent completed" if decision else "Local command completed"
                elif schedule.task.task_type == "inline":
                    # Inline task: direct prompt execution
                    result = await asyncio.wait_for(
                        self._execute_inline(
                            schedule,
                            model,
                            template_vars,
                            effort=effort,
                            backend=backend,
                        ),
                        timeout=timeout_minutes * 60,
                    )
                    success = result["success"]
                    last_response = result.get("response_text", "")
                    iterations = result.get("turns_used", 0)
                    action_details = {key: result[key] for key in
                                      ("action_state", "session_id", "action_checkpoint") if key in result}
                    if result.get("deferred"):
                        deferred = True
                        error_msg = result.get("error", "Agent Error: ACTION_PENDING")
                        print(f"  Actions pending; retaining inbox message. {result.get('action_checkpoint', '')}")
                        break
                    if not success:
                        error_msg = result.get("error", "Inline task failed")
                else:
                    # Standard task: use existing run_long_task()
                    result = await asyncio.wait_for(
                        self._execute_standard(
                            schedule,
                            model,
                            resolved_params,
                            effort=effort,
                            backend=backend,
                        ),
                        timeout=timeout_minutes * 60,
                    )
                    success = result["success"]
                    last_response = result.get("last_response", "")
                    iterations = result.get("iterations", 0)
                    if not success:
                        error_msg = "Task completed but success conditions not met"

                if decision is None and success and not str(last_response or "").strip():
                    success = False
                    error_msg = (
                        "Task completed without final response text; "
                        "refusing to send a blank success notification"
                    )
                    print(f"  Task {schedule.name}: {error_msg}")

                response_error = _detect_agent_error_response(last_response)
                if decision is None and success and response_error:
                    success = False
                    error_msg = response_error
                    print(f"  Task {schedule.name}: {error_msg}")

                if success:
                    break

            except asyncio.TimeoutError:
                error_msg = f"Task timed out after {timeout_minutes} minutes"
                print(f"  Task {schedule.name}: {error_msg}")
                if schedule.task.action_prompt:
                    from .review_hooks import timeout_outcome
                    action_details, deferred, error_msg = timeout_outcome(schedule, template_vars, error_msg)
                    if deferred:
                        break

            except Exception as e:
                error_msg = str(e)
                print(f"  Task {schedule.name} failed: {e}")

            retries += 1
            if retries <= schedule.retry.max_retries:
                delay = schedule.retry.retry_delay_minutes * 60
                print(f"  Retrying in {schedule.retry.retry_delay_minutes} minutes...")
                await asyncio.sleep(delay)

        if deferred:
            from .review_observation import observe
            observe("deferred")
            # None tells TeamsFileTrigger.finish to retain the inbox input.
            # Its next normal dispatch resumes the checkpoint, not the review.
            self.execution_log.record_end(run_id, success=False, iterations=iterations,
                                          error=error_msg, details=action_details)
            return None

        if receipts:
            from . import review_observation as monitor
            monitor.observe("verifying", monitor.failure_kind(error_msg))
            visible = await receipts.finish(receipt_path, success, error_msg)
            if not visible:
                success = False
                error_msg = (error_msg or "No verified PR review outcome") + "; check PR status comment/result-receipts journal"

        if schedule.trigger.type.value == "teams_file":
            from . import review_observation as monitor
            monitor.observe("finalizing" if success else "failed",
                            "" if success else monitor.failure_kind(error_msg))

        # Calculate duration
        end_time = datetime.now()
        duration = end_time - start_time
        duration_str = str(duration).split(".")[0]  # Remove microseconds

        if success and decision:
            from .agent_executor import deliver_outputs
            action_details.update(await deliver_outputs(schedule, decision, self.notifications))
        if success:
            error_msg = None

        # Build notification context
        today_str = datetime.now().strftime("%Y-%m-%d")
        notification_context = {
            "task_name": schedule.task.name or "inline_task",
            "schedule_name": schedule.name,
            "duration": duration_str,
            "iterations": iterations,
            # 20000 chars (~10k 中文) covers a thorough Opus PR review.
            # Feishu interactive cards comfortably handle this size.
            "last_response": last_response[:20000],
            "status": "SUCCESS" if success else "FAILED",
            "error": error_msg or "",
            "date": today_str,
            "today": today_str,
            **resolved_params,
        }
        # Add trigger data to notification context
        for key, value in trigger_data.items():
            notification_context[key] = str(value)

        if reply is not None:
            # A manual chat result returns to the invoking chat only.
            await reply(success, last_response, error_msg)
        elif not success or decision is None or decision.should_notify:
            notifications = schedule.notifications_on_success if success else schedule.notifications_on_failure
            if notifications:
                sent = await self._send_notifications(notifications, notification_context)
                action_details["notification"] = "sent" if sent else "failed"
        self.execution_log.record_end(run_id, success=success, iterations=iterations,
                                      error=error_msg, details=action_details)
        return success

    async def _execute_standard(
        self,
        schedule: ScheduleDefinition,
        model: str | None,
        resolved_params: Dict[str, Any],
        effort: str | None = None,
        backend: str = "codex",
    ) -> Dict[str, Any]:
        """Execute a standard task via run_long_task()."""
        max_iters = schedule.task.max_iterations or self.defaults.get(
            "max_iterations", 10
        )
        project_dir = Path(schedule.task.project_dir).resolve()
        project_dir.mkdir(parents=True, exist_ok=True)

        print(f"  Executing standard task: {schedule.task.name}")
        print(f"  Project dir: {project_dir}")
        print(
            f"  Backend: {backend}, Model: {model or '(backend default)'}, "
            f"Max iterations: {max_iters}, Effort: {effort or 'default'}"
        )

        from long_run_executor import run_long_task
        success = await run_long_task(
            task_name=schedule.task.name,
            task_params=resolved_params,
            project_dir=project_dir,
            model=model,
            max_iterations=max_iters,
            resume=False,
            effort=effort,
            backend=backend,
        )

        # Read state file for last_response
        last_response = ""
        iterations = 0
        task_name = Path(schedule.task.name).name
        state_file = project_dir / f"{task_name}_state.json"
        if state_file.exists():
            try:
                with open(state_file) as f:
                    state_data = json.load(f)
                last_response = state_data.get("last_response", "")
                iterations = state_data.get("iteration", 0)
            except (json.JSONDecodeError, IOError):
                pass

        return {
            "success": success,
            "last_response": last_response,
            "iterations": iterations,
        }

    async def _execute_inline(
        self,
        schedule: ScheduleDefinition,
        model: str | None,
        template_vars: Dict[str, Any],
        effort: str | None = None,
        backend: str = "codex",
    ) -> Dict[str, Any]:
        """Execute an inline prompt task."""
        prompt = schedule.task.prompt or ""
        action_prompt = schedule.task.action_prompt

        # Resolve template variables in the prompt
        for key, value in template_vars.items():
            prompt = prompt.replace(f"{{{{{key}}}}}", str(value))
            if action_prompt is not None:
                action_prompt = action_prompt.replace(f"{{{{{key}}}}}", str(value))

        max_turns = schedule.task.max_turns or 3
        project_dir = Path(schedule.task.project_dir).resolve()
        project_dir.mkdir(parents=True, exist_ok=True)

        from .inline_executor import run_inline_task
        from .action_queue import queue_identity
        job_id, policy = queue_identity(schedule, template_vars)
        return await run_inline_task(
            prompt=prompt,
            project_dir=project_dir,
            model=model,
            max_turns=max_turns,
            effort=effort,
            backend=backend,
            action_prompt=action_prompt,
            action_lock_file=schedule.task.action_lock_file,
            pr_context=schedule.task.pr_context,
            github_account=schedule.task.github_account,
            codex_api_key_file=schedule.task.codex_api_key_file,
            pr_matches_json=template_vars.get("matches_json"),
            batch_metadata={key: template_vars.get(key) for key in ("message_id", "chat_id")},
            action_job_id=job_id,
            action_policy=policy,
        )

    async def _send_notifications(self, notifications, context: Dict[str, Any]):
        from .delivery import send
        return await send(self.notifications, notifications, context)


def _detect_agent_error_response(response: str) -> str | None:
    """Detect synthetic SDK/API error text that should not be a success."""
    text = str(response or "").strip()
    if not text:
        return None
    error_prefixes = (
        "API Error:",
        "SDK Error:",
        "Agent Error:",
    )
    if text.startswith(error_prefixes):
        return text.splitlines()[0][:300]
    return None

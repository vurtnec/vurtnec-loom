"""
Inline Task Executor
====================

Executes lightweight tasks defined directly in schedule YAML,
without requiring a full tasks/{name}/ directory.

Uses the unified AgentClient protocol so the same executor works for
both Claude and Codex backends.
"""

import sys
import time
import asyncio
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Dict

# Add parent directory for imports from the existing codebase
sys.path.insert(0, str(Path(__file__).parent.parent))

from agent_protocol import EventType, create_agent_client
from .action_lock import ActionBusyError, ActionLockTimeout, wait_for_action_lock
from .action_queue import ActionCheckpoint
from .models import PRContextConfig
from .pr_context import PreparationError, prepare_pr_context, recover_pr_context
from .review_observation import observe


async def run_inline_task(
    prompt: str,
    project_dir: Path,
    model: str | None = None,
    max_turns: int = 3,
    effort: str | None = None,
    backend: str = "codex",
    action_prompt: str | None = None,
    action_lock_file: str | Path | None = None,
    pr_context: PRContextConfig | None = None,
    pr_matches_json: str | None = None,
    batch_metadata: dict | None = None,
    github_account: str | None = None,
    codex_api_key_file: str | None = None,
    action_job_id: str | None = None,
    action_policy: str | None = None,
    action_wait_seconds: float = 300,
) -> Dict[str, Any]:
    """
    Execute an inline prompt task.

    Args:
        prompt: The prompt to send to the agent
        project_dir: Working directory for the task
        model: Model to use (backend default if None)
        max_turns: Maximum conversation turns
        effort: Reasoning effort level (low/medium/high/xhigh/max)
        backend: "claude", "codex", "opencode", or "zcode"
        action_prompt: Optional action-only follow-up in the same OpenCode/Codex session
        action_lock_file: Shared OS lock, held only during that follow-up
        pr_context: Optional trusted configuration for pre-model Azure/Git reads
        pr_matches_json: Structured batch from the trigger, never parsed from prompt
        batch_metadata: Original message/chat identifiers for evidence provenance
        action_job_id: Stable Teams-file batch identity for restart-safe actions
        action_policy: Fingerprint of the invoking configuration/input scope
        action_wait_seconds: Bounded lock wait; no action body is retried

    Returns:
        Dict with keys: success, response_text, turns_used
    """
    backend = (backend or "codex").lower().strip()
    if codex_api_key_file is not None and backend != "codex":
        raise ValueError("codex_api_key_file requires Codex")
    if github_account is not None and backend not in {"opencode", "codex"}:
        raise ValueError("GitHub account isolation requires OpenCode/Codex")
    managed_actions = action_prompt is not None or action_lock_file is not None
    if action_job_id and (not managed_actions or not action_policy):
        raise ValueError("Action checkpoints require managed actions and a policy fingerprint")
    if managed_actions and (
        backend not in {"opencode", "codex"}
        or not action_prompt
        or not action_prompt.strip()
        or not action_lock_file
        or not Path(action_lock_file).expanduser().is_absolute()
    ):
        raise ValueError("Managed actions require OpenCode/Codex, an action prompt and an absolute lock file")
    print(f"\n  Inline task: sending prompt ({len(prompt)} chars)")
    print(f"  Backend: {backend}, Model: {model or '(default)'}, Max turns: {max_turns}")

    # Track only the FINAL assistant answer (the tool-free closing message),
    # not the running concatenation of every intermediate thought. Without
    # this, downstream notifications get flooded with "Let me check…" /
    # "Now I'll run…" prose and the actual answer is truncated off.
    final_response = ""
    # Buffer for the message currently being streamed
    current_text = ""
    current_has_tool_use = False
    # Fallback: keep the last non-empty text we saw, in case the run ends
    # without a clean tool-free message (e.g. max_turns exhausted mid-flight).
    last_text_seen = ""
    turns_used = 0
    run_error = ""
    review_response = ""
    completed_response = ""
    saw_result = False
    step_count = 0
    step_has_tool_use = False
    prepared = None
    preparation_seconds = 0.0
    recovery_seconds = 0.0
    recovery_attempted = False
    stream_failed = False
    review_resume_attempts = 0
    permission_rejected = False
    checkpoint = None
    resume_data = None
    claims = ExitStack()
    action_state = "reviewing"

    def _flush_current():
        nonlocal final_response, current_text, current_has_tool_use, last_text_seen
        if current_text:
            last_text_seen = current_text
            if not current_has_tool_use:
                # A pure-text assistant message — treat as the latest final
                # answer. Tool-using messages do not overwrite this; only
                # subsequent tool-free messages do.
                final_response = current_text
        current_text = ""
        current_has_tool_use = False

    async def _receive_response():
        nonlocal current_text, current_has_tool_use, final_response, last_text_seen
        nonlocal run_error, completed_response, saw_result, step_count, step_has_tool_use
        nonlocal stream_failed, permission_rejected
        current_text = final_response = last_text_seen = completed_response = ""
        current_has_tool_use = False
        run_error = ""
        stream_failed = False
        permission_rejected = False
        saw_result = False
        step_count = 0
        step_has_tool_use = False
        async for event in client.receive_events():
            observe("scanning")
            if event.type == EventType.TEXT:
                completed_response = ""
                current_text += event.text or ""
                print(event.text or "", end="", flush=True)
            elif event.type == EventType.TOOL_USE:
                completed_response = ""
                step_has_tool_use = True
                current_has_tool_use = True
                print(f"\n[Tool: {event.tool_name}]", flush=True)
            elif event.type == EventType.TOOL_RESULT:
                completed_response = ""
                step_has_tool_use = True
                # A completed CLI tool may not have emitted a separate start.
                current_has_tool_use = True
                _flush_current()
                if event.is_error:
                    print(f"   [Error] {(event.result_content or '')[:500]}", flush=True)
                    tool_error = str(event.result_content or "").lower()
                    if "permission" in tool_error and any(word in tool_error for word in ("reject", "denied", "deny")):
                        permission_rejected = True
            elif event.type == EventType.SYSTEM:
                boundary = event.metadata.get("event")
                if boundary == "step_start":
                    _flush_current()
                    completed_response = ""
                    step_has_tool_use = False
                elif boundary == "step_finish":
                    step_count += 1
                    completed_response = ""
                    if event.metadata.get("reason") == "stop" and not step_has_tool_use:
                        completed_response = current_text
                    _flush_current()
            elif event.type == EventType.ERROR:
                stream_failed = True
                run_error = str(event.metadata.get("error") or "Unknown error")
                print(f"\n  [Error] {run_error}", flush=True)
            elif event.type == EventType.RESULT:
                saw_result = True
                if event.metadata.get("is_error"):
                    stream_failed = True
                    # Preserve the actual error, never replace it with progress prose.
                    run_error = str(event.metadata.get("error") or run_error or "Agent returned an error")

        _flush_current()
        if not final_response:
            final_response = last_text_seen
        if completed_response:
            final_response = completed_response
        if final_response.strip().startswith(("Agent Error:", "API Error:", "SDK Error:")):
            run_error = run_error or final_response.strip().splitlines()[0][:300]
        if managed_actions and (not saw_result or not completed_response.strip()):
            run_error = run_error or "Agent Error: INCOMPLETE_RESPONSE — no completed agent answer"

    async def _resume_incomplete_review():
        """Bounded continuation before any action, never replay external writes.

        The daemon's original timeout covers these turns too. Explicit agent,
        transport and permission errors retain their cause and fail closed.
        """
        nonlocal review_resume_attempts, turns_used
        while (
            managed_actions
            and run_error == "Agent Error: INCOMPLETE_RESPONSE — no completed agent answer"
            and not stream_failed and not permission_rejected
            and getattr(client, "session_id", None)
            and review_resume_attempts < 2 and turns_used < max_turns
        ):
            review_resume_attempts += 1
            print(f"\n  Review interrupted before final answer; resuming same session ({review_resume_attempts}/2)")
            # Ensure the old CLI has exited before resuming the same session.
            resume_session = client.session_id
            await client.disconnect()
            await client.connect()
            if client.session_id != resume_session:
                raise RuntimeError("Review continuation lost the original session; no action phase")
            await client.send_message(
                "review_execution_phase: review_only\n"
                f"review_resume_attempt: {review_resume_attempts}/2\n"
                "上一轮只读审查在给出完整结论前结束。Python 正在原 session 自动继续，用户无需手动操作。"
                "沿用本 session 原始 PR 范围、规则、资料包和已取得的证据，不重做已完成且版本未变的检查。"
                "核对 PR 当前 refs/commits；有变化则补查受影响部分。完成剩余审查并输出完整最终结论。"
                "如有无法解决的资料、权限或工具问题，明确以 Agent Error: 说明原因，不假装通过。"
                "当前仍未持有操作锁，禁止评论、投票、合并或其他外部写入；不要自行启动执行器或建锁。"
                "完整结论返回后，Python 会自动取得锁并进入后续操作阶段，不要让用户手动说继续。"
            )
            await _receive_response()
            turns_used += step_count or 1

    def _result(success: bool, error: str = ""):
        result = {
            "success": success,
            "response_text": final_response,
            "turns_used": turns_used,
            "session_id": getattr(client, "session_id", None),
            "review_resume_attempts": review_resume_attempts,
            "action_state": action_state,
        }
        if checkpoint is not None:
            result["action_checkpoint"] = str(checkpoint.path)
            if not result["session_id"] and checkpoint.data:
                result["session_id"] = checkpoint.data.get("session_id")
        if error:
            result["error"] = error
        if prepared is not None:
            result["pr_context_dir"] = str(prepared.root)
            result["preparation_seconds"] = preparation_seconds
            result["pr_context_recovery_attempted"] = recovery_attempted
            if recovery_attempted:
                result["recovery_seconds"] = recovery_seconds
        if checkpoint is not None and checkpoint.data and action_state != "waiting":
            checkpoint.save(state="done" if success else "needs_attention", result=result)
            print(f"  Action state: {checkpoint.data['state']}; session {checkpoint.data.get('session_id')}; {checkpoint.path}", flush=True)
        return result

    client = None
    try:
        if action_job_id:
            candidate = ActionCheckpoint(action_lock_file, action_job_id)
            try:
                claims.enter_context(candidate.claim())
            except ActionBusyError:
                return {"success": False, "deferred": True, "action_state": "waiting",
                        "error": "Agent Error: ACTION_PENDING — batch already owned by another executor",
                        "response_text": "本批次仍在另一执行器中处理，保留输入等待。", "turns_used": 0}
            checkpoint = candidate
            runtime = {"backend": backend, "model": model, "project_dir": str(project_dir),
                       "github_account": github_account, "codex_api_key_file": codex_api_key_file}
            if checkpoint.data:
                data = checkpoint.data
                # A completed turn may have crashed before the inbox ack. Do not replay it.
                if (data.get("state") in {"done", "needs_attention"} and data.get("result")
                        and data.get("policy") == action_policy and data.get("runtime") == runtime):
                    return data["result"]
                blocked_reason = None
                if data.get("state") != "waiting":
                    blocked_reason = "上次操作已开始或已失败，需核对回执，禁止自动重放。"
                elif data.get("policy") != action_policy or data.get("runtime") != runtime:
                    blocked_reason = "任务配置、输入范围或运行身份已变化，不能沿用旧授权恢复。"
                elif time.time() - data.get("queued_at", 0) > checkpoint.MAX_AGE_SECONDS:
                    blocked_reason = "等待记录已超过 24 小时，需重新确认任务。"
                elif not data.get("session_id") or not data.get("review_response"):
                    blocked_reason = "检查点缺少原 session 或完整审查结论，禁止开始操作。"
                if blocked_reason:
                    action_state = "needs_attention"
                    final_response = f"Agent Error: ACTION_RECOVERY_BLOCKED — {blocked_reason}"
                    return _result(False, final_response)
                resume_data = data
                action_state = "waiting"
                review_response = final_response = data["review_response"]
                print(f"  Resuming pending actions in session {data['session_id']}; review is not repeated")
        if pr_context is not None and resume_data is None:
            started = time.monotonic()
            prepared = await prepare_pr_context(pr_context, pr_matches_json, batch_metadata)
            preparation_seconds = round(time.monotonic() - started, 3)
            print(f"  PR context: {prepared.manifest['status']} ({preparation_seconds}s); {prepared.root}")
        client_kwargs: Dict[str, Any] = {
            "project_dir": str(project_dir),
            "max_turns": max_turns,
            "effort": effort,
        }
        if model:
            client_kwargs["model"] = model
        if resume_data:
            client_kwargs["resume"] = resume_data["session_id"]
        if backend == "opencode" and managed_actions:
            # Unattended reviews cannot answer interactive directory/tool prompts.
            # Scope the CLI auto-approval flag to this child, not global config.
            client_kwargs["permission_mode"] = "bypassPermissions"
        if github_account is not None:
            client_kwargs["github_account"] = github_account
        if codex_api_key_file is not None:
            client_kwargs["codex_api_key_file"] = codex_api_key_file
        if backend == "codex" and (managed_actions or github_account is not None or codex_api_key_file is not None):
            client_kwargs["exec_transport"] = True
        client = create_agent_client(backend, **client_kwargs)

        await client.connect()
        if resume_data and client.session_id != resume_data["session_id"]:
            action_state = "needs_attention"
            raise RuntimeError("Action recovery lost the reviewed session; no writes allowed")
        review_prompt = (prepared.prompt_instructions() if prepared is not None else "") + prompt
        if managed_actions:
            review_prompt = (
                "review_execution_phase: review_only\n"
                "本次是 Python 管理的两阶段任务，当前阶段只读。按本任务规则完成 PR 审查和版本核对，"
                "在此 session 保留各 PR 的 refs、source/target commits、结论及确认问题。"
                "当前禁止任何 PR 评论、投票、合并、SQL 写入或建锁；操作规则只用于确定审查范围。"
                "输出 Review 结果并明确所有后续操作尚未执行，等待 Python 取得锁后的新入口。\n\n"
                + review_prompt
            )
        elif prepared is not None:
            review_prompt = (
                "review_execution_phase: review_only\n"
                "此入口只授权读取资料和完成 Review；没有 Python 管理的操作阶段。"
                "禁止 PR 评论、投票、SQL 写入或修改资料包。最终说明操作尚未执行。\n\n"
                + review_prompt
            )
        if resume_data is None:
            await client.send_message(review_prompt)
            await _receive_response()
            turns_used += step_count or 1
            await _resume_incomplete_review()
        if (managed_actions and prepared is not None and prepared.recovery_eligible
                and saw_result and completed_response.strip() and not stream_failed):
            # This is still before any lock or external write. A model may have
            # supplemented its own evidence, but only Python can repair the
            # packet, and recovered commits need a new read-only review gate.
            review_response = final_response
            recovery_attempted = True
            started = time.monotonic()
            prepared = await recover_pr_context(pr_context, prepared)
            recovery_seconds = round(time.monotonic() - started, 3)
            preparation_seconds = round(preparation_seconds + recovery_seconds, 3)
            print(f"  PR context recovery: {prepared.manifest['status']} ({recovery_seconds}s); {prepared.root}")
            if not prepared.complete:
                error = "Agent Error: PR_CONTEXT_INCOMPLETE — automatic read recovery exhausted; no action phase"
                final_response = f"{error}\n\n{review_response}"
                return _result(False, error)
            await client.send_message(
                "review_execution_phase: review_only\n"
                "pr_context_recovery: completed\n"
                "Python 已自动补齐本批资料；用户无需执行 Python。当前仍只读，尚未授予操作锁。"
                "读取新资料包核对整批身份、完整性和每个 source/target commit。"
                "对之前未完整审查的 PR，或与先前审查记录不同的 refs/commits，完成审查及关联版本检查；"
                "只复用仍匹配相同 commits 和需求的结论，保留其他未解决问题和限制。"
                "不得因为资料 complete 就认定 Review pass；不得沿用旧资料 incomplete 阻止已验证的恢复。"
                "输出最新完整审查结论，所有操作仍未执行。之后由 Python 自动取得锁并发 actions 入口；"
                "不要让用户手动执行程序，不要自行调用执行器或绕过锁。\n\n"
                + prepared.prompt_instructions()
            )
            await _receive_response()
            turns_used += step_count or 1
            await _resume_incomplete_review()
        if run_error:
            return _result(False, run_error)
        if prepared is not None and not prepared.complete:
            error = "Agent Error: PR_CONTEXT_INCOMPLETE — missing/failed input evidence; no action phase"
            final_response = f"{error}\n\n{final_response}"
            return _result(False, error)

        if managed_actions:
            review_response = final_response
            if not getattr(client, "session_id", None) or not callable(getattr(client, "set_action_lock_fd", None)):
                action_state = "needs_attention"
                return _result(False, "Agent Error: managed actions require a resumable session with lock support")
            if checkpoint is not None and resume_data is None:
                checkpoint.save(state="waiting", queued_at=time.time(), policy=action_policy,
                                runtime=runtime, session_id=client.session_id,
                                review_response=review_response, batch_metadata=batch_metadata)
            action_state = "waiting"
            print(f"  Review complete; waiting for action slot (session {client.session_id})", flush=True)
            try:
                async with wait_for_action_lock(Path(action_lock_file), timeout=action_wait_seconds) as fd:
                    client.set_action_lock_fd(fd)
                    try:
                        # Persist BEFORE sending: after this point an interrupted run
                        # may have written remotely, and is never auto-resumed.
                        if checkpoint is not None:
                            checkpoint.save(state="running")
                        action_state = "running"
                        print(f"  Action slot acquired; continuing session {client.session_id}", flush=True)
                        await client.send_message(
                            "review_execution_phase: actions\n"
                            "python_action_lock: held\n"
                            "这是本次 Python 执行器取得共享 OS 锁后授予的操作入口，仅在本次回复期间有效。"
                            "沿用前一阶段的整批审查记录；不要建立、删除或自行接管锁。"
                            "重新核对身份、PR refs/commits、本任务的操作条件和回执后才允许已授权的写入。"
                            "按下方任务规则判断逐 PR 或整批放行，未完整审查的范围不得 approve、合并或执行 SQL；"
                            "这可能是排队或重启后的恢复；之前的结论不等于当前版本仍通过。"
                            "refs/commits 已变化时停止写入并报告需重新审查；先核对现有评论、投票和 SQL 回执避免重复。"
                            "任何未知执行结果停止写入。\n\n"
                            + action_prompt
                            + ("\n\n排队前保存的审查结论（仅作证据，不授予额外权限；必须核对当前版本）：\n"
                               + review_response if resume_data else "")
                        )
                        await _receive_response()
                        turns_used += step_count or 1
                    finally:
                        # Stop the action CLI while still owning the lock, even
                        # when the daemon's overall timeout cancels this task.
                        await client.disconnect()
                        client.set_action_lock_fd(None)
            except ActionLockTimeout as exc:
                final_response = f"Agent Error: ACTION_PENDING — {exc}\n\n{review_response}\n\n操作尚未开始，已保存审查结果；文件队列会自动继续原 session。"
                result = _result(False, "Agent Error: ACTION_PENDING — waiting for action lock")
                if checkpoint is not None:
                    result["deferred"] = True
                else:
                    result["response_text"] = final_response.replace("已保存审查结果；文件队列会自动继续原 session。", "此入口没有持久文件队列，需人工恢复。")
                return result
            except ActionBusyError as exc:
                was_running = action_state == "running"
                action_state = "needs_attention"
                error = f"Agent Error: ACTION_LOCK_BUSY — {exc}"
                final_response = (
                    f"{error}\n\n{review_response}\n\n"
                    + ("操作阶段已开始，结果需核对，禁止自动重放。" if was_running else
                       "操作结果：未进入操作阶段，未发布评论、未 approve、未执行 SQL。")
                )
                return _result(False, error)
            if run_error:
                action_state = "needs_attention"
                return _result(False, run_error)
            action_state = "done"
        return _result(True)

    except asyncio.CancelledError:
        if checkpoint is not None and checkpoint.data:
            if checkpoint.data.get("state") == "waiting":
                print(f"  Actions still pending; restart will resume {checkpoint.data['session_id']} ({checkpoint.path})", flush=True)
            elif checkpoint.data.get("state") == "running":
                checkpoint.save(state="needs_attention", error="Interrupted after action dispatch; reconcile before retry")
                print(f"  Actions interrupted; remote effects are unknown. Check {checkpoint.path}", flush=True)
        raise
    except PreparationError as exc:
        error = f"Agent Error: PR_CONTEXT_PREPARATION_FAILED — {exc}"
        final_response = error
        if review_response:
            final_response += f"\n\n{review_response}\n\n操作结果：自动补查失败，未进入操作阶段。"
        return _result(False, error)
    except Exception as e:
        action_state = "needs_attention"
        print(f"  Inline task error: {e}")
        _flush_current()
        if not final_response:
            final_response = last_text_seen or review_response
        return _result(False, str(e))

    finally:
        try:
            if client is not None:
                try:
                    await client.disconnect()
                except Exception as e:
                    print(f"  Inline task disconnect error: {e}")
        finally:
            claims.close()

# Personal agents in Loom

Use Python 3.11+ on macOS or Linux with Codex CLI already configured. Copy
[`personal_agent.yaml`](../schedules/_examples/personal_agent.yaml) to the daemon's
schedules directory under a unique name. Keep that name stable across prompt changes.

```yaml
name: reading-list
type: personal_agent
instructions: "Follow official updates on the book series I named. Flag a confirmed publication date."
schedule:
  cron: "0 10 * * *"
  timezone: Asia/Shanghai
  active_weekdays: [1, 2, 3, 4, 5, 6, 7]
  active_hours: ["07:00", "22:00"]
  adaptive: true
timeout_minutes: 18
```

Loom checks local state on its normal poll cycle. Each worker takes the agent's
lock and checks again before starting research. Use a five-field `cron` or
`daily_at: "10:00"`. Weekdays use ISO numbers from Monday (1) to Sunday (7).
Active hours cover one local day, including the start and excluding the end.
The default is all days and `["00:00", "24:00"]`. Without an explicit schedule
Loom uses 08:00 local time, or the beginning of the window if 08:00 is outside it.
Set `CODEX_BIN` to an absolute executable path if Codex is missing from PATH.

The first eligible slot publishes a dated report. Later slots that day check
for changes and append findings to that edition. On restart Loom catches up
only the latest missed slot of the current local day within active hours.
`adaptive: true` (the default) also allows agreed follow-ups, a later check
based on new evidence, and replanning after feedback. Set it to false for
fixed slots only. Missed follow-ups expire without invoking a model.
Manual execution still observes eligibility and the same lock.

## Optional project

Set `project` to an existing directory on the machine running Loom.
Use an absolute path or a path beginning with `~/`. The project can have any
layout. Give each agent a unique schedule name.

```yaml
name: personal_assistant
type: personal_agent
project: ~/projects/my-notes
instructions: "Use my notes when relevant. Tell me about a decision only when something changes it."
compaction: true
timeout_minutes: 18
```

Binding a project adds **two independent capabilities**.

- The worker saves its reports, annotations, follow-ups, evaluation data and
  optional compacted handoff under `<project>/.loom/personal-agents/<name>/`.
  Each new state directory includes its own Git ignore file. Private state is
  local to that directory. A Git pull does not transfer it. Switching the project
  or name selects a different state directory without migrating the old data.
- The agent may call `project_list`, `project_search` and `project_read`. No
  file list, project instructions or document contents are loaded automatically.
  Only set `context_file` if a particular document should always be included.
  The tools are available to research and independent review, and disabled for
  offline replay, compaction, feedback-only planning and public-only passes.

The tools use an isolated stdio MCP server from the Loom installation. Install
the dependencies in `requirements.txt` on the host. Keep `loom_project` free in
the Codex MCP configuration. Listing defaults to one directory. A recursive
listing can filter existing paths by modification time. Search returns the
first literal match per file. Read accepts a line range in UTF-8 files up to
2 MiB. Local sources use `project:///relative/path` references.

The tools skip hidden paths (including all `.loom` directories), links, common
dependency folders and common credential filenames. Filename filters cannot
identify all private content. Choose a trusted directory. Requested excerpts
can reach the model and the local evaluation archive. The agent cannot write
project notes through these tools. Sharing these notes with a chat client does
not enable chat ingestion or message delivery.

On a new host, verify that two named agents sharing one project can read the
same note while keeping separate state. Check that unrelated requests need
no project calls, a local citation survives a follow-up, and a restart finds
each agent's own handoff. The legacy `project_dir` alone does not enable
project tools. Without a binding the worker runs Codex in an empty temporary
directory. Only an explicitly requested `context_file` supplies a local document.

## Data and control

- Generic agents use the prompt, public research, their own history, and optionally a
  UTF-8 `context_file` inside `project` or the legacy `project_dir`.
  The file is included in the model request and local evaluation archive. Keep
  secrets out of it. Shell tools, plugins and configured MCP servers are disabled
  for generic research. The model produces structured output. Only the worker
  persists results. No personal mail is enabled by default.
- Without a project, each generic agent stores `latest.md`, `latest.json`, dated editions, annotations,
  the watchlist, and private evaluation cases under `~/.loom/personal-agents/<name>/`.
  Feedback via `Feedback(cfg).save_feedback(...)` includes the original edition,
  target, revision, mark and note. Changed feedback replans the next review.
- Each research pass has a lead and a separate reviewer. The reviewer can
  keep, revise or suppress a draft. Only a new, accepted, time-sensitive
  finding can set `should_notify`. An administrative check, recovery publication
  or replan stays silent. The scheduler selects the configured recipient and
  owns the delivery receipt. An agent never chooses a message destination.
- An optional trusted profile lives under
  `local/extensions/<profile>/personal_agent/` on the host. Its package
  provides `AgentConfig.parse`, `from_config`, `readiness` and `run`.
  Profiles return a `TurnResult` for the current turn. A missing profile
  stops configuration loading for that schedule. The generic agent works
  without any local extensions.
- Set `enabled: false` to stop future dispatches. State remains available.
  Keep state and evaluation files private and outside the repository.

## Optional context compaction

The short form enables `compaction` by default. Legacy tasks can opt in with `task.compaction: true`. This works independently of
exploration. The next briefing and scheduled review receive a handoff, recent
user wording and subsequent records. Live input takes precedence. Targeted
investigations receive only the summary. Feedback-only planning stays lightweight.

After delivery the worker combines published reports, review outcomes, active
annotations and changes to the configured context file. It skips raw transcripts, drafts and tool dumps. Around 32k estimated tokens
of new records trigger a read-only model call without tools. Each pass covers
up to 64k new tokens and retains up to 20k of recent original wording including
metadata. Estimates use three UTF-8 bytes per token. Compaction uses the
remaining time in a scheduled run. A failed call leaves the prior handoff intact.
Changing or withdrawing a summarized annotation invalidates that summary.

Each schedule has one private `memory/<name>.json`, rebuilt from its own
archives. Compaction calls are recorded under `dataset/`. No new dashboard
item, notification or timer is created.

## Optional exploration

Set `exploration: true` to add two independent research passes after
initial publication. The default is off. The worker makes
up to four extra model calls within the first 16 minutes of the run, stopping
before a pending follow-up or the end of active hours. There is no extra polling.

- Workflow research looks for recurring effort in validated findings and
  recent follow-ups. It has no web or enterprise tools.
- Knowledge research starts from published work topics. It uses public search
  with generic queries and requires a separate review with a recorded lookup.
- Each reviewer sees only its own category's feedback. Draft authors see prior
  suggestions for deduplication, without ratings. Only reviewed ideas appear in
  the dashboard. They never create reminders, modify plans or send mail.
- Local records live in `exploration/{workflow,knowledge}/YYYY-MM-DD.json`.
  Evaluation cases live alongside the daily edition in `dataset/`. Setting
  the flag to false stops research and omits suggestions on the next publish.

## Follow-ups and recovery

Both daily editions and scheduled reviews can propose a follow-up. Independent
review happens before acceptance. Subject keys identify a specific decision
across paraphrases and URLs. Stable keys matter. Different decisions need
different keys. Older entries without keys use the source URL. This is not a
semantic guarantee. An explicit window can justify a reminder before a deadline
if the action is verified as still pending. Other reminders require new evidence.

`watchlist/<id>.json` stores the current attempt, origin, baseline, next check,
expiry and reviews. A wait reschedules it. Close, notify and expiry end it.
Reopening after expiry with a changed baseline archives the previous record.
The first locked run imports legacy investigations without modifying dated
editions. A migration marker prevents reimport. Back up the entire state
directory before restoring or reverting a deployment. Older workers cannot see
new watchlist state.

Run isolated tests with `python -m unittest discover -s tests -p 'test_personal_agent*.py'`.
The end-to-end test uses disposable directories and a stand-in Codex executable.

# Running Loom on more than one machine

## What travels with Git

Loom ships providers, task execution, chat, scheduling, optional dashboard cards
and examples. Each installation owns its schedules, service switches, local
extensions, recipient aliases and data. The default installation has no
organization-specific source, project or notification destination.

| Owner | Configuration and responsibilities |
| --- | --- |
| Launcher | `loom.yaml` overlays `scheduler_config.yaml`. `./loom start` selects the processes. |
| Scheduler | Loads enabled schedules from `schedules/*.yaml`, preserves unchanged triggers on reload and tracks active runs. |
| Task runner | Resolves provider settings, executes jobs and records outcomes. CLI and chat manual requests share admission rules. |
| Chat | Owns per-chat sessions. A conversation can maintain a project that an agent independently reads. |
| Personal agent | A read-only Codex process with private memory, timing, feedback and a structured decision. Project access is optional. |
| Notifications | Resolve a recipient from host settings. A worker never supplies the address. |
| Glance | Independent native process with a loopback card adapter. Reads published data and records feedback per agent. |
| Review extensions | File queues own acknowledgements. Managed actions retain checkpoints. A receipt is a separate verification step. |

## Creating an assistant

Copy the [schedule](../schedules/_examples/personal_agent.yaml) to
`schedules/<name>.yaml`. Names must be unique across enabled schedules.
A bound project uses `<project>/.loom/personal-agents/<name>/`. Unbound
agents use `~/.loom/personal-agents/<name>/`. Several agents can read
one project. Changing the name or project selects a different store.
There is no automatic chat transcript import. Project tools are read-only.

The [agent guide](../personal_agent/README.md) explains timing, memory and
review. Generic schedules default to all days. Explicitly set
`active_weekdays` and `active_hours` for narrower windows, including when
upgrading older generic schedules. Existing private profiles own their
original hours and storage. The short YAML is normalized before building
the same task model as the legacy nested form. Provider-specific review
credentials and managed actions cannot be mixed into a generic agent.

## Publishing and receiving

- In [loom.yaml](../loom.example.yaml) a named Feishu binding maps to a
  recipient open ID. An email binding maps to one address. Credentials stay
  in local environment variables. Interactive chat may remain disabled.
- `notify` is optional. The worker returns a decision for the current run.
  A quiet run never triggers a success reminder. A delivery failure is
  recorded separately from execution success. Failed or uncertain deliveries
  are not automatically replayed.
- `publish.glance` is independently optional. A layout widget also needs to
  name the agent. See [glance.example.yaml](../glance.example.yaml).
  The adapter can rebuild the display projection from an already published
  report without invoking Codex. Only display fields and matching marks are
  served. The browser supplies an edition and revision for each correction.
- `./loom glance` starts the wrapper and its native Glance child alone.
  It remains possible to use an existing native dashboard separately.
  To stop a background dashboard, send SIGTERM to its wrapper PID only
  after confirming the lock holder is the running Glance wrapper. No daemon
  restart is required to update a schedule. Restart a service to apply
  changes to service settings or dashboard layout.

## Local policy and upgrades

Private profiles live under `local/extensions/<profile>/personal_agent/`.
A profile is trusted host code. It supplies configuration parsing, readiness
and a worker returning the shared TurnResult. Missing profiles are skipped.
Preserve the ignored `local/` directory when upgrading the same installation.
A clean checkout does not include it.

For Azure review scope and GitHub verification, the optional
`local/review.yaml` has the following shape.

```yaml
azure:
  example-org/example-project:
    branches: [dev, feature]
    excluded_repositories: [shared-library]
receipts:
  example-review:
    namespace: example-review
    repositories: [example-org/example-repo]
```

An unconfigured Azure project has no candidate approval branches. Scope is
evidence for the review, never a grant to perform a write. Managed actions
still require their explicit schedule, lock and captured queue input.
When a pre-migration installation pins a legacy scope digest, pending
checkpoints retain their original fingerprint only for that unchanged scope.
A changed scope requires manual verification of pending work.
Receipt repositories must also be allowed by the trigger. The configured
namespace identifies existing receipts. Changing it can create duplicates.

Keep the JSON journal and queued action paths during upgrades. Each new run
has its own ID. Writers lock a stable sibling, reload and replace the journal
atomically. Only ended records can be evicted. Move all writers to the new
version together to avoid an older process overwriting the new journal.

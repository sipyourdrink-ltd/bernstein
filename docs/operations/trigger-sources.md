# Trigger sources: normalizing external events into tasks

`core/trigger_sources/` contains adapters that turn external events into a
common `TriggerEvent`. Webhook routes use that shape when evaluating trigger
rules. Their task mappers still decide what each created task contains.

```python
@dataclass
class TriggerEvent:
    source: str  # "github_push", "slack", "schedule", ...
    timestamp: float
    raw_payload: dict[str, Any]
    repo: str = ""
    branch: str = ""
    sha: str = ""
    sender: str = ""
    changed_files: tuple[str, ...] = ()
    message: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
```

(`src/bernstein/core/tasks/models.py`)

`TriggerSource` is the Python protocol defined in
`src/bernstein/core/trigger_sources/__init__.py`. Its
`TriggerSource.normalize(self, raw_event: dict[str, Any]) -> TriggerEvent`
method accepts a raw-event mapping and returns a normalized `TriggerEvent`.
Normalization does not create a task; task creation is the caller's
responsibility through one of the paths below.

## Webhook task mapping and trigger rules

These routes consult the first enabled rule whose source and filters match
the delivery. The route keeps its ordinary task mapping when no rule matches.

| Endpoint | Events governed by trigger rules | `triggers.yaml` source |
|---|---|---|
| `POST /webhooks/github` | Push | `github_push` |
| `POST /webhooks/github` | Completed workflow run with a failure conclusion | `github_workflow_run` |
| `POST /webhooks/gitlab` | Events mapped to tasks by the GitLab handler | `gitlab_webhook` |
| `POST /webhooks/slack/events` | Actionable user messages | `slack` |
| `POST /webhook` | Authenticated task submissions | `webhook` |

GitHub issue-opened, issue-labeled, issue-comment and PR review-comment
deliveries still go directly to their task mappers. Their rule integration
is tracked in [#4545](https://github.com/sipyourdrink-ltd/bernstein/issues/4545).

For GitHub pushes, `bernstein triggers history` lists both created tasks and
suppressed deliveries. The full record in `.sdd/runtime/triggers/fire_log.jsonl`
includes the suppression reason, an empty task ID and `"produced": false`.
Only a push that created a task starts the cooldown.

## Template-based triggers

`TriggerManager.evaluate()` builds task payloads from the template of each
matching rule. `bernstein triggers fire` uses this path. The `github_push`
example below applies a five-minute cooldown to pushes on `main`.

```yaml
# .sdd/config/triggers.yaml
defaults:
  max_tasks_per_minute: 5     # checked during template evaluation

triggers:
  - name: ci-failure-fix
    source: github_push
    enabled: true
    filters:
      branches: [main]
    conditions:
      cooldown_s: 300          # suppress refires within 5 minutes
    task:
      title: "Fix CI failure"
      role: backend
      priority: 1
      description_template: "Investigate: {message}"
```

`TriggerManager.evaluate()` checks `defaults.max_tasks_per_minute` before
processing template rules. The direct webhook path (`gate_direct_task`)
records admitted events in the shared counter but does not check this
limit when admitting a task.

For `github_push`, list exact branch names in `filters.branches`. GitHub
path filters and GitLab branch filters accept glob patterns. During
template evaluation the manager matches enabled rules by source and
filters, applies conditions such as cooldown, retry limits and
deduplication, and excludes senders such as `bernstein[bot]` and
`github-actions[bot]` by default. It returns task payloads for the caller
to submit.

### GitLab task routing

After GitLab authentication and event mapping, `POST /webhooks/gitlab`
applies the first matching `source: gitlab_webhook` rule before creating
tasks. Use `filters.events` for event kinds such as `pipeline` or
`merge_request` and `filters.branches` for branch globs. The GitLab mapper
still determines task content. With no matching rule, the existing mapper
behavior applies. Matching rules use the same cooldown and deduplication
gate as GitHub push handling, scoped to the GitLab request tenant. Both created and suppressed deliveries
appear in trigger history. A delivery with a reserved deduplication key and
no confirmed task outcome receives HTTP 503.

## CLI

```
bernstein triggers list              # configured triggers + last-fired status
bernstein triggers history [-n N]    # recent fire log (default 20 entries)
bernstein triggers fire NAME         # synthesize a test event and dry-run it
```

`bernstein triggers fire` builds a synthetic `TriggerEvent` for the named
rule's `source`, runs it through `TriggerManager.evaluate()`, shows the task(s)
that would be created, and asks for confirmation before actually posting them
to the task server.

(`src/bernstein/cli/commands/triggers_cmd.py`)

## Adapter inventory and wiring status

The GitHub and GitLab routes normalize verified events in
`core/routes/webhooks.py` using their existing parsers. The separate
`trigger_sources/github.py` and `trigger_sources/gitlab.py` adapters were
removed. The generic HTTP route uses `trigger_sources/webhook.py` as shown
below.

The built-in adapters have the following runtime consumers.

| Adapter | Module | Normalizes | Wired into a live path? |
|---|---|---|---|
| Slack | `trigger_sources/slack.py` | Events API message payloads | `POST /webhooks/slack/events` normalizes actionable messages and checks matching `slack` rules before creating tasks. |
| Schedule | `trigger_sources/schedule.py` | An in-project schedule fire | **Yes** — via `schedule_supervisor.py`. See [Recurring schedules](schedule.md). |
| SLA | `trigger_sources/sla.py` | A signed SLA-violation receipt | **Yes** — via `schedule_supervisor.py`'s SLA monitor. |
| OData | `trigger_sources/odata_poll.py` | A polled system-of-record row change | **Yes**, own poll loop. See [OData integration](odata.md). |
| Generic webhook | `trigger_sources/receipt.py` (`automation_platforms.py`) | Inbound payloads from an external automation platform | **Yes** — `POST /webhook`. See [Automation bridge](../integrations/automation-bridge.md). |
| Discord | `trigger_sources/discord.py` | Slash-command interactions | **Partial** — `POST /webhooks/discord/interactions` uses `verify_discord_signature` from this module for request verification; command handling builds its response directly rather than through `normalize_discord_interaction`, which is unused in production. |
| Generic HTTP | `trigger_sources/webhook.py` (`normalize_webhook`) | HTTP path, method and task-shaped payload | `POST /webhook` calls the normalizer when evaluating a configured trigger policy. It passes an empty header mapping because the request signature covers the timestamp and body. |
| File watch | `trigger_sources/file_watch.py` (`FileWatchSource`) | Debounced filesystem changes | The source registry exposes the class as `file_watch`. An embedding application owns the watcher lifecycle. |

To consume filesystem changes, an embedding application can look up the class
with `get_trigger_source("file_watch")`, instantiate it, call `start(paths)`,
drain events with `drain_events()`, and call `stop()` on shutdown. The built-in
orchestrator does not start a watcher when a `file_watch` rule is declared.

## Source

`src/bernstein/core/trigger_sources/` (adapters); `src/bernstein/core/tasks/models.py`
(`TriggerEvent`, `TriggerConfig`, `TriggerTaskTemplate`); `src/bernstein/core/orchestration/trigger_manager.py`
(`TriggerManager`, `.sdd/config/triggers.yaml` loader); `src/bernstein/cli/commands/triggers_cmd.py`
(`bernstein triggers` CLI).

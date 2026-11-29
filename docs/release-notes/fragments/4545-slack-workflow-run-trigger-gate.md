## Trigger rule governance for Slack Events API and GitHub `workflow_run`

`POST /webhooks/slack/events` and GitHub `workflow_run/completed` deliveries on
`POST /webhooks/github` now pass through `.sdd/config/triggers.yaml` governance
via `TriggerManager.gate_direct_task` before creating tasks (Refs #4545).

- Matching `source: slack` and `source: github_workflow_run` rules enforce
  their filters (`channels`, `mention_required`, `workflow_names`,
  `conclusion`, etc.), tenant-scoped cooldown, and per-delivery deduplication
  (`event_id` / `(team_id, channel, slack_ts)` for Slack; `(repo,
  workflow_run.id, run_attempt)` for GitHub `workflow_run`), recording allowed
  (`produced=True`) and confirmed suppressed (`produced=False`) outcomes under
  the matched trigger source (`slack` or `github_workflow_run`). Built-in bot
  senders (`bernstein[bot]`, `github-actions[bot]`) are governed by direct-route
  `github_workflow_run` and `github_push` rules rather than bypassing cooldown
  and deduplication, and `workflow_run` gating runs before downloading CI logs
  or running git blame/diff.
- When `.sdd/config/triggers.yaml` is absent, declares `triggers: []`, or
  contains no matching rule for the delivery, endpoints remain transparent
  pass-throughs with unchanged responses and task payloads (note: an empty
  `0`-byte `.sdd/config/triggers.yaml` has no `triggers` key and therefore fails
  closed with HTTP `503`).
- A corrupt, unreadable, or quarantined `.sdd/config/triggers.yaml` (as well
  as a retry of an unconfirmed deduplication reservation) fails closed with
  HTTP `503` while keeping Slack `url_verification` at `200`, and a failed
  `store.create` (or empty `workflow_run` mapper result) releases its
  reservation:
  - **Slack recovery:** Slack retries failed `event_callback` deliveries up to
    3 times before dropping them (and sustained `503` responses can cause Slack
    to disable event subscriptions); repair `.sdd/config/triggers.yaml` within
    Slack's retry window, or re-enable event subscriptions in the Slack app
    configuration if disabled.
  - **GitHub recovery:** GitHub does not automatically redeliver failed webhook
    deliveries (`503` marks the delivery as failed instead of recording a false
    `200` success); after repairing `.sdd/config/triggers.yaml`, manually
    redeliver missed events from the GitHub webhook's **Recent Deliveries** log
    (or via the GitHub REST API).

## Adapter invocations, agent spawns, and cost rows wired into ModelCallLedger

- `CLIAdapter` now declares `parameter_schema`, `parameter_schema_version`,
  `model_version`, `validate_parameters()`, `model_version_for()`, and
  `invoke_recorded()` so adapters validate resolved call parameters against their
  versioned schema before running.
- `ModelCallLedger` adds `begin_call()`, `finish_call()`, `finalize_call()`,
  `invoke_adapter()`, and `replay_adapter()`, updating in-memory records by id so
  append-only `running` and terminal `succeeded`/`failed` rows resolve cleanly to a
  single current record per call.
- `AgentSpawner`, `AgentSession.model_call_id`, `reap_completed_agent()`, and
  `agent_lifecycle` record fresh, crash-resume and runtime-bridge invocations into
  `.sdd/runtime/model_calls.jsonl`, including failed launch attempts. Live and
  completion cost writers preserve `model_call_id` in durable `cost_tags`,
  retaining cumulative accounting without double charging.
- `bernstein cost model-call invoke|replay` execute registered adapters implementing
  direct `CLIAdapter.invoke()` (while continuing to fail closed for spawn-only or
  unregistered adapters), and add hidden `list` and `show` subcommands. Refs #5107.
- New records distinguish direct adapter calls, callbacks and asynchronous
  launches. Exact adapter replay checks the recorded operation, adapter and
  versioned parameters. Existing records without this provenance stay readable.
  Long-lived ledger readers refresh after a different process adds records.
- OpenClaw admissions and accepted traces retain the submitted gateway model
  and thinking level. Spawn attempts leave their journal reference empty when
  the caller has no work-ledger entry hash.
- Direct, resumed and in-process local calls submit their validated options.
  The record includes the sampling values and explicit turn cap the selected
  transport carries. Incompatible normalization fails before admission.

# Deterministic LLM replay (hermetic by default)

Bernstein can record every LLM call of a run to
`.sdd/runs/<run_id>/llm_calls.jsonl` and replay those responses on a later
run, so a re-run produces an identical task decomposition without paying the
model bill. This page covers the orchestrator-wired `DeterministicStore`
path (selected with `BERNSTEIN_REPLAY_RUN_ID`).

## TL;DR

| Item | Behaviour |
|---|---|
| Coverage | The internal `call_llm` path only (manager reviews, planning, voting, janitor). CLI-adapter subprocess LLM traffic is **not** recorded. |
| Replay default | Strict / hermetic. A cache miss aborts the run. |
| On a miss (strict) | Raises `ReplayMissError`; the live model is never called. |
| No recording (strict) | Activating replay against a run with no `llm_calls.jsonl` raises `ReplayRecordingMissingError` and aborts **before any agent is spawned**. |
| Escape hatch | `BERNSTEIN_REPLAY_ALLOW_LIVE_MISS=1` -> miss logs a WARNING and falls through to the live model. |
| Replay key | `(model, prompt, provider, temperature, max_tokens)`. Any drift is a miss, not a hit. |
| Repeated calls | A key called N times records N responses and replays them **in recorded order**; the Nth call returns the Nth response. |
| Over-consumption | Requesting a key more times than recorded is a miss (strict: raises; non-strict: returns `None`). |
| Coverage line | `hits` / `misses` / `strict_violations`; a fully covered replay reports `misses=0`. |

## Run evidence hash profile

Select one profile for a new run in `bernstein.yaml`:

```yaml
goal: Verify a report
hash_profile: jcs-v2
```

For single-cell and multi-cell orchestration, the validated selection reaches
the journal, the shared lineage-spine append
boundary, and the signed run receipt. Omit it, or set `py-json-v1`, to retain
legacy hashing. An unknown value is a configuration error before the
orchestrator starts. The direct receipt builder also follows the journal's
recorded profile when its low-level profile argument is omitted.

The first release containing this configuration option is the **compatibility
release**. Its default remains `py-json-v1` for the whole release. Opt-in
`jcs-v2` runs provide soak evidence; a separate later PR may change the new-run
default only after recording measured consumer verification results for that
release. Support being present or unit tests passing does not establish soak.
This change makes no default flip.

Reopening evidence uses the profile recorded in the journal's first event,
the spine header, or the receipt. An absent field means `py-json-v1`. A new-run
configuration change does not reinterpret or migrate an existing run. Reads
and verification leave the bytes unchanged; appending a spine under a profile
that conflicts with its journal or recorded header is refused. No historical
records are rewritten. Re-derivation in a sandbox preserves the source
journal's recorded profile, independently of the new-run configuration.
Receipt signing still requires the configured signing
key; choosing a hash profile does not enable unsigned receipts.

## What replay covers (and what it does not)

Recording and replay wrap the internal native LLM client `call_llm`, which
serves Bernstein's own features (manager reviews, planning, voting, janitor).
That client is gated by `internal_llm_provider`, whose default is `none`.

The coding work itself is done by CLI agent subprocesses (qwen, claude, ...)
that talk to their provider directly and never pass through `call_llm`, so
their LLM traffic is **not** recorded on any path. On the default
`internal_llm_provider: none` + CLI-agent setup, a recording run therefore
writes no `llm_calls.jsonl`.

A path that cannot honour "cannot reach the network" must not advertise it. So
a **strict** replay whose target run has no recording (`cached_count == 0`) now
raises `ReplayRecordingMissingError` and exits non-zero at activation, before
any agent is spawned or any provider is contacted - rather than silently
running live. To run such a path anyway with
live fall-through (non-hermetic), set `BERNSTEIN_REPLAY_ALLOW_LIVE_MISS=1`. To
get a real recording, configure an internal LLM provider and record with
`BERNSTEIN_DETERMINISTIC_SEED` set.

## How to record and replay

```bash
# Record: run with a deterministic seed; LLM calls are saved to
# .sdd/runs/<run_id>/llm_calls.jsonl
BERNSTEIN_DETERMINISTIC_SEED=42 bernstein run plan.yaml

# Replay: point at the recorded run. Replay is hermetic by default.
BERNSTEIN_REPLAY_RUN_ID=<run_id> bernstein run plan.yaml
```

A replay that matches every recorded call completes with zero live provider
calls and a coverage line whose `misses=0`.

## Strict mode (the default)

Replay is hermetic: if a prompt is not in the recording (a new prompt, a
reordered tool result, a changed model id, or a drifted
provider/temperature/max_tokens), `get_replay` raises `ReplayMissError`
instead of silently calling the live model. The run aborts. This guarantees a
run launched for replay is genuinely a replay - it cannot reach the network.

`ReplayMissError` subclasses `RuntimeError` and carries the prompt `key` and
`model`, and its message names exactly how to re-record.

## The replay key folds in every response-determining input

The lookup key is a SHA-256 over
`model \x00 prompt \x00 provider \x00 repr(temperature) \x00 max_tokens`. A
cache "hit" therefore cannot mask a parameter drift: the same `(model,
prompt)` recorded at `temperature=0.7` is a **miss** when replayed at
`temperature=0.0`.

### Re-recording note (behaviour change)

Folding provider/temperature/max_tokens into the key **invalidates
`llm_calls.jsonl` files recorded before this change** - older recordings used
a narrower `model \x00 prompt` key and now read as full misses under strict
replay. To re-record, run the original workload again with
`BERNSTEIN_DETERMINISTIC_SEED` set (and `BERNSTEIN_REPLAY_RUN_ID` unset). The
`ReplayMissError` message states this inline so an operator who hits a stale
recording knows the fix without leaving the log.

## Repeated prompts replay in recorded order

`llm_calls.jsonl` is append-only: each LLM call writes one line, in call
order. When the same `(model, prompt, provider, temperature, max_tokens)` key
is called more than once in a run - a retried decomposition, a re-asked
routing question, an agent that re-issues the same probe - the recording holds
one response per call. Replay keeps a per-key FIFO and consumes the next
recorded response on each `get_replay`, so the first call replays the first
recorded response, the second call the second, and so on. A run that records
responses `A` then `B` for one key replays `A` then `B`, not `B` twice.

Requesting a key more times than it was recorded is a replay-fidelity failure
(the replay diverged from the recording). In strict mode it raises
`ReplayMissError`; in the non-hermetic escape hatch it returns `None` and falls
through. This makes a divergent replay fail loudly instead of silently
re-serving a stale response.

## Escape hatch (opt-in, non-hermetic)

For record-extend workflows you can keep the old fall-through behaviour:

```bash
BERNSTEIN_REPLAY_ALLOW_LIVE_MISS=1 BERNSTEIN_REPLAY_RUN_ID=<run_id> bernstein run plan.yaml
```

In this mode a miss emits a WARNING for each occurrence and then calls the
live provider. It is opt-in precisely so the hermetic guarantee stays closed
unless deliberately disabled; do not set it globally in CI or air-gapped
contexts.

## Canonical event journal (determinism proof across runs)

Every run records into one always-on Merkle-chained event journal at
`.sdd/runs/<run_id>/journal.jsonl` (`core/replay/journal.py`). There is no
on/off gate; `BERNSTEIN_REPLAY_RETENTION=N` bounds how many past run journals
survive on disk (oldest run directories are pruned). Each event chains as
`event_hash = H(prev_hash, event_type, payload_hash, monotonic_index)` where
`payload_hash` covers `event` plus the decision-relevant payload with keys
sorted and fixed separators, and **excludes the wall-clock envelope** (`ts`,
`elapsed_s`). The timing fields stay on the row for the operator timeline; they
are skipped only in the hash.

When the orchestrator checks for newly finished tasks before stopping, it
records their verification results in the same tick as earlier completions.
Use `bernstein replay latest --as-json` to inspect `task_completed` and
`task_verification_failed` events. An interrupted gate records
`verification_gate_exception`. A non-conflict merge failure records
`merge_back_failed`. Both use the existing reopen budget. A task held
for review can pass verification before its merge, so check for a
separate `task_merged` event to confirm the merge.

Use `bernstein replay latest --verify --as-json`
to check the journal and read the selected `run_id`. Both commands prefer
the latest orchestration run over per-task retry checkpoints.

**Field-coverage contract.** The Merkle hash authenticates the
decision-relevant content of each row and leaves the wall-clock envelope
unauthenticated. Tampering with any authenticated field changes the recomputed
`event_hash` and is caught at the exact step; tampering with an unauthenticated
field is not.

| Field | Authenticated? | How it is covered |
|---|---|---|
| `event` (event_type) | ✅ Yes | hashed directly into `event_hash` and folded into `payload_hash` |
| decision-relevant payload fields | ✅ Yes | folded into `payload_hash` |
| `prev_hash` | ✅ Yes | input to `event_hash` |
| `index` | ✅ Yes | input to `event_hash` |
| `payload_hash` | ✅ Yes | input to `event_hash` |
| `ts` | ❌ No | wall-clock envelope; excluded from the hash, kept for the operator timeline |
| `elapsed_s` | ❌ No | wall-clock envelope; excluded from the hash, kept for the operator timeline |

`event_hash` is the Merkle output itself, not a covered field. The six envelope
fields (`ts`, `elapsed_s`, `index`, `prev_hash`, `payload_hash`, `event_hash`)
are all excluded from `payload_hash`; of these, only `ts` and `elapsed_s` are
fully unauthenticated - `index`, `prev_hash`, and `payload_hash` are still
authenticated because they are inputs to `event_hash`.

### When the journal cannot be written

If writing an event fails, the run starts no new agent and accepts no merge.
Running agents may finish; their work stays in its worktree and is merged once
the journal can be written again. The first event written after that is a
`journal_gap` row with the number of events lost. If writing never recovers, a
`journal.gap` marker next to the journal says so, and the run is not sealed.

A journal with a gap keeps an intact chain, but its coverage is `partial`:
`bernstein replay <run_id> --verify` reports it as incomplete and exits
non-zero.

To let work go on although events are being lost, create
`.sdd/runtime/allow_journal_gaps`. It takes effect on the next tick, and the
gap is still recorded.

The journal **head hash identifies the surviving journal state**. Because the
timing envelope is excluded, two byte-identical executions chain to the
**same** head even though their timestamps differ, so a recording and a
faithful replay match. Any divergence (a different decision output, a reordered
event, a changed event type) changes the head at the exact step it happened. An
independent seal is still required to prove that this state is the complete
finished journal.

Journal verification reports three independent facts; do not collapse them:

- **chain consistency** -- the parsed rows form a valid Merkle chain. A clean
  prefix can satisfy this after complete trailing rows were removed.
- **reader coverage** -- every non-blank physical line entered verification.
  Tolerant reads still skip torn or malformed rows, but return their physical
  line indices instead of hiding the loss. Blank lines are neither rows nor
  discards.
- **journal identity** -- the head and event count match an independent seal.
  With no seal the verdict is `unverifiable`, never a pass. Clean one- or
  multi-row truncation is intentionally undetectable without that external
  commitment.

`load_events()` returns a `JournalLoadResult`; ordinary callers consume its
`events`, while completeness-sensitive callers must also inspect
`discarded_line_indices`. `verify_journal()` returns a
`JournalVerifyResult` with `chain_consistent`, `coverage`, and `identity`
instead of the ambiguous former `ok` flag.

- `bernstein replay <run-id> --verify` recomputes the chain, reports reader
  coverage and whether journal identity is externally verifiable, or the first
  divergent step index, writing a
  `divergence_report.json` (`step_index`, `expected_hash`, `actual_hash`) on
  divergence.
- `bernstein replay <run-id> --from-step N` rebuilds a deterministic state
  projection over events `[0, N)`; two invocations are byte-identical.
- `bernstein replay <run-id> --re-derive` re-derives the coordination sequence
  from the recorded inputs and compares the re-derived head to the recorded
  one (see below).

### Coordination re-derivation (`--re-derive`)

`--verify` recomputes the chain over the rows already on disk. That proves the
journal was not edited afterwards; it does not prove the coordination sequence
those rows record is the sequence the scheduler's rules produce. Without a
second check the determinism property is enforced by code structure alone.

`--re-derive` supplies that check. It reads the two things coordination does
not choose - the recorded planning output (`plan.graph.full`) and the recorded
per-task outcomes (`task_completed`, `task_verification_failed`,
`task_retried`) - walks the run back through the coordination state machine,
appends every accepted step to a **fresh journal in a throwaway sandbox**, and
exits 0 only when the re-derived timing-excluded head equals the recorded head.

What is an input and what is a decision:

| Recorded fact | Treated as | Why |
|---|---|---|
| plan graph, leaf outcome, agent id, model, cost | input, carried verbatim | coordination did not choose it; re-derivation holds it fixed |
| whether a task was claimable when it was claimed | decision, re-derived | this is the rule the scheduler applies |
| whether an outcome belonged to a running task | decision, re-derived | an outcome with no outstanding claim is not a reachable step |
| the chain over the resulting sequence | decision, re-derived | the head is computed from inputs, never copied |

A step the rules cannot produce is reported by index **and** by the rule that
refused it (`dependency_not_completed`, `task_already_claimed`,
`task_not_in_plan`, `outcome_for_unclaimed_task`), so an injected outcome
surfaces as a named first divergence rather than a bare hash difference. When
every step is derivable but a payload differs, the pairwise divergence locator
(`core/replay/diff.py`) names the first differing step instead.

Re-derivation re-executes nothing: no adapter binary, no task server, no
network, and no write outside the sandbox. Re-running the agents is a live
re-run, which is a different operation.

Refusal codes: `underivable_step`, `head_mismatch`, `plan_missing`,
`journal_unreadable`, `journal_not_found`. `--as-json` emits them alongside
`step_index`, `rule`, `recorded_head` and `derived_head`.

`plan.graph.full` is appended on normal ticks only (every sixth tick, and the
first tick is always a fast tick), so a run that finished in fewer ticks than
that recorded no planning output and re-derives to `plan_missing`. That is a
gap in what the run recorded, not a fault in the run: there is nothing to
re-derive the dependency gate from. For the same reason the dependency gate is
skipped for claims that precede the first graph event, rather than reporting a
missing input as a coordination fault.

Capsule-governed finalization can seal the journal head and event count outside
the journal. Where that seal exists, finished-journal identity and artifact
provenance can share an independently committed root; most task journals do
not yet carry such a seal and therefore remain `unverifiable` as complete
journals.

> Note: `bernstein verify --determinism` uses a separate fingerprint over the
> WAL decision stream (`ExecutionFingerprint` in
> `src/bernstein/core/persistence/wal.py`), which already excludes the WAL
> entry timestamp. This section covers the `journal.jsonl` chain, the one
> surfaced in run metadata and the `bernstein replay` header.

## Signed run receipt (one file, offline verification)

The journal, the lineage spine, and the audit chain each verify their own
slice, and two of the three need the operator's key material or a live
`.sdd/`. The **run receipt** (`core/replay/run_receipt.py`, issue #2924) binds
them into one signed artefact: the file alone proves integrity, the file plus
the operator's out-of-band public key proves provenance (see the trust-model
note below):

```bash
# Build: signs .sdd/runs/<run_id>/run-receipt.json
bernstein verify run <run_id> --signing-key-path /path/to/ed25519.pem

# Verify: reads ONLY the receipt file - no HMAC key, no .sdd/
bernstein verify receipt /path/to/run-receipt.json [--public-key trusted.pub.pem]
```

The receipt embeds:

- **`journal`** - the timing-excluded projection of every embedded journal row (the
  exact bytes `compute_event_hash` covers; `ts`/`elapsed_s` never enter the
  receipt) plus the head hash.
- **`spine`** - every spine entry body **without** the keyed `hmac` tag. Spine
  `entry_hash` values are plain SHA-256 over caller-visible fields, so the
  whole chain recomputes without the operator's HMAC key.
- **`audit_range`** (opt-in via `--include-audit-range --audit-since
  --audit-until`) - a re-chained audit slice whose `head_sha256` recomputes
  from the embedded events. The operator HMAC key is needed at *build* time to
  re-chain the slice, never at verify time.
- **`signing`** - a detached Ed25519 signature (RFC 8032, deterministic) over
  the DSSE pre-authentication encoding of the canonical subject binding - the
  block carrying the run id and every head - plus the public key embedded as
  an RFC 7517 / RFC 8037 OKP JWK.

The signed subject is *derived from* the embedded ranges: the verifier
recomputes every head from the receipt bytes, rebuilds the binding, and only
then checks the signature. Mutate one embedded row and verification names the
exact divergent step; strip a range and the signed subject becomes
unreachable - the receipt stops verifying, it does not merely lose a line.
Receipt bytes are byte-identical across independent builds of the same run.
The build side is strict too: an unparseable journal or spine row refuses the
whole build with the physical line named - a receipt is never signed over the
parseable subset of a corrupted store.

**What the run could actually do.** At run start, before the first agent is
spawned, the orchestrator appends one `loaded_extension_set` row naming every
skill and plugin resolution *produced*: its source, resolved version, the
origin the bytes came from, and a SHA-256 digest of those bytes. A declared
entry that failed to import is present with `loaded: false` and the error
text, not absent - `bernstein skills` and `bernstein plugins` report the
declaration, and the declaration is the question nobody needs answered months
later. Origins are recorded as resolved, so a pack symlinked into
`templates/skills` records the path it really resolves to rather than the
declared root. Deciding whether such an origin is acceptable is admission's
job, not the record's.

The receipt binds that set the same way it binds every other head: the
verifier recomputes the set digest from the embedded rows and only then checks
the signature, so `extension_set_digest` in the subject block names a set that
is re-derivable rather than asserted. Edit one recorded entry and the receipt
stops verifying. A run that recorded no such row binds no field, so receipts
built before this row existed keep verifying unchanged.

Exit codes for `bernstein verify receipt`:

| Exit code | Tier / condition |
|---|---|
| `0` | OK -- either tier (integrity-only or provenance) passed, and `--require-provenance` was not given, or was given and provenance was reached. |
| `1` | Empty or malformed input (unreadable file, missing ranges/fields). |
| `2` | Tamper detected (first divergent journal step index named), or a `--public-key` pin that does not match the embedded key. |
| `3` | `--require-provenance` was given and only the integrity-only tier was reached. |
| `4` | The signature is authentic but the key that produced it is not trusted by the supplied `--key-chain`. |

**Trust model - what a pass proves depends on where the key came from.** By
default the verifier checks the signature against the Ed25519 key embedded in
the receipt (trust-on-first-use). That makes a pass **integrity-only**: the
file is internally consistent - every head recomputes from the embedded
ranges and any post-signing mutation is caught and localized to a precise
step. But an attacker who controls the whole file could have swapped in
their own key and re-signed it, so the embedded key cannot establish *who*
produced the receipt. For **provenance** - confirming the receipt was signed
by a specific operator's key - pass `--public-key` with an out-of-band copy
of that key; the embedded key must then match it or verification fails with
exit `2`. The CLI verdict is labelled accordingly (`OK (integrity-only:
embedded key)` vs `OK (provenance: pinned key)`), so a trust-on-first-use
pass cannot be misread as an authenticated one. Provenance-sensitive review
(incident triage, compliance handover) should always pin.

**Gating automation on the tier alone.** Exit `0` is indistinguishable
between the two tiers by itself, so a script that must accept only a
provenance pass should not rely on `0` on its own. Two ways to do that
without parsing the verdict prose:

- Pass `--require-provenance`: without a pinned, matching key the command
  exits `3` instead of `0`, naming the tier it actually reached.
- Pass `--json`: the response carries a `"tier"` field
  (`"provenance"`, `"integrity-only"`, or `null` when verification did not
  pass at all) alongside `"ok"`. `--require-provenance` and `--json` compose:
  the JSON body still reports `"tier": "integrity-only"` on an exit-`3`
  refusal, so a caller can log which tier was reached even when gating on
  the exit code.

Both flags default off, so a `verify receipt $f && deploy` script written
against today's behaviour keeps exiting `0` on either tier unless it opts
in.

### Key lifecycle: rotation, revocation, superseded keys

A single pinned key answers "who signed this" only while the operator never
rotates and the key is never stolen. `signing.key_id` (the JWK `kid`) names
*which* key signed a receipt; the **key-succession chain**
(`core/security/receipt_key_chain.py`, issue #4211) is what makes that name
resolvable across generations:

- a **root** key - the one value the auditor pins out of band;
- **succession** entries, each signed by the key that was current when it was
  written, introducing the next key, so a rotation is attested rather than
  announced;
- **revocation** entries, marking a key untrusted from a named instant.

Every entry carries `prev_entry_hash`, the SHA-256 of the canonical bytes of
the entry before it (the root block for the first entry). Dropping,
reordering, or back-dating an entry breaks the link, and a stranger who
obtains the file cannot append a successor to it because the head key's
signature is required.

```bash
# --public-key is now the pinned ROOT key; the receipt's own key is resolved
# through the chain.
bernstein verify receipt run-receipt.json \
  --public-key root.pub.pem --key-chain key-chain.json [--signed-at <iso-8601>]
```

Resolving a receipt's key against a verified chain yields exactly one verdict,
reported as `key_verdict` in `--json`:

| Verdict | Exit | Meaning |
|---|---|---|
| `active` | `0` | The key is the chain head and was never revoked. |
| `superseded` | `0` | The key was rotated out but never revoked. Rotation is hygiene, not distrust: receipts a predecessor signed stay verifiable against the same pinned root. |
| `signed-before-revocation` | `0` | The key was revoked, and an attested signing time places the signature strictly before the revocation instant. |
| `signed-after-revocation` | `4` | The key was revoked and the attested signing time is at or after the revocation instant - the compromise case. |
| `revoked-signing-time-unknown` | `4` | The key was revoked and no attested signing time was supplied. Fails closed. |
| `unknown-key` | `4` | The receipt's `kid` is not introduced anywhere in the chain. |
| `key-mismatch` | `4` | The `kid` is in the chain but the receipt's embedded key is a different key. |

**Where the signing time comes from.** Receipt bytes carry no wall clock - by
construction, because they must be byte-deterministic - so the revocation
boundary needs an instant from outside the receipt, passed as `--signed-at`
(timezone-aware ISO-8601; a naive timestamp is refused rather than assumed to
be UTC). Without it a revoked key fails closed: a compromise verdict must
never be softened by a timestamp the attacker could have chosen.

**Automatic receipts at finalization.** When a signing key is configured via
`BERNSTEIN_RUN_RECEIPT_SIGNING_KEY_PATH` (key file) or
`BERNSTEIN_RUN_RECEIPT_SIGNING_ENV_VAR` (name of an env var carrying a PEM
key), the orchestrator writes `run-receipt.json` next to `journal.jsonl` when
the run finalizes. `BERNSTEIN_RUN_RECEIPT_SIGNING_KID` optionally sets the JWK
`kid`. With no key configured this is a documented no-op - a receipt is
only ever emitted signed, matching the audit-receipt posture.

The legacy `bernstein verify` flag modes (`--wal-integrity`, `--determinism`,
`--memory-audit`, `--formal`, and the positional wheelhouse path) are
unchanged: they route to the default `legacy` subcommand of the promoted
group with identical behaviour and exit codes. One routing edge: a wheelhouse
directory literally named `run`, `receipt`, or `legacy` shadows the
positional mode - spell it `./run` or use `bernstein verify legacy <path>`.

## Provider-side context mutations

Deterministic replay assumes context-as-sent equals context-as-consumed. The
client half is defended by the compaction policy recorded in the step
fingerprint (`apply_compaction_policy` in `src/bernstein/adapters/claude.py`),
but providers also mutate model context server-side: compaction and similar
opaque state carried between calls. Every observable mutation signal is
therefore chained into `journal.jsonl` as a first-class entry
(`src/bernstein/core/replay/provider_state.py`).

| Item | Behaviour |
|---|---|
| Journal entry | `provider_state_mutation`, content-addressed over `(kind, before_digest, after_digest, step_index)` |
| Load-bearing | The entry participates in the Merkle chain: removing or editing it breaks `--verify` at exactly its index |
| Deterministic modes | Suppression is requested at spawn (`DISABLE_AUTO_COMPACT`); a mutation that still arrives is recorded **flagged** and `bernstein replay <run-id> --verify` exits non-zero (fail-closed) |
| Live runs | Mutations are permitted but pinned: each is recorded before execution continues, so the journal head commits to it |
| Capture failure | If capture itself fails (sidecar I/O or parse error) in a deterministic/replay run, a `provider_state_capture_failed` marker is chained so `--verify` fails closed instead of reading the dropped mutation as an absence |
| Divergence attribution | `bernstein replay diff A B` reports reason code `provider_state_mutation` with the mutation kind and the exact step index when the first mismatching event is a mutation entry |
| Capability record | One `provider_state_capability` entry per resolved adapter per run: `observed` or `declared-blind` |
| Audit mirror | Each chained mutation is mirrored into the HMAC audit chain as a `provider.state_mutation` event anchored to the journal head |

The capability record is what keeps an empty run interpretable: an adapter
that cannot observe mutations (`declared-blind`) produces no mutation entries,
and the journal says so explicitly, so an absence of entries is
distinguishable from an inability to see them. The claude adapter observes
mutation signals (`compact_boundary` and related stream-json `system`
subtypes) through its wrapper, which appends each one to
`.sdd/runtime/provider_state/<session_id>.jsonl` in observation order; the
sidecar is reset at spawn so a reused session id (deterministic replay pins
them) cannot re-journal a prior run's mutations. The orchestrator chains them
into the run journal when the agent is reaped.

The digests are content addresses of the provider-reported metadata, which is
the only observable surface for a server-side rewrite: `before_digest` covers
the fields the provider labelled as pre-mutation state (`pre_*` / `before_*`),
`after_digest` covers the full reported payload. A journal head therefore
certifies either what the model consumed or the precise point where
visibility ends.

## Live thread stream

The server serves one run's `journal.jsonl` chain as a live SSE stream on
`GET /events/thread?run=<run_id>`. Each frame is the journal row's projection
(`project_journal` / `ThreadStreamEvent.to_sse` in
`src/bernstein/core/replay/thread_projection.py`): event `thread.step`, SSE
`id` = the row's journal index, `data` = `journal_index`, `journal_event`,
`event_hash` and the decision payload. A view driven by it is therefore an
attestable projection of what executed. `/events` is unchanged: it still
forwards `SSEBus` messages without an `id` for the web UI and other clients.

- `bernstein thread verify --run <id>` proves the projection equals the
  executed journal: it recomputes the Merkle chain
  (`verify_thread_against_journal`) and confirms every projected event
  carries the byte-identical entry hash. Exit 1 on divergence (reporting the
  first divergent step index), exit 2 when the run journal is missing.
- Resume: a client that reconnects with `Last-Event-ID: <index>` gets the
  rows after that index, including after a server restart, because the route
  re-reads the journal on disk. A `Last-Event-ID` that is not a non-negative
  decimal is a 400; an invalid run id is a 400 or 422 (query validation);
  a run with no journal is a 404.
- On one connection, ids are strictly increasing. A row whose index is not
  above the last one sent (a duplicate or out-of-order index) is not sent,
  and a row the journal reader cannot decode is skipped; a partly written
  last row is sent once it is complete. Heartbeats carry no `id`. The stream
  ends if the journal file is removed (for example by
  `BERNSTEIN_REPLAY_RETENTION` pruning).
- Replay limits: replay is only as complete as the journal file. Rows lost
  to retention pruning, mid-file damage, or a journal whose indices restart
  (a reused `BERNSTEIN_RUN_ID` starts a new `EventJournal` at index 0) are not
  recovered by the stream; `bernstein thread verify` reports them. The route
  re-reads the whole journal each time the file changes, at most once per
  poll interval per connection.
- `/events/thread` uses the same auth as `/events` (`status:read`) and shares
  its SSE reconnect limiter and concurrent-connection cap. Each admitted
  stream holds a slot until its body finishes or the connection closes,
  including cancellation or a stream error. The cap is shared across clients
  within each middleware instance. Like `/events`, it is not tenant-filtered.
- `BERNSTEIN_TUI_STREAM=1` switches the TUI hot path from polling to this
  stream; unset keeps polling. The rendering is unchanged - only the data
  source is swapped. The TUI follows the run named by `BERNSTEIN_TUI_RUN`,
  or else the run in `.sdd/runtime/spawner-run-owner.json`; when that run
  changes it leaves the open stream and starts the new run from index 0.
  Missing, unreadable or malformed owner records (including invalid UTF-8)
  mean no known run. While no run is known it refreshes once per poll interval.
  A server 404 (run journal not found) also switches to snapshot polling at
  that interval, without reconnecting for the unserved run. Streaming resumes
  when the selected run changes or disappears and reappears. A malformed
  server URL logs one configuration error naming `BERNSTEIN_SERVER_URL` and
  stops the stream consumer without retrying.
- The TUI client (`src/bernstein/tui/event_stream.py`) buffers SSE frames
  across network chunks. Only a complete frame (ended by a blank line) whose
  `id` is a non-negative decimal journal index above the cursor is delivered
  and moves `Last-Event-ID`, so no split of the byte stream can skip or
  duplicate a row. Frames without an `id` (heartbeats) are control frames:
  no refresh, no cursor move. Duplicate or older ids are dropped and
  non-numeric ids are rejected. A connection that ends mid-frame discards the
  partial frame while keeping the cursor for the same run. Connection and
  non-2xx failures trigger a snapshot refresh through the existing refresh
  path; HTTP error bodies never become stream frames.
- Other TUI reconnects wait at least 21 seconds, or `poll_interval` if longer,
  including after a clean end of stream. This leaves a margin below the
  server's default budget of three connections per sliding 60-second window.
  A 429's valid `Retry-After` (delay-seconds or HTTP-date) can extend the wait;
  a missing, negative or malformed value uses a finite 300-second default.
  Other clients sharing the IP also consume the server's budget.
- One frame is capped at 1 Mi characters (`MAX_FRAME_CHARS`, counted over all
  of its lines, comments and field names included). An oversized frame
  switches that TUI session to the polling fallback instead of being skipped.
- An approval resolved over the stream is itself a signed record: it is
  appended to the HMAC audit chain as a `thread.approval` event
  (`record_thread_approval` in `src/bernstein/core/security/audit_chain.py`)
  anchored to the exact journal index and entry hash the operator saw.

## Related

- Source: `src/bernstein/core/orchestration/deterministic.py`
- Call site: `src/bernstein/core/routing/llm.py` (`call_llm`)
- Canonical event journal: `src/bernstein/core/replay/journal.py`
  (`EventJournal`, `verify_journal`, `rebuild_state`, `seal_journal_into_spine`)
- Replay-log readers: `src/bernstein/core/persistence/recorder.py`
  (`compute_replay_fingerprint`, `load_replay_events`)
- Sibling subsystem with the same miss contract:
  `src/bernstein/core/replay/gateway.py` (`ReplayMissError`); its replay
  fixtures consume in recorded `seq` order, so duplicate response values cannot
  desync the by-kind FIFO fallback. Stored fixture keys are scheme-prefixed
  digests (`v1:<64 hex>`, see `key_scheme.py`); a corpus recorded under an
  older scheme raises `ReplayKeySchemeMismatchError` rather than comparing as
  divergence or falling through FIFO (#4867).

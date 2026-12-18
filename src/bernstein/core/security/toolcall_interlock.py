"""Provider-neutral pre-dispatch interlock for attested tool calls.

The observe-only instrumenter must remain non-blocking.  Completeness therefore
needs a separate boundary owned by the orchestrator: in enforced mode this
module requires a provider to verify and durably record the attestation and its
dispatch marker before the connector callback becomes reachable.  Observed
mode attempts the same preparation but deliberately keeps failures non-fatal.

The provider protocol is intentionally about evidence, not key management or
policy.  Bernstein's native signer can implement it, as can an operator adapter,
without making either implementation a dependency of the dispatch boundary.

The boundary is also where a grant is *spent*, so it is where a grant's
preconditions are re-decided against current chain state.  A grant decided at
issue and carried for hours can be revoked or narrowed before the call it
authorises goes out, and the issued signature stays valid throughout.  An
optional grant gate (see :mod:`bernstein.core.security.grant_precondition`)
therefore runs before evidence preparation and refuses with the chain position
of the record that superseded the grant.  Its refusal is an authorisation
verdict, not an evidence failure, so observed mode does not downgrade it.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol, cast

from bernstein.core.security.grant_precondition import GrantDecision, GrantRefusedError
from bernstein.core.security.sanitize import sanitize_log
from bernstein.core.security.toolcall_identity import ToolCallIdentityError, verify_identity_envelope

logger = logging.getLogger(__name__)
_SHA256_PREFIXED_RE = re.compile(r"^sha256:([0-9a-f]{64})\Z")


def _validate_retry_of(retry_of: object) -> str | None:
    """Validate optional ``retry_of`` at runtime without triggering unnecessary-isinstance errors."""
    if retry_of is None:
        return None
    if not isinstance(retry_of, str) or _SHA256_PREFIXED_RE.match(retry_of) is None:
        raise ValueError("retry_of must match ^sha256:[0-9a-f]{64}\\Z when provided")
    return retry_of


class AttestationMode(StrEnum):
    """Runtime behavior when attestation preparation fails."""

    ENFORCED = "enforced"
    OBSERVED = "observed"


class AttestationVerdict(StrEnum):
    """Completeness verdict derived from chain evidence."""

    COMPLETE = "complete"
    OBSERVED = "observed"


@dataclass(frozen=True, slots=True)
class ToolCallIntent:
    """Content-derived description of one about-to-dispatch tool call.

    ``scope_id`` is an opaque run/agent authority binding supplied by the
    provider integration.  It lets the host bind evidence to the correct
    execution scope without owning the provider's identity or policy schema.
    """

    scope_id: str
    server_name: str
    method: str
    tool_name: str
    request_id: str
    span_id: str
    args_digest: str
    retry_of: str | None = None

    @classmethod
    def from_request(
        cls,
        *,
        scope_id: str,
        server_name: str,
        method: str,
        tool_name: str,
        request_id: Any,
        span_id: str,
        arguments: Any,
        retry_of: str | None = None,
    ) -> ToolCallIntent:
        """Build an intent without retaining raw connector arguments."""
        validated_retry_of = _validate_retry_of(retry_of)
        canonical = json.dumps(arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        return cls(
            scope_id=scope_id,
            server_name=server_name,
            method=method,
            tool_name=tool_name,
            request_id=str(request_id),
            span_id=span_id,
            args_digest="sha256:" + hashlib.sha256(canonical).hexdigest(),
            retry_of=validated_retry_of,
        )

    def digest(self) -> str:
        """Return the canonical digest a provider's evidence must bind."""
        payload: dict[str, str] = {
            "args_digest": self.args_digest,
            "method": self.method,
            "request_id": self.request_id,
            "scope_id": self.scope_id,
            "server_name": self.server_name,
            "span_id": self.span_id,
            "tool_name": self.tool_name,
        }
        if self.retry_of is not None:
            payload["retry_of"] = self.retry_of
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        return "sha256:" + hashlib.sha256(canonical).hexdigest()


def _canonical_effect_preimage(payload: Any) -> bytes:
    """Return the exact bytes hashed by :func:`canonical_effect_digest`."""
    if isinstance(payload, bytes):
        return payload
    if isinstance(payload, str):
        return payload.encode("utf-8")
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def canonical_effect_digest(payload: Any) -> str:
    """Return the ``sha256:`` digest of one observed tool-call effect.

    Bytes hash as-is and text hashes its UTF-8 bytes -- the same preimage as
    ``ResultBundle.patch_sha256``. Any other value (``None`` on timeout, or
    a mapping the host did not read off the wire) dumps with compact
    separators and ``ensure_ascii=False``, without ``sort_keys``. That
    compact-JSON branch is not the primary form: a live connector return is
    digested from its received bytes.
    """
    return "sha256:" + hashlib.sha256(_canonical_effect_preimage(payload)).hexdigest()


def _effect_preimage_for_connector_response(
    response: Mapping[str, Any] | None,
    received: bytes | None = None,
    *,
    patch: str | None = None,
) -> bytes:
    """Return the exact preimage bytes hashed into ``toolcall.effect.effect_digest``."""
    if patch is not None:
        return _canonical_effect_preimage(patch)
    if response is None:
        return _canonical_effect_preimage(None)
    result = response.get("result")
    error = response.get("error")
    if error is None and isinstance(result, str):
        return _canonical_effect_preimage(result)
    if received is not None:
        return _canonical_effect_preimage(received)
    return _canonical_effect_preimage(response)


def effect_digest_for_connector_response(
    response: Mapping[str, Any] | None,
    received: bytes | None = None,
) -> str:
    """Digest the connector return that a ``toolcall.effect`` event binds.

    ``None`` (timeout / no body) hashes JSON ``null``.  A string-only
    ``result`` with no JSON-RPC error is hashed as text so a file-changing
    tool's diff matches :attr:`ResultBundle.patch_sha256`.  Every other body
    hashes ``received``: the stripped JSON-RPC line exactly as the connector
    sent it, so key order, whitespace, escapes and echoed timestamps all
    count.  A response with no received bytes falls back to compact JSON.
    """
    return "sha256:" + hashlib.sha256(_effect_preimage_for_connector_response(response, received)).hexdigest()


def _accepts_keyword(func: Any, name: str) -> bool:
    """Whether *func* takes keyword *name*; a slice-1 ``record_effect`` does not."""
    try:
        params = inspect.signature(func).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        param.kind is inspect.Parameter.VAR_KEYWORD
        or (
            param.name == name
            and param.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        )
        for param in params
    )


def toolcall_effect_outcome(response: Mapping[str, Any] | None) -> str:
    """Classify a connector return as ``ok``, ``error``, ``timeout``, or ``partial``."""
    if response is None:
        return "timeout"
    error = response.get("error")
    result = response.get("result")
    if error is not None and result is not None:
        return "partial"
    if error is not None:
        return "error"
    if isinstance(result, Mapping) and result.get("isError") is True:
        return "error"
    return "ok"


@dataclass(frozen=True, slots=True)
class VerifiedDispatchEvidence:
    """Opaque handles proving preparation completed before dispatch.

    ``attestation_ref`` identifies the verified, durably chained attestation.
    ``dispatch_ref`` identifies the chained dispatch marker that references it.
    ``intent_digest`` binds both handles back to the exact host-derived call
    intent.  The interlock treats the references as opaque provider-owned
    handles, but refuses empty or mismatched evidence so an accidental stale or
    no-op implementation cannot authorize a call.
    """

    attestation_ref: str
    dispatch_ref: str
    intent_digest: str


class ToolCallEvidenceProvider(Protocol):
    """Verify and durably record evidence for one pending dispatch."""

    async def prepare_dispatch(self, intent: ToolCallIntent) -> VerifiedDispatchEvidence:
        """Return only after the attestation and dispatch marker are durable."""
        ...


class GrantRedecider(Protocol):
    """Re-decide the grant behind one about-to-dispatch call."""

    def re_decide(self, intent: ToolCallIntent) -> GrantDecision:
        """Return the decision, raising ``GrantRefusedError`` when refused."""
        ...


class ToolCallInterlockError(RuntimeError):
    """Raised when enforced dispatch cannot establish durable evidence."""


@dataclass(frozen=True, slots=True)
class AttestationModeProjection:
    """Receipt-facing mode projection derived from chain markers."""

    claimed_mode: str
    verdict: AttestationVerdict

    @property
    def complete(self) -> bool:
        """Whether chain evidence supports a completeness claim."""
        return self.verdict is AttestationVerdict.COMPLETE


@dataclass(slots=True)
class ToolCallAttestationInterlock:
    """Apply enforced or observed semantics at a connector boundary."""

    provider: ToolCallEvidenceProvider
    scope_id: str
    mode: AttestationMode = AttestationMode.ENFORCED
    grant_gate: GrantRedecider | None = None

    async def before_dispatch(self, intent: ToolCallIntent) -> VerifiedDispatchEvidence | None:
        """Prepare evidence before a connector is invoked.

        Enforced mode fails closed.  Observed mode logs preparation failures and
        returns ``None`` so the connector remains reachable, which is precisely
        why a verifier must report that run as observed rather than complete.

        A configured grant gate is consulted before any evidence is prepared,
        because a call whose authority has lapsed must not be attested as
        authorised.  Its refusal names the chain position that superseded the
        grant and propagates in both modes.
        """
        try:
            if not self.scope_id.strip() or intent.scope_id != self.scope_id:
                raise ToolCallInterlockError("tool-call intent is not bound to the configured evidence scope")
            if self.grant_gate is not None:
                self.grant_gate.re_decide(intent)
            evidence = await self.provider.prepare_dispatch(intent)
            if not evidence.attestation_ref.strip() or not evidence.dispatch_ref.strip():
                raise ToolCallInterlockError("attestation provider returned an incomplete evidence handle")
            if evidence.intent_digest != intent.digest():
                raise ToolCallInterlockError("attestation provider returned evidence for a different tool-call intent")
            return evidence
        except GrantRefusedError:
            # An authorisation verdict, not an evidence failure: observed mode
            # exists so instrumentation gaps stay non-fatal, and downgrading a
            # lapsed grant to a warning would make the gate advisory.
            raise
        except Exception as exc:
            if self.mode is AttestationMode.OBSERVED:
                logger.warning(
                    "Observed tool-call attestation preparation failed for %s/%s: %s",
                    sanitize_log(intent.server_name),
                    sanitize_log(intent.tool_name),
                    sanitize_log(str(exc)),
                )
                return None
            if isinstance(exc, ToolCallInterlockError):
                raise
            raise ToolCallInterlockError(
                f"enforced tool-call attestation preparation failed for {intent.server_name}/{intent.tool_name}"
            ) from exc

    async def after_dispatch(
        self,
        intent: ToolCallIntent,
        evidence: VerifiedDispatchEvidence | None,
        *,
        response: Mapping[str, Any] | None,
        duration_ms: float,
        outcome: str,
        patch: str | None = None,
        received: bytes | None = None,
    ) -> None:
        """Record the connector effect against the admitted intent.

        Slice 1 is writer-only.  A missing recorder, a missing evidence
        handle, or a write failure leaves the attestation as dispatched with
        the effect unobserved -- never as success.  The connector return is
        not blocked.
        """
        if evidence is None:
            return
        recorder = getattr(self.provider, "record_effect", None)
        if recorder is None:
            return
        try:
            if evidence.intent_digest != intent.digest():
                raise ToolCallInterlockError("effect evidence is bound to a different tool-call intent")
            extra: dict[str, Any] = {}
            if _accepts_keyword(recorder, "received"):
                extra["received"] = received
            recorded = recorder(
                intent,
                evidence,
                response=response,
                duration_ms=duration_ms,
                outcome=outcome,
                patch=patch,
                **extra,
            )
            if inspect.isawaitable(recorded):
                await recorded
        except Exception as exc:
            logger.warning(
                "Tool-call effect record failed for %s/%s: %s",
                sanitize_log(intent.server_name),
                sanitize_log(intent.tool_name),
                sanitize_log(str(exc)),
            )


def derive_attestation_verdict(
    events: Sequence[Mapping[str, Any]],
    *,
    witnessed: bool = False,
) -> AttestationVerdict:
    """Derive completeness from ordered chain projections, never a claim field.

    A complete verdict requires at least one ``toolcall.enforced_dispatch``
    event and, for every such event, a preceding ``toolcall.attestation`` whose
    ``attestation_ref`` it references.  Missing, reordered, or unpaired markers
    always downgrade to :attr:`AttestationVerdict.OBSERVED`.

    Receipt fields such as ``claimed_mode`` are intentionally ignored.

    Set ``witnessed`` only when the events are a receipt projection whose
    range was re-chained, so anchor identity must come from the retained
    ``details._original_hmac`` witness rather than the projection-local
    HMAC. On a native chain the field carries no authority and is ignored.
    """
    attestations: dict[str, str] = {}
    anchored_runs: dict[str, Mapping[str, Any]] = {}
    anchor_refs: dict[str, str] = {}
    call_indices: dict[str, int] = {}
    dispatched: set[str] = set()
    dispatch_count = 0
    for event in events:
        event_type = str(event.get("event_type", event.get("event", "")))
        details = event.get("details")
        payload: Mapping[str, Any] = cast("Mapping[str, Any]", details) if isinstance(details, Mapping) else event
        if event_type != "identity.spawn_attestation":
            continue
        run_id = str(payload.get("run_id", event.get("resource_id", ""))).strip()
        if not run_id or run_id in anchored_runs:
            return AttestationVerdict.OBSERVED
        anchored_runs[run_id] = payload
        # A receipt projection re-chains a contiguous source range, so the
        # event HMAC is projection-local while the identity envelope was
        # signed against the source anchor witnessed in
        # ``details._original_hmac``. Only a caller that knows it is reading a
        # projection may substitute that witness: provenance mode comes from
        # the call, never from the presence of a field inside the payload the
        # verdict is being derived about.
        event_hmac = ""
        if witnessed:
            original_hmac = payload.get("_original_hmac")
            if original_hmac is not None:
                event_hmac = str(original_hmac).strip()
        if not event_hmac:
            event_hmac = str(event.get("hmac", "")).strip()
        if event_hmac:
            anchor_refs[run_id] = "hmac:" + event_hmac
    for event in events:
        event_type = str(event.get("event_type", event.get("event", "")))
        details = event.get("details")
        payload = cast("Mapping[str, Any]", details) if isinstance(details, Mapping) else event
        if event_type == "toolcall.attestation":
            reference = str(payload.get("attestation_ref", "")).strip()
            intent_digest = str(payload.get("intent_digest", "")).strip()
            run_id = str(payload.get("run_id", "")).strip()
            envelope = payload.get("identity_envelope")
            if envelope is None:
                # Absence downgrades: an identity-anchored run must carry a
                # verified envelope on every attestation, or stripping the
                # envelope from a retained event would silently upgrade the
                # run to ``complete``. An attestation that cannot be
                # attributed to any anchored run while an identity anchor
                # exists fails closed the same way -- emptying ``run_id``
                # must not be an escape from the per-run rule. Runs whose
                # anchor binds no tool key keep their legacy semantics.
                anchored = anchored_runs.get(run_id)
                if anchored is not None and anchored.get("tool_signing_kid") is not None:
                    return AttestationVerdict.OBSERVED
                if anchored is None and any(
                    prior.get("tool_signing_kid") is not None for prior in anchored_runs.values()
                ):
                    return AttestationVerdict.OBSERVED
            if envelope is not None:
                if run_id not in anchored_runs or anchored_runs[run_id].get("tool_signing_kid") is None:
                    return AttestationVerdict.OBSERVED
                if not isinstance(envelope, Mapping):
                    return AttestationVerdict.OBSERVED
                typed_envelope = cast("Mapping[str, Any]", envelope)
                try:
                    record = verify_identity_envelope(
                        typed_envelope,
                        anchored_runs[run_id],
                        expected_intent_digest=intent_digest,
                        expected_attestation_ref=reference,
                    )
                except ToolCallIdentityError:
                    return AttestationVerdict.OBSERVED
                expected_index = call_indices.get(run_id, 0) + 1
                if record.call_index != expected_index:
                    return AttestationVerdict.OBSERVED
                call_indices[run_id] = expected_index
                if (
                    record.run_journal_head != anchored_runs[run_id].get("run_journal_head")
                    or record.tool_signing_kid != anchored_runs[run_id].get("tool_signing_kid")
                    or record.prev_chain_digest != payload.get("prev_chain_digest")
                    or (run_id in anchor_refs and record.identity_anchor_ref != anchor_refs[run_id])
                ):
                    return AttestationVerdict.OBSERVED
                bindings = {
                    "run_id": record.run_id,
                    "agent_id": record.agent_id,
                    "scope_id": record.scope_id,
                    "server_name": record.server_name,
                    "method": record.method,
                    "tool_name": record.tool_name,
                    "request_id": record.request_id,
                    "span_id": record.span_id,
                    "args_digest": record.args_digest,
                    "call_index": record.call_index,
                    "identity_anchor_ref": record.identity_anchor_ref,
                }
                if any(payload.get(key) != value for key, value in bindings.items()):
                    return AttestationVerdict.OBSERVED
            if reference and intent_digest:
                if reference in attestations:
                    return AttestationVerdict.OBSERVED
                attestations[reference] = intent_digest
            continue
        if event_type != "toolcall.enforced_dispatch":
            continue
        dispatch_count += 1
        reference = str(payload.get("attestation_ref", "")).strip()
        intent_digest = str(payload.get("intent_digest", "")).strip()
        if (
            not reference
            or not intent_digest
            or reference in dispatched
            or attestations.get(reference) != intent_digest
        ):
            return AttestationVerdict.OBSERVED
        dispatched.add(reference)
    if dispatch_count == 0:
        return AttestationVerdict.OBSERVED
    return AttestationVerdict.COMPLETE


def verified_tool_call_ids(
    events: Sequence[Mapping[str, Any]],
    *,
    witnessed: bool = False,
) -> frozenset[str]:
    """Project request ids backed by identity-valid enforced dispatches.

    ``events`` must already have been authenticated and retained in native
    chain order by the caller.  This function intentionally does not accept a
    claimed mode and does not inspect an audit path: provenance context comes
    from the caller, while the payload supplies only evidence to verify.

    A request id is returned only when all of the following hold:

    * exactly one verified run identity anchor binds its tool-signing key;
    * the attestation's identity envelope verifies against that frozen key;
    * the envelope's signed run journal head equals the anchored head;
    * identity call indices for that run are contiguous in chain order;
    * the attestation occupies the chain predecessor its signed record names;
    * exactly one later, adjacent enforced-dispatch marker consumes the same
      attestation reference and intent digest; and
    * the request id is unique across the supplied evidence.

    Legacy unsigned attestations remain readable by the ordinary verdict walk
    but cannot authorize a lineage write.  Any malformed or ambiguous evidence
    simply omits that request id, so the lineage gate reports the load-bearing
    failure at the artefact that referenced it.
    """

    def _payload(event: Mapping[str, Any]) -> Mapping[str, Any]:
        details = event.get("details")
        return cast("Mapping[str, Any]", details) if isinstance(details, Mapping) else event

    anchors: dict[str, list[tuple[Mapping[str, Any], str]]] = {}
    for event in events:
        if str(event.get("event_type", event.get("event", ""))) != "identity.spawn_attestation":
            continue
        payload = _payload(event)
        run_id = str(payload.get("run_id", event.get("resource_id", ""))).strip()
        if not run_id:
            continue
        anchor_hmac = ""
        if witnessed:
            original_hmac = payload.get("_original_hmac")
            if original_hmac is not None:
                anchor_hmac = str(original_hmac).strip()
        if not anchor_hmac:
            anchor_hmac = str(event.get("hmac", "")).strip()
        anchors.setdefault(run_id, []).append((payload, "hmac:" + anchor_hmac if anchor_hmac else ""))

    attestations_by_run: dict[str, list[tuple[int, Mapping[str, Any], Mapping[str, Any]]]] = {}
    dispatches_by_ref: dict[str, list[tuple[int, Mapping[str, Any], Mapping[str, Any]]]] = {}
    for position, event in enumerate(events):
        event_type = str(event.get("event_type", event.get("event", "")))
        payload = _payload(event)
        if event_type == "toolcall.attestation" and isinstance(payload.get("identity_envelope"), Mapping):
            run_id = str(payload.get("run_id", "")).strip()
            if run_id:
                attestations_by_run.setdefault(run_id, []).append((position, event, payload))
        elif event_type == "toolcall.enforced_dispatch":
            reference = str(payload.get("attestation_ref", "")).strip()
            if reference:
                dispatches_by_ref.setdefault(reference, []).append((position, event, payload))

    candidates: list[tuple[str, int, Mapping[str, Any], Mapping[str, Any]]] = []
    invalid_runs: set[str] = set()
    for run_id, run_attestations in attestations_by_run.items():
        anchor_rows = anchors.get(run_id, [])
        if len(anchor_rows) != 1:
            invalid_runs.add(run_id)
            continue
        anchor, anchor_ref = anchor_rows[0]
        if not anchor_ref or anchor.get("tool_signing_kid") is None:
            invalid_runs.add(run_id)
            continue
        expected_index = 1
        for position, event, payload in run_attestations:
            reference = str(payload.get("attestation_ref", "")).strip()
            intent_digest = str(payload.get("intent_digest", "")).strip()
            envelope = cast("Mapping[str, Any]", payload["identity_envelope"])
            try:
                record = verify_identity_envelope(
                    envelope,
                    anchor,
                    expected_intent_digest=intent_digest,
                    expected_attestation_ref=reference,
                )
            except ToolCallIdentityError:
                invalid_runs.add(run_id)
                break
            bindings = {
                "run_id": record.run_id,
                "agent_id": record.agent_id,
                "scope_id": record.scope_id,
                "server_name": record.server_name,
                "method": record.method,
                "tool_name": record.tool_name,
                "request_id": record.request_id,
                "span_id": record.span_id,
                "args_digest": record.args_digest,
                "call_index": record.call_index,
                "identity_anchor_ref": record.identity_anchor_ref,
            }
            event_prev = str(event.get("prev_hmac", "")).strip()
            if (
                record.call_index != expected_index
                or record.identity_anchor_ref != anchor_ref
                # The writer refuses to sign once the journal head moves, but the
                # projection must not take that on trust: the verdict walk checks
                # the signed head against the anchor, and so does this (#7013).
                or record.run_journal_head != anchor.get("run_journal_head")
                or record.prev_chain_digest != payload.get("prev_chain_digest")
                or (event_prev and record.prev_chain_digest != event_prev)
                or any(payload.get(key) != value for key, value in bindings.items())
            ):
                invalid_runs.add(run_id)
                break
            expected_index += 1
            candidates.append((record.request_id, position, event, payload))

    verified: set[str] = set()
    duplicate_ids: set[str] = set()
    for request_id, position, attestation_event, payload in candidates:
        run_id = str(payload.get("run_id", "")).strip()
        if run_id in invalid_runs or not request_id:
            continue
        reference = str(payload.get("attestation_ref", "")).strip()
        intent_digest = str(payload.get("intent_digest", "")).strip()
        dispatches = dispatches_by_ref.get(reference, [])
        if len(dispatches) != 1:
            continue
        dispatch_position, dispatch_event, dispatch = dispatches[0]
        attestation_hmac = str(attestation_event.get("hmac", "")).strip()
        if (
            dispatch_position != position + 1
            or dispatch.get("intent_digest") != intent_digest
            or dispatch.get("request_id") != request_id
            or dispatch.get("run_id") != run_id
            or (attestation_hmac and str(dispatch_event.get("prev_hmac", "")).strip() != attestation_hmac)
        ):
            continue
        if request_id in verified:
            duplicate_ids.add(request_id)
        verified.add(request_id)

    return frozenset(verified - duplicate_ids)


def project_attestation_mode(
    events: Sequence[Mapping[str, Any]], *, claimed_mode: str = ""
) -> AttestationModeProjection:
    """Construct the receipt-facing projection without trusting its claim.

    ``claimed_mode`` is retained so a verifier can explain a downgrade, but it
    has no influence on the verdict.  Observed-mode receipt construction thus
    remains available after an instrumentation failure without manufacturing a
    completeness guarantee.
    """
    return AttestationModeProjection(
        claimed_mode=claimed_mode,
        verdict=derive_attestation_verdict(events),
    )


__all__ = [
    "AttestationMode",
    "AttestationModeProjection",
    "AttestationVerdict",
    "GrantRedecider",
    "ToolCallAttestationInterlock",
    "ToolCallEvidenceProvider",
    "ToolCallIntent",
    "ToolCallInterlockError",
    "VerifiedDispatchEvidence",
    "canonical_effect_digest",
    "derive_attestation_verdict",
    "effect_digest_for_connector_response",
    "project_attestation_mode",
    "toolcall_effect_outcome",
    "verified_tool_call_ids",
]

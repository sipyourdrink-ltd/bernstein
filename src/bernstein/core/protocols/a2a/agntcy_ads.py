"""Local AGNTCY publication wrapper: an OASF record plus provenance.

AGNTCY ADS is a third publication surface alongside ``a2a-card`` and
``mcp-registry`` (see :mod:`bernstein.core.protocols.a2a.publish`). The wrapper
is a Bernstein format; extract its ``descriptor`` for a directory expecting an
OASF record. This module does not register anything with an external service.

* **Schema.** The descriptor uses the OASF record schema. This projects the node's
  :class:`~bernstein.core.interop.a2a_card.SignedCapabilityCard` onto a
  descriptor pinned to a stated OASF schema version
  (:data:`OASF_SCHEMA_VERSION`), so registry-schema churn is absorbed by our
  own versioned projection rather than tracked implicitly.
* **Trust root.** The CLI signs the descriptor with a separate Ed25519
  provenance key. The card signature covers the node's advertised capabilities.

Two independent checks make a record tamper-evident offline:

1. The descriptor is a deterministic projection of the embedded card, so a
   verifier rebuilds it from the card and rejects any byte that does not match.
2. The provenance is a detached JWS (RFC 7515 A.5) over the descriptor's
   RFC 8785 canonical bytes, so mutating the descriptor breaks the signature.

The Python builder can instead carry a caller-supplied Sigstore bundle.
For this path, the offline check compares the wrapper's descriptor digest
and requires a bundle object. Consumers must independently verify the bundle,
including its subject digest, signer identity and transparency evidence.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import Any, cast
from urllib.parse import urlsplit

from bernstein.core.interop.a2a_card import (
    SignedCapabilityCard,
    card_public_key_fingerprint,
    verify_capability_card,
)
from bernstein.core.security.agent_card_signer import (
    canonicalize_jcs,
    sign_detached_jws_over_canonical,
    verify_detached_jws_over_canonical,
)

__all__ = [
    "AGNTCY_ADS_PROVENANCE_TYP",
    "OASF_SCHEMA_VERSION",
    "build_agntcy_ads_record",
    "build_oasf_descriptor",
    "verify_agntcy_ads_record",
]

#: OASF schema version this projection is pinned to. Bumping it is a
#: deliberate, reviewed change to the descriptor shape - the verifier gates on
#: this exact value so upstream schema churn cannot silently alter what we
#: emit or accept.
OASF_SCHEMA_VERSION: str = "1.2.0"
_LEGACY_DESCRIPTOR_VERSION = "0.3.1"

# OASF v1.2.0 taxonomy, pinned by the official record-schema fixture. Tool
# names remain in signed annotations; unknown tools must not invent skills.
_TOOL_SKILLS: dict[str, tuple[int, str]] = {
    "task_orchestration": (70906, "ai_ml_engineering/agent_orchestration/agentic_workflow_orchestration"),
    "agent_spawning": (70901, "ai_ml_engineering/agent_orchestration/multi_agent_coordination"),
    "code_review": (60701, "software_engineering/code_quality/code_review"),
}

#: JWS ``typ`` for an ADS provenance signature. Distinct from the capability
#: card's ``a2a-capability+jws`` so a card signature can never be replayed as
#: descriptor provenance, and vice versa.
AGNTCY_ADS_PROVENANCE_TYP: str = "agntcy-ads-provenance+jws"

#: Publisher-fingerprint prefix, mirroring the other surfaces.
_ED25519_FINGERPRINT_PREFIX = "ed25519/"

#: Name of the extension the card's :class:`CardPolicies` project onto.
_POLICY_EXTENSION_NAME = "bernstein.policy"
_POLICY_EXTENSION_VERSION = "1"


def _publisher_fingerprint(card: SignedCapabilityCard) -> str:
    """Return the ``ed25519/sha256:...`` fingerprint of the card's key."""
    return _ED25519_FINGERPRINT_PREFIX + card_public_key_fingerprint(card.card.public_key_pem)


def _card_content_hash(card: SignedCapabilityCard) -> str:
    """Return a ``sha256/`` digest over the canonical signed card.

    Binds the descriptor to the exact card it was projected from, so swapping
    the embedded card behind a signed descriptor is detectable.
    """
    return "sha256/" + hashlib.sha256(canonicalize_jcs(card.to_dict())).hexdigest()


def build_oasf_descriptor(card: SignedCapabilityCard, *, endpoint: str) -> dict[str, Any]:
    """Return an OASF 1.2.0 record projected from ``card``.

    The projection is deterministic and side-effect free: the same card and
    endpoint always produce byte-identical canonical bytes. Recognized tools
    map to actual OASF taxonomy entries. The exact tools, policies and card
    identity use string-valued annotations instead of unregistered extensions.
    The record version is the signed card digest, not the installed package.

    This capability card is a Bernstein document, not an A2A AgentCard, so it
    must not be advertised as an ``integration/a2a`` module artifact.

    Args:
        card: The node's signed capability card.
        endpoint: Public base URL peers send A2A traffic to.

    Raises:
        ValueError: If no advertised tool has a reviewed OASF skill mapping.
        ValueError: If the signed name or description exceeds the schema limit.
        ValueError: If the endpoint is not an absolute URL or the card timestamp
            cannot be represented as a UTC date.
    """
    body = card.card
    for field_name, limit in (("name", 2000), ("description", 10000)):
        if len(getattr(body, field_name)) > limit:
            raise ValueError(f"OASF {field_name} must not exceed {limit} characters")
    skills = [
        {"id": uid, "name": name}
        for uid, name in dict.fromkeys(_TOOL_SKILLS[tool] for tool in body.advertised_tools if tool in _TOOL_SKILLS)
    ]
    if not skills:
        raise ValueError("OASF publication requires at least one advertised tool with a known OASF skill mapping")
    # The upstream locator requires a URL even though its JSON Schema only
    # checks the item type. Keep the original spelling in the signed record.
    try:
        locator = urlsplit(endpoint)
        _ = locator.port  # urlsplit defers port validation until access.
    except ValueError as exc:
        raise ValueError("OASF endpoint must be an absolute URL with a valid host and port") from exc
    if not locator.scheme or not locator.hostname or " " in endpoint or not endpoint.isprintable():
        raise ValueError("OASF endpoint must be an absolute URL without whitespace")
    try:
        created_at = datetime.fromtimestamp(body.created_at, UTC)
    except (ValueError, OverflowError, OSError) as exc:
        raise ValueError("OASF creation timestamp cannot be represented in UTC") from exc
    return {
        "schema_version": OASF_SCHEMA_VERSION,
        "name": body.name,
        "version": _card_content_hash(card),
        "description": body.description,
        "authors": [body.issuer],
        "created_at": created_at.isoformat().replace("+00:00", "Z"),
        "locators": [{"type": "url", "urls": [endpoint]}],
        "skills": skills,
        "annotations": {
            "bernstein.advertised_tools": canonicalize_jcs(body.advertised_tools).decode(),
            "bernstein.policy": canonicalize_jcs(body.policies.to_dict()).decode(),
            "bernstein.capability_card.fingerprint": _publisher_fingerprint(card),
            "bernstein.capability_card.content_hash": _card_content_hash(card),
            "bernstein.capability_card.kid": body.kid,
        },
    }


def _legacy_oasf_descriptor(card: SignedCapabilityCard, *, endpoint: str) -> dict[str, Any]:
    """Rebuild the old private projection only to verify saved publications.

    Its historical 0.3.1 label did not describe an OASF-conformant record.
    Never emit this shape for a new publication.
    """
    body = card.card
    return {
        "oasf_schema_version": _LEGACY_DESCRIPTOR_VERSION,
        "descriptor_kind": "capability",
        "name": body.name,
        "description": body.description,
        "authors": [body.issuer],
        "locators": [{"type": "a2a-endpoint", "url": endpoint}],
        "skills": [{"id": f"tool/{tool}", "name": tool} for tool in body.advertised_tools],
        "extensions": [
            {
                "name": _POLICY_EXTENSION_NAME,
                "version": _POLICY_EXTENSION_VERSION,
                "data": {
                    "cost_cap_usd": body.policies.cost_cap_usd,
                    "redaction_tier": body.policies.redaction_tier,
                    "sandbox_profile": body.policies.sandbox_profile,
                },
            }
        ],
        "capability_card": {
            "fingerprint": _publisher_fingerprint(card),
            "content_hash": _card_content_hash(card),
            "kid": body.kid,
        },
    }


def _descriptor_digest(descriptor: dict[str, Any]) -> str:
    """Return the ``sha256:`` digest over the descriptor's canonical bytes."""
    return "sha256:" + hashlib.sha256(canonicalize_jcs(descriptor)).hexdigest()


def attest_descriptor(
    descriptor: dict[str, Any],
    *,
    provenance_private_key_pem: bytes | None = None,
    provenance_public_key_pem: bytes | None = None,
    provenance_kid: str | None = None,
    sigstore_bundle: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a provenance attestation over ``descriptor``.

    When ``sigstore_bundle`` is supplied the provenance records the real
    Sigstore bundle and marks ``trust_root`` ``"sigstore"``. Otherwise it
    signs the descriptor's canonical bytes with the supplied Ed25519 provenance
    key (a distinct trust root from the card key) and marks ``trust_root``
    ``"ed25519-fallback"``. The Ed25519 path is deterministic.

    Args:
        descriptor: The OASF descriptor to attest.
        provenance_private_key_pem: PKCS#8 PEM Ed25519 provenance private key.
            Required for the fallback path.
        provenance_public_key_pem: SPKI PEM of the provenance public key,
            carried in the record so verification is offline. Derived from the
            private key when omitted.
        provenance_kid: Optional key identifier for the JWS header.
        sigstore_bundle: A real Sigstore bundle, if one was produced.

    Raises:
        ValueError: If neither a Sigstore bundle nor a provenance key is given.
    """
    digest = _descriptor_digest(descriptor)

    if sigstore_bundle is not None:
        return {
            "trust_root": "sigstore",
            "descriptor_digest": digest,
            "bundle": sigstore_bundle,
        }

    if provenance_private_key_pem is None:
        raise ValueError("descriptor provenance requires a Sigstore bundle or an Ed25519 provenance key")

    if provenance_public_key_pem is None:
        from cryptography.hazmat.primitives import serialization

        private_key = serialization.load_pem_private_key(provenance_private_key_pem, password=None)
        provenance_public_key_pem = private_key.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )

    kid = provenance_kid or ("ads-prov/" + card_public_key_fingerprint(provenance_public_key_pem))
    jws = sign_detached_jws_over_canonical(
        canonicalize_jcs(descriptor),
        provenance_private_key_pem,
        typ=AGNTCY_ADS_PROVENANCE_TYP,
        kid=kid,
    )
    return {
        "trust_root": "ed25519-fallback",
        "descriptor_digest": digest,
        "provenance_jws": jws,
        "public_key_pem": provenance_public_key_pem.decode("ascii"),
        "kid": kid,
    }


def build_agntcy_ads_record(
    card: SignedCapabilityCard,
    *,
    endpoint: str,
    provenance_private_key_pem: bytes | None = None,
    provenance_public_key_pem: bytes | None = None,
    provenance_kid: str | None = None,
    sigstore_bundle: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return the local publication wrapper with an OASF record in ``descriptor``.

    The record carries the OASF descriptor, its provenance, and the
    full signed capability card (so a consumer verifies the projection without
    fetching anything).

    Args:
        card: The node's signed capability card. Refused if it would not verify
            or is expired, mirroring the other surface builders.
        endpoint: Public base URL peers send A2A traffic to.
        provenance_private_key_pem: PKCS#8 PEM Ed25519 provenance private key.
        provenance_public_key_pem: SPKI PEM of the provenance public key.
        provenance_kid: Optional provenance key identifier.
        sigstore_bundle: A real Sigstore bundle, if one was produced.

    Raises:
        ValueError: If the card is expired or would not verify.
    """
    from bernstein.core.protocols.a2a.publish import _require_publishable

    _require_publishable(card)
    descriptor = build_oasf_descriptor(card, endpoint=endpoint)
    provenance = attest_descriptor(
        descriptor,
        provenance_private_key_pem=provenance_private_key_pem,
        provenance_public_key_pem=provenance_public_key_pem,
        provenance_kid=provenance_kid,
        sigstore_bundle=sigstore_bundle,
    )
    from bernstein.core.protocols.a2a.publish import _PUBLICATION_SCHEMA_VERSION

    return {
        "schema_version": _PUBLICATION_SCHEMA_VERSION,
        "surface": "agntcy-ads",
        "endpoint": endpoint,
        "oasf_schema_version": OASF_SCHEMA_VERSION,
        "descriptor": descriptor,
        "provenance": provenance,
        "capabilityCard": card.to_dict(),
    }


def _verify_provenance(descriptor: dict[str, Any], provenance: dict[str, Any]) -> list[str]:
    """Return provenance errors for ``descriptor`` (empty when valid)."""
    errors: list[str] = []
    if not isinstance(provenance, dict):
        return ["provenance is not an object"]

    expected_digest = _descriptor_digest(descriptor)
    if provenance.get("descriptor_digest") != expected_digest:
        errors.append("provenance descriptor_digest does not cover the descriptor")

    trust_root = provenance.get("trust_root")
    if trust_root == "ed25519-fallback":
        public_key_pem = provenance.get("public_key_pem")
        jws = provenance.get("provenance_jws")
        if not isinstance(public_key_pem, str) or not isinstance(jws, str):
            errors.append("ed25519-fallback provenance is missing its key or signature")
        elif not verify_detached_jws_over_canonical(
            canonicalize_jcs(descriptor),
            jws,
            public_key_pem.encode("ascii"),
            expected_typ=AGNTCY_ADS_PROVENANCE_TYP,
        ):
            errors.append("provenance signature does not verify over the descriptor")
    elif trust_root == "sigstore":
        # The digest above belongs to the wrapper. Consumers verify the
        # supplied bundle itself, including its binding to the descriptor.
        if not isinstance(provenance.get("bundle"), dict):
            errors.append("sigstore provenance is missing its bundle")
    else:
        errors.append(f"unknown provenance trust_root: {trust_root!r}")

    return errors


def verify_agntcy_ads_record(record: dict[str, Any]) -> list[str]:
    """Return the list of errors for an ``agntcy-ads`` record (empty when ok).

    Verifies, offline:

    * the embedded capability card signature,
    * that the descriptor is the exact deterministic projection of that card,
      pinned to :data:`OASF_SCHEMA_VERSION`, and
    * the wrapper's descriptor digest and either its Ed25519 signature or
      the presence of a Sigstore bundle for independent verification.
    """
    errors: list[str] = []

    try:
        card = SignedCapabilityCard.from_dict(record.get("capabilityCard", {}))
    except (ValueError, TypeError) as exc:
        return [f"capabilityCard is not parseable: {exc}"]

    if not verify_capability_card(card, check_expiry=False):
        errors.append("capabilityCard signature does not verify")

    raw_descriptor = record.get("descriptor")
    if not isinstance(raw_descriptor, dict):
        return [*errors, "record is missing an OASF descriptor"]
    descriptor = cast("dict[str, Any]", raw_descriptor)

    legacy = descriptor.get("oasf_schema_version") == _LEGACY_DESCRIPTOR_VERSION and "schema_version" not in descriptor
    expected_version = _LEGACY_DESCRIPTOR_VERSION if legacy else OASF_SCHEMA_VERSION
    if not legacy and descriptor.get("schema_version") != OASF_SCHEMA_VERSION:
        errors.append(f"descriptor schema_version is not the pinned {OASF_SCHEMA_VERSION!r}")
    if record.get("oasf_schema_version") != expected_version:
        errors.append("publication oasf_schema_version does not match its descriptor")

    endpoint = record.get("endpoint")
    if isinstance(endpoint, str):
        try:
            builder = _legacy_oasf_descriptor if legacy else build_oasf_descriptor
            rebuilt = builder(card, endpoint=endpoint)
            if canonicalize_jcs(rebuilt) != canonicalize_jcs(descriptor):
                errors.append("descriptor does not match the deterministic projection of the card")
        except (ValueError, OverflowError, OSError) as exc:
            errors.append(f"card cannot be projected to the pinned OASF schema: {exc}")
    else:
        errors.append("record is missing an endpoint")

    errors.extend(_verify_provenance(descriptor, record.get("provenance", {})))
    return errors

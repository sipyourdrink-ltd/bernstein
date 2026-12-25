"""AGNTCY ADS publication surface: OASF descriptor and provenance (#2676).

AGNTCY ADS is a third registry surface with its own record schema (OASF) and
its own provenance key, distinct from the ``a2a-card`` and
``mcp-registry`` surfaces which anchor on the card's own Ed25519 key.

Covered here:

* The OASF capability descriptor is a deterministic projection of the node's
  signed capability card, pinned to a stated OASF schema version.
* The CLI's record carries a descriptor signature from a separate Ed25519 key.
* ``verify_publication_record`` verifies an ``agntcy-ads`` record offline and
  rejects a tampered descriptor.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import jsonschema
import pytest

from bernstein.core.interop.a2a_card import (
    CardPolicies,
    SignedCapabilityCard,
    card_public_key_fingerprint,
    issue_capability_card,
)
from bernstein.core.protocols.a2a.agntcy_ads import (
    AGNTCY_ADS_PROVENANCE_TYP,
    OASF_SCHEMA_VERSION,
    build_agntcy_ads_record,
    build_oasf_descriptor,
)
from bernstein.core.protocols.a2a.publish import (
    DEFAULT_PUBLISH_SURFACES,
    PUBLISH_SURFACES,
    build_publication,
    verify_publication_record,
)
from bernstein.core.security.agent_card_signer import (
    canonicalize_jcs,
    generate_ed25519_keypair,
)


@pytest.fixture()
def signed_card() -> SignedCapabilityCard:
    signed, _private = issue_capability_card(
        issuer="bernstein",
        name="bernstein",
        description="Deterministic multi-agent orchestrator.",
        advertised_tools=["task_orchestration", "code_review"],
        policies=CardPolicies(cost_cap_usd=2.5, redaction_tier="strict", sandbox_profile="microvm"),
    )
    return signed


@pytest.fixture()
def provenance_key() -> tuple[bytes, bytes]:
    """A provenance signing keypair, distinct from the card key."""
    return generate_ed25519_keypair()


# ---------------------------------------------------------------------------
# Surface declaration
# ---------------------------------------------------------------------------


def test_agntcy_ads_is_a_declared_surface() -> None:
    assert "agntcy-ads" in PUBLISH_SURFACES
    # It is opt-in: not emitted by a default publication of every surface.
    assert "agntcy-ads" not in DEFAULT_PUBLISH_SURFACES


# ---------------------------------------------------------------------------
# OASF descriptor projection
# ---------------------------------------------------------------------------


def test_descriptor_projects_the_card(signed_card: SignedCapabilityCard) -> None:
    descriptor = build_oasf_descriptor(signed_card, endpoint="https://node.example/a2a")

    assert descriptor["schema_version"] == OASF_SCHEMA_VERSION == "1.2.0"
    assert descriptor["name"] == "bernstein"
    assert descriptor["created_at"].endswith("Z")
    assert descriptor["version"].startswith("sha256/")
    assert descriptor["locators"] == [{"type": "url", "urls": ["https://node.example/a2a"]}]
    # Tools map to actual OASF taxonomy entries, not invented class names.
    skill_names = [s["name"] for s in descriptor["skills"]]
    assert skill_names == [
        "ai_ml_engineering/agent_orchestration/agentic_workflow_orchestration",
        "software_engineering/code_quality/code_review",
    ]
    annotations = descriptor["annotations"]
    assert json.loads(annotations["bernstein.advertised_tools"]) == ["task_orchestration", "code_review"]
    # OASF annotations are string-valued; the policy stays lossless JSON.
    policy = json.loads(annotations["bernstein.policy"])
    assert policy == {"cost_cap_usd": 2.5, "redaction_tier": "strict", "sandbox_profile": "microvm"}
    # The descriptor is bound to the exact card it was projected from.
    fp = card_public_key_fingerprint(signed_card.card.public_key_pem)
    assert annotations["bernstein.capability_card.fingerprint"] == f"ed25519/{fp}"


def test_descriptor_validates_against_the_official_oasf_1_2_schema(signed_card: SignedCapabilityCard) -> None:
    """The upstream schema catches locally self-consistent invented shapes."""
    path = Path(__file__).parents[1] / "fixtures/oasf/record-1.2.0.schema.json"
    raw = path.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == "b6cf9dd8f76732b274f4b6515187330ab7d74b3557ed39f252f5d334293c4092"
    schema = json.loads(raw)
    assert schema["$id"] == "https://schema.oasf.outshift.com/schema/1.2.0/objects/record"
    descriptor = build_oasf_descriptor(signed_card, endpoint="https://node.example/a2a")
    jsonschema.Draft7Validator(schema).validate(descriptor)


@pytest.mark.parametrize(
    "endpoint", ["", "relative/a2a", "https:///a2a", "https://node.example:bad/a2a", "https://node.example/a 2a"]
)
def test_oasf_locator_requires_an_absolute_endpoint_url(signed_card: SignedCapabilityCard, endpoint: str) -> None:
    """The upstream locator requires a URL even though JSON Schema only checks string type."""
    with pytest.raises(ValueError, match="endpoint"):
        build_oasf_descriptor(signed_card, endpoint=endpoint)


@pytest.mark.parametrize(("field", "limit"), [("name", 2000), ("description", 10000)])
@pytest.mark.parametrize("over_limit", [False, True])
def test_signed_card_text_respects_oasf_schema_boundaries(field: str, limit: int, over_limit: bool) -> None:
    length = limit + int(over_limit)
    signed, _private = issue_capability_card(
        issuer="bernstein",
        name="n" * length if field == "name" else "bernstein",
        description="d" * length if field == "description" else "Schema boundary fixture.",
        advertised_tools=["code_review"],
        policies=CardPolicies(cost_cap_usd=0, redaction_tier="standard", sandbox_profile="container"),
    )
    if over_limit:
        with pytest.raises(ValueError, match=f"OASF {field} must not exceed {limit} characters"):
            build_oasf_descriptor(signed, endpoint="https://node.example/a2a")
        return
    descriptor = build_oasf_descriptor(signed, endpoint="https://node.example/a2a")
    assert len(descriptor[field]) == length
    schema = json.loads((Path(__file__).parents[1] / "fixtures/oasf/record-1.2.0.schema.json").read_bytes())
    jsonschema.Draft7Validator(schema).validate(descriptor)


def test_unknown_tools_stay_in_annotations_and_skills_are_unique() -> None:
    signed, _private = issue_capability_card(
        issuer="bernstein",
        name="bernstein",
        description="Taxonomy mapping fixture.",
        advertised_tools=["agent_spawning", "agent_spawning", "custom_tool"],
        policies=CardPolicies(cost_cap_usd=0, redaction_tier="standard", sandbox_profile="container"),
    )
    descriptor = build_oasf_descriptor(signed, endpoint="https://node.example/a2a")
    assert descriptor["skills"] == [
        {"id": 70901, "name": "ai_ml_engineering/agent_orchestration/multi_agent_coordination"}
    ]
    assert json.loads(descriptor["annotations"]["bernstein.advertised_tools"]) == signed.card.advertised_tools
    schema = json.loads((Path(__file__).parents[1] / "fixtures/oasf/record-1.2.0.schema.json").read_bytes())
    jsonschema.Draft7Validator(schema).validate(descriptor)


def test_only_unknown_tools_cannot_emit_an_invalid_empty_taxonomy() -> None:
    signed, _private = issue_capability_card(
        issuer="bernstein",
        name="bernstein",
        description="No mapped taxonomy.",
        advertised_tools=["custom_tool"],
        policies=CardPolicies(cost_cap_usd=0, redaction_tier="standard", sandbox_profile="container"),
    )
    with pytest.raises(ValueError, match="known OASF skill mapping"):
        build_oasf_descriptor(signed, endpoint="https://node.example/a2a")


def test_saved_legacy_publications_still_verify_and_resolve() -> None:
    from bernstein.agents.discovery import resolve_publication_record

    path = Path(__file__).parents[1] / "fixtures/oasf/legacy-0.3.1-publication.json"
    record = json.loads(path.read_bytes())
    verified = verify_publication_record(record)
    assert verified.ok, verified.errors
    resolved = resolve_publication_record(record, require_capability="code_review")
    assert resolved.ok, resolved.errors
    assert resolved.advertised_tools == ("task_orchestration", "code_review")
    # Projecting the saved card again uses its signed timestamp and the new schema.
    card = SignedCapabilityCard.from_dict(record["capabilityCard"])
    current = build_oasf_descriptor(card, endpoint=record["endpoint"])
    assert current["created_at"] == "1970-01-01T00:00:01Z"
    assert current["schema_version"] == "1.2.0" and "oasf_schema_version" not in current
    assert not verify_publication_record({**record, "oasf_schema_version": "1.2.0"}).ok
    record["descriptor"]["name"] = "changed after signing"
    assert not verify_publication_record(record).ok


def test_descriptor_is_deterministic(signed_card: SignedCapabilityCard) -> None:
    first = build_oasf_descriptor(signed_card, endpoint="https://node.example/a2a")
    second = build_oasf_descriptor(signed_card, endpoint="https://node.example/a2a")
    assert canonicalize_jcs(first) == canonicalize_jcs(second)


# ---------------------------------------------------------------------------
# Provenance + record
# ---------------------------------------------------------------------------


def test_record_carries_ed25519_provenance(
    signed_card: SignedCapabilityCard,
    provenance_key: tuple[bytes, bytes],
) -> None:
    private_pem, public_pem = provenance_key
    record = build_agntcy_ads_record(
        signed_card,
        endpoint="https://node.example/a2a",
        provenance_private_key_pem=private_pem,
        provenance_public_key_pem=public_pem,
    )

    assert record["surface"] == "agntcy-ads"
    assert record["oasf_schema_version"] == OASF_SCHEMA_VERSION
    provenance = record["provenance"]
    assert provenance["trust_root"] == "ed25519-fallback"
    assert provenance["descriptor_digest"].startswith("sha256:")
    # The provenance JWS binds its own context, not the card's.
    assert AGNTCY_ADS_PROVENANCE_TYP != "a2a-capability+jws"


def test_provenance_trust_root_is_distinct_from_the_card_key(
    signed_card: SignedCapabilityCard,
    provenance_key: tuple[bytes, bytes],
) -> None:
    """ADS provenance answers 'who published this descriptor', not 'what does
    the node claim'; its signing key must not be the card key."""
    private_pem, public_pem = provenance_key
    record = build_agntcy_ads_record(
        signed_card,
        endpoint="https://node.example/a2a",
        provenance_private_key_pem=private_pem,
        provenance_public_key_pem=public_pem,
    )
    card_fp = card_public_key_fingerprint(signed_card.card.public_key_pem)
    prov_fp = card_public_key_fingerprint(record["provenance"]["public_key_pem"])
    assert prov_fp != card_fp


def test_record_verifies(
    signed_card: SignedCapabilityCard,
    provenance_key: tuple[bytes, bytes],
) -> None:
    private_pem, public_pem = provenance_key
    record = build_agntcy_ads_record(
        signed_card,
        endpoint="https://node.example/a2a",
        provenance_private_key_pem=private_pem,
        provenance_public_key_pem=public_pem,
    )
    result = verify_publication_record(record)
    assert result.ok, result.errors
    assert not verify_publication_record({**record, "oasf_schema_version": "0.3.1"}).ok


@pytest.mark.parametrize("timestamp_error", [ValueError, OverflowError, OSError])
def test_platform_timestamp_failure_is_rejected(
    signed_card: SignedCapabilityCard,
    provenance_key: tuple[bytes, bytes],
    timestamp_error: type[Exception],
) -> None:
    """Unsupported platform timestamps become verification errors, never crashes."""
    from unittest.mock import patch

    from bernstein.agents.discovery import resolve_publication_record

    private_pem, public_pem = provenance_key
    record = build_agntcy_ads_record(
        signed_card,
        endpoint="https://node.example/a2a",
        provenance_private_key_pem=private_pem,
        provenance_public_key_pem=public_pem,
    )
    # Windows can report an unrepresentable timestamp as OSError instead of
    # the ValueError/OverflowError returned by other platforms.
    with patch("bernstein.core.protocols.a2a.agntcy_ads.datetime", autospec=True) as platform_datetime:
        platform_datetime.fromtimestamp.side_effect = timestamp_error("timestamp is not supported")
        for result in (verify_publication_record(record), resolve_publication_record(record)):
            assert not result.ok
            assert any("cannot be projected" in error for error in result.errors)
        # The CLI handles publication errors as ValueError on every platform.
        with pytest.raises(ValueError, match="timestamp"):
            build_oasf_descriptor(signed_card, endpoint=record["endpoint"])


def test_tampered_descriptor_field_is_rejected(
    signed_card: SignedCapabilityCard,
    provenance_key: tuple[bytes, bytes],
) -> None:
    private_pem, public_pem = provenance_key
    record = build_agntcy_ads_record(
        signed_card,
        endpoint="https://node.example/a2a",
        provenance_private_key_pem=private_pem,
        provenance_public_key_pem=public_pem,
    )
    # Widen the advertised capability inside the descriptor after signing.
    record["descriptor"]["skills"].append({"name": "everything", "id": "tool/everything"})

    result = verify_publication_record(record)
    assert not result.ok
    assert result.errors


def test_tampered_provenance_digest_is_rejected(
    signed_card: SignedCapabilityCard,
    provenance_key: tuple[bytes, bytes],
) -> None:
    private_pem, public_pem = provenance_key
    record = build_agntcy_ads_record(
        signed_card,
        endpoint="https://node.example/a2a",
        provenance_private_key_pem=private_pem,
        provenance_public_key_pem=public_pem,
    )
    record["provenance"]["descriptor_digest"] = "sha256:" + "00" * 32

    result = verify_publication_record(record)
    assert not result.ok


def test_swapped_card_is_rejected(
    signed_card: SignedCapabilityCard,
    provenance_key: tuple[bytes, bytes],
) -> None:
    """Swapping the embedded card behind a signed descriptor must not verify."""
    private_pem, public_pem = provenance_key
    record = build_agntcy_ads_record(
        signed_card,
        endpoint="https://node.example/a2a",
        provenance_private_key_pem=private_pem,
        provenance_public_key_pem=public_pem,
    )
    other, _priv = issue_capability_card(
        issuer="attacker",
        name="attacker",
        description="d",
        advertised_tools=["x"],
        policies=CardPolicies(cost_cap_usd=1.0, redaction_tier="none", sandbox_profile="none"),
    )
    record["capabilityCard"] = other.to_dict()

    result = verify_publication_record(record)
    assert not result.ok


# ---------------------------------------------------------------------------
# Determinism through build_publication
# ---------------------------------------------------------------------------


def test_publication_descriptor_bytes_are_byte_identical(
    signed_card: SignedCapabilityCard,
    provenance_key: tuple[bytes, bytes],
) -> None:
    """Republishing an unchanged node produces byte-identical descriptor bytes."""
    private_pem, _public = provenance_key
    kwargs = {
        "endpoint": "https://node.example/a2a",
        "version": "3.8.0",
        "surfaces": ("agntcy-ads",),
        "provenance_private_key_pem": private_pem,
    }
    first = build_publication(signed_card, **kwargs)
    second = build_publication(signed_card, **kwargs)

    assert canonicalize_jcs(first["agntcy-ads"]["descriptor"]) == canonicalize_jcs(second["agntcy-ads"]["descriptor"])
    # Ed25519 is deterministic, so the whole record is byte-identical too.
    assert canonicalize_jcs(first["agntcy-ads"]) == canonicalize_jcs(second["agntcy-ads"])


def test_agntcy_ads_requires_a_provenance_key(signed_card: SignedCapabilityCard) -> None:
    with pytest.raises(ValueError, match="provenance"):
        build_publication(
            signed_card,
            endpoint="https://node.example/a2a",
            version="3.8.0",
            surfaces=("agntcy-ads",),
        )


def test_expired_card_is_not_published_to_ads(provenance_key: tuple[bytes, bytes]) -> None:
    """An ADS record refuses a card a verifier would reject, like the siblings."""
    expired, _priv = issue_capability_card(
        issuer="bernstein",
        name="bernstein",
        description="d",
        advertised_tools=["t"],
        policies=CardPolicies(cost_cap_usd=0.0, redaction_tier="standard", sandbox_profile="container"),
        ttl_seconds=1,
        now=1.0,
    )
    private_pem, public_pem = provenance_key
    with pytest.raises(ValueError, match="expired"):
        build_agntcy_ads_record(
            expired,
            endpoint="https://node.example/a2a",
            provenance_private_key_pem=private_pem,
            provenance_public_key_pem=public_pem,
        )


# ---------------------------------------------------------------------------
# Discovery round-trip: resolve -> verify descriptor -> confirm capability
# ---------------------------------------------------------------------------


def test_discovery_resolves_verifies_and_confirms_capability(
    signed_card: SignedCapabilityCard,
    provenance_key: tuple[bytes, bytes],
) -> None:
    from bernstein.agents.discovery import resolve_publication_record

    private_pem, public_pem = provenance_key
    record = build_agntcy_ads_record(
        signed_card,
        endpoint="https://node.example/a2a",
        provenance_private_key_pem=private_pem,
        provenance_public_key_pem=public_pem,
    )

    resolved = resolve_publication_record(record, require_capability="code_review")

    assert resolved.ok, resolved.errors
    assert resolved.surface == "agntcy-ads"
    assert resolved.trust_root in {"sigstore", "ed25519-fallback"}
    assert "code_review" in resolved.advertised_tools
    assert resolved.endpoint == "https://node.example/a2a"


def test_discovery_rejects_a_missing_capability(
    signed_card: SignedCapabilityCard,
    provenance_key: tuple[bytes, bytes],
) -> None:
    from bernstein.agents.discovery import resolve_publication_record

    private_pem, public_pem = provenance_key
    record = build_agntcy_ads_record(
        signed_card,
        endpoint="https://node.example/a2a",
        provenance_private_key_pem=private_pem,
        provenance_public_key_pem=public_pem,
    )

    resolved = resolve_publication_record(record, require_capability="unadvertised_tool")

    assert not resolved.ok
    assert any("unadvertised_tool" in e for e in resolved.errors)


def test_discovery_rejects_a_tampered_record(
    signed_card: SignedCapabilityCard,
    provenance_key: tuple[bytes, bytes],
) -> None:
    from bernstein.agents.discovery import resolve_publication_record

    private_pem, public_pem = provenance_key
    record = build_agntcy_ads_record(
        signed_card,
        endpoint="https://node.example/a2a",
        provenance_private_key_pem=private_pem,
        provenance_public_key_pem=public_pem,
    )
    record["descriptor"]["skills"].append({"name": "everything", "id": "tool/everything"})

    resolved = resolve_publication_record(record)

    assert not resolved.ok

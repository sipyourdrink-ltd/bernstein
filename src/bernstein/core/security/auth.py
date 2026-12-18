"""SSO / SAML / OIDC authentication for the Bernstein task server.

Provides:
- OIDC and SAML authentication flows for the web dashboard and API
- JWT token issuance and validation for stateless API auth
- Token-based CLI authentication via device authorization flow
- SSO group → Bernstein role mapping (admin / operator / viewer)
- Backwards-compatible legacy bearer token support

SAML signature validation
-------------------------
SAML responses are validated against the IdP's X.509 certificate before
any claim is trusted. The certificate is read from
``BERNSTEIN_SAML_IDP_X509_CERT`` (see :class:`SAMLConfig`) and must be a
PEM-encoded X.509 certificate (newlines encoded as ``\\n`` when provided
via an environment variable). The ``signxml`` library performs the W3C
XML Signature verification. If the env var is empty while
``BERNSTEIN_SAML_ENABLED=true``, every assertion is rejected - Bernstein
will not silently accept unsigned SAML responses.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import time
import uuid
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any, cast

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from bernstein.core.security.audit_chain import AuditChainStore
from bernstein.core.security.sanitize import sanitize_log
from bernstein.core.security.tenanting import DEFAULT_TENANT_ID, normalize_tenant_id

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
        Ed25519PublicKey,
    )
    from signxml import VerifyResult

    from bernstein.core.identity.spiffe.svid import SvidReference
    from bernstein.core.security.agent_card_signer import DetachedSigner
    from bernstein.core.security.token_binding import BindingRefusal

_PERM_BULLETIN_READ = "bulletin:read"

_PERM_COSTS_READ = "costs:read"

_PERM_CLUSTER_READ = "cluster:read"

_PERM_STATUS_READ = "status:read"

_PERM_AGENTS_READ = "agents:read"

_PERM_TASKS_READ = "tasks:read"

_JSON_GLOB = "*.json"

logger = logging.getLogger(__name__)


class AuthenticationError(Exception):
    """Raised when an incoming authentication attempt must be rejected.

    Used for security-critical failures (e.g. SAML signature invalid,
    missing IdP cert) where allowing the request through would bypass
    authentication.
    """


class SAMLSignatureError(AuthenticationError):
    """Raised when a SAML assertion's XML signature cannot be validated.

    Covers: missing ``<ds:Signature>``, signature over unexpected element,
    mismatched IdP certificate, tampered payload, or no IdP certificate
    configured on the service provider.
    """


# ---------------------------------------------------------------------------
# Roles & permissions
# ---------------------------------------------------------------------------


class AuthRole(StrEnum):
    """Bernstein RBAC roles, ordered by privilege level."""

    ADMIN = "admin"  # Full access: config, users, tasks, agents
    OPERATOR = "operator"  # Task/agent management, no user/config changes
    VIEWER = "viewer"  # Read-only access to dashboard, status, logs


# Permission sets per role
_ROLE_PERMISSIONS: dict[AuthRole, frozenset[str]] = {
    AuthRole.ADMIN: frozenset(
        {
            _PERM_TASKS_READ,
            "tasks:write",
            "tasks:delete",
            _PERM_AGENTS_READ,
            "agents:write",
            "agents:kill",
            _PERM_STATUS_READ,
            _PERM_CLUSTER_READ,
            "cluster:write",
            "auth:manage",
            "config:read",
            "config:write",
            _PERM_COSTS_READ,
            "webhooks:manage",
            _PERM_BULLETIN_READ,
            "bulletin:write",
            # Operator-level gate for shutdown, broadcast, drain, and the
            # config writer - held only by ADMIN.  OPERATOR and VIEWER must
            # NOT have this permission or they could SIGTERM the server.
            "admin:manage",
            # Reading and changing the SCIM provisioning surface (principal
            # deprovisioning) is an identity-admin task.  No other role holds
            # either permission.
            "scim:read",
            "scim:write",
        }
    ),
    AuthRole.OPERATOR: frozenset(
        {
            _PERM_TASKS_READ,
            "tasks:write",
            _PERM_AGENTS_READ,
            "agents:write",
            "agents:kill",
            _PERM_STATUS_READ,
            _PERM_CLUSTER_READ,
            _PERM_COSTS_READ,
            _PERM_BULLETIN_READ,
            "bulletin:write",
        }
    ),
    AuthRole.VIEWER: frozenset(
        {
            _PERM_TASKS_READ,
            _PERM_AGENTS_READ,
            _PERM_STATUS_READ,
            _PERM_CLUSTER_READ,
            _PERM_COSTS_READ,
            _PERM_BULLETIN_READ,
        }
    ),
}


def role_has_permission(role: AuthRole, permission: str) -> bool:
    """Check if a role has a specific permission."""
    return permission in _ROLE_PERMISSIONS.get(role, frozenset())


# ---------------------------------------------------------------------------
# User & session models
# ---------------------------------------------------------------------------


@dataclass
class AuthUser:
    """An authenticated user identity.

    Created from SSO claims after successful OIDC/SAML authentication.
    Stored in .sdd/auth/users/ as JSON for persistence across restarts.
    """

    id: str  # Unique user ID (from SSO subject claim)
    email: str
    display_name: str
    role: AuthRole = AuthRole.VIEWER
    sso_provider: str = ""  # "oidc" or "saml"
    sso_subject: str = ""  # Subject/NameID from the IdP
    sso_groups: list[str] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    last_login_at: float = field(default_factory=time.time)
    # Tenant this user works in.  Carried into every token issued for them
    # (see ``AuthService._issue_token``) so the request scope is derived from
    # the user record rather than from request input.  Users provisioned
    # without one work in ``DEFAULT_TENANT_ID``.
    #
    # Declared last on purpose: every field here is positional, so inserting
    # one ahead of ``created_at``/``last_login_at`` would silently rebind the
    # timestamps of any caller that constructs positionally.
    tenant_id: str = DEFAULT_TENANT_ID

    def has_permission(self, permission: str) -> bool:
        """Check if this user has a specific permission."""
        return role_has_permission(self.role, permission)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-safe dict."""
        return {
            "id": self.id,
            "email": self.email,
            "display_name": self.display_name,
            "role": self.role.value,
            "sso_provider": self.sso_provider,
            "sso_subject": self.sso_subject,
            "sso_groups": self.sso_groups,
            "tenant_id": self.tenant_id,
            "created_at": self.created_at,
            "last_login_at": self.last_login_at,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> AuthUser:
        """Deserialize from a dict."""
        return cls(
            id=str(d["id"]),
            email=str(d["email"]),
            display_name=str(d.get("display_name", d.get("email", ""))),
            role=AuthRole(d.get("role", "viewer")),
            sso_provider=str(d.get("sso_provider", "")),
            sso_subject=str(d.get("sso_subject", "")),
            sso_groups=list(d.get("sso_groups", [])),
            tenant_id=normalize_tenant_id(str(d.get("tenant_id", "") or "")),
            created_at=float(d.get("created_at", 0)),
            last_login_at=float(d.get("last_login_at", 0)),
        )


@dataclass
class AuthSession:
    """A user login session.

    Sessions are stored in .sdd/auth/sessions/ for persistence.
    Each session maps to a JWT that was issued to the user.
    """

    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    user_id: str = ""
    created_at: float = field(default_factory=time.time)
    expires_at: float = 0.0  # Unix timestamp
    revoked: bool = False
    revoked_at: float = 0.0  # Unix timestamp when revocation was issued
    revocation_chain_position: str = ""  # chain position of the revocation event
    revocation_acknowledgements: dict[str, float] = field(default_factory=dict)
    ip_address: str = ""
    user_agent: str = ""
    _staleness_window_s: float = 300.0  # 5 minutes bounded staleness

    @property
    def is_expired(self) -> bool:
        return time.time() > self.expires_at

    @property
    def is_valid(self) -> bool:
        """Check if this session is valid (not revoked, not expired).

        A session is considered invalid if it's revoked past the staleness window.
        This implements fail-closed semantics - past the staleness window, the
        session is treated as if it was never valid.
        """
        return not self.revoked and not self.is_expired and not self.is_revoked_past_staleness()

    def is_revoked_past_staleness(self, staleness_window_s: float | None = None) -> bool:
        """Check if the revocation is past the staleness window.

        Past the staleness window, an enforcement point that has not
        re-read the revocation list must fail closed.
        """
        if not self.revoked:
            return False
        if not self.revoked_at:
            return False
        window = staleness_window_s if staleness_window_s is not None else self._staleness_window_s
        return (time.time() - self.revoked_at) > window

    def acknowledge_revocation(self, chain_position: str) -> None:
        """Record that this enforcement point has acknowledged a revocation at a given chain position."""
        self.revocation_acknowledgements[chain_position] = time.time()

    def max_acknowledgement_lag(self) -> float | None:
        """Return the maximum observed acknowledgement lag in seconds, or None if no acknowledgements."""
        if not self.revocation_acknowledgements:
            return None
        return max(time.time() - ts for ts in self.revocation_acknowledgements.values())

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "user_id": self.user_id,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "revoked": self.revoked,
            "revoked_at": self.revoked_at,
            "revocation_chain_position": self.revocation_chain_position,
            "revocation_acknowledgements": self.revocation_acknowledgements,
            "ip_address": self.ip_address,
            "user_agent": self.user_agent,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> AuthSession:
        return cls(
            id=str(d["id"]),
            user_id=str(d["user_id"]),
            created_at=float(d.get("created_at", 0)),
            expires_at=float(d.get("expires_at", 0)),
            revoked=bool(d.get("revoked", False)),
            revoked_at=float(d.get("revoked_at", 0)),
            revocation_chain_position=str(d.get("revocation_chain_position", "")),
            revocation_acknowledgements={str(k): float(v) for k, v in d.get("revocation_acknowledgements", {}).items()},
            ip_address=str(d.get("ip_address", "")),
            user_agent=str(d.get("user_agent", "")),
        )


@dataclass
class DeviceAuthRequest:
    """A pending CLI device authorization request.

    The CLI initiates a device flow by generating a device code,
    which the user enters in the web dashboard to authorize.
    """

    device_code: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    user_code: str = field(default_factory=lambda: secrets.token_urlsafe(6).upper()[:8])
    created_at: float = field(default_factory=time.time)
    expires_at: float = 0.0
    authorized: bool = False
    user_id: str | None = None
    poll_interval_s: int = 5

    def __post_init__(self) -> None:
        if self.expires_at == 0:
            self.expires_at = self.created_at + 600  # 10 minute expiry


# ---------------------------------------------------------------------------
# SSO configuration (Pydantic settings - reads from env / .env)
# ---------------------------------------------------------------------------


class OIDCConfig(BaseSettings):
    """OpenID Connect provider configuration."""

    model_config = SettingsConfigDict(env_prefix="BERNSTEIN_OIDC_", env_file=".env", extra="ignore")

    enabled: bool = False
    issuer_url: str = ""  # e.g. https://accounts.google.com
    client_id: str = ""
    client_secret: str = ""
    redirect_uri: str = ""  # e.g. http://localhost:8052/auth/oidc/callback
    scopes: str = "openid email profile groups"  # space-separated
    # Discovery: fetched from {issuer_url}/.well-known/openid-configuration
    authorization_endpoint: str = ""  # Override if not using discovery
    token_endpoint: str = ""  # Override if not using discovery
    userinfo_endpoint: str = ""  # Override if not using discovery
    jwks_uri: str = ""  # Override if not using discovery


class SAMLConfig(BaseSettings):
    """SAML 2.0 Service Provider configuration."""

    model_config = SettingsConfigDict(env_prefix="BERNSTEIN_SAML_", env_file=".env", extra="ignore")

    enabled: bool = False
    idp_entity_id: str = ""
    idp_sso_url: str = ""  # IdP Single Sign-On URL
    idp_slo_url: str = ""  # IdP Single Logout URL (optional)
    idp_x509_cert: str = ""  # IdP certificate (PEM, newlines as \n in env)
    sp_entity_id: str = "bernstein-orchestrator"
    sp_acs_url: str = ""  # e.g. http://localhost:8052/auth/saml/acs
    sp_slo_url: str = ""  # SP Single Logout URL (optional)
    # Attribute mapping: IdP attribute name → Bernstein field
    attr_email: str = "email"
    attr_name: str = "displayName"
    attr_groups: str = "memberOf"


class GroupRoleMappingEntry(BaseSettings):
    """A single SSO group → Bernstein role mapping."""

    model_config = SettingsConfigDict(extra="ignore")

    group: str = ""
    role: str = "viewer"


class SSOConfig(BaseSettings):
    """Top-level SSO/auth configuration."""

    model_config = SettingsConfigDict(env_prefix="BERNSTEIN_AUTH_", env_file=".env", extra="ignore")

    # General
    enabled: bool = False
    jwt_secret: str = Field(default_factory=lambda: secrets.token_urlsafe(32))
    jwt_algorithm: str = "HS256"
    jwt_expiry_seconds: int = 86400  # 24 hours
    session_expiry_seconds: int = 86400  # 24 hours

    # Legacy bearer token (backwards compat)
    legacy_token: str = ""  # Falls back to BERNSTEIN_AUTH_TOKEN env var

    # Default role for authenticated users without a group mapping
    default_role: str = "viewer"

    # Group → role mapping (loaded from .sdd/auth/group_mappings.json)
    # Env vars provide a simple comma-separated list: "admins=admin,devs=operator"
    group_role_map: str = ""  # "group1=admin,group2=operator,group3=viewer"

    # RFC 8707 resource indicator(s) the orchestrator expects in tokens.
    #
    # When set, any bearer JWT carrying a ``resource`` claim must match one
    # of the configured values; mismatches are rejected with HTTP 401 and a
    # ``WWW-Authenticate`` header per RFC 6750. When unset (the default)
    # the middleware treats the claim as advisory and skips the check, so
    # existing deployments do not break on upgrade.
    #
    # Supplied as a comma-separated list in env vars
    # (``BERNSTEIN_AUTH_EXPECTED_RESOURCE="https://a.example,https://b.example"``)
    # or as a single string. Any-match semantics - the token only has to
    # match one entry in the list.
    expected_resource: str = ""

    # Issue #5030 -- audiences whose tokens must carry a proof of possession
    # (RFC 8705: an ``x5t#S256`` confirmation naming the X.509-SVID leaf the
    # holder must present).  Comma-separated, supplied as
    # ``BERNSTEIN_AUTH_BOUND_AUDIENCES``.  Binding is opt-in per audience, so
    # an audience absent from this list keeps working unchanged on upgrade.
    #
    # This list only decides which audiences *must* be bound.  A token that
    # already carries a confirmation claim is checked whatever this says: the
    # binding lives in the credential, so clearing the list cannot downgrade
    # an issued token back to a bearer token.
    bound_audiences: str = ""

    # Sub-configs
    oidc: OIDCConfig = Field(default_factory=OIDCConfig)
    saml: SAMLConfig = Field(default_factory=SAMLConfig)


@dataclass(frozen=True)
class ParsedSAMLAssertion:
    """Parsed claims extracted from a SAML assertion."""

    subject: str
    email: str
    display_name: str
    groups: list[str]
    attributes: dict[str, list[str]] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# JWT token handling (HMAC-based, no external dependency beyond stdlib)
# ---------------------------------------------------------------------------


def _b64url_encode(data: bytes) -> str:
    """Base64url encode without padding."""
    import base64

    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(s: str) -> bytes:
    """Decode canonical unpadded base64url from a JOSE segment."""
    import base64

    decoded = base64.b64decode(s + "=" * (-len(s) % 4), altchars=b"-_", validate=True)
    if _b64url_encode(decoded) != s:
        raise ValueError("non-canonical base64url encoding")
    return decoded


def decode_jwt_header_unverified(token: str) -> dict[str, Any] | None:
    """Decode the JOSE header of a compact JWT without verifying its signature.

    Callers may use this to read routing metadata such as ``kid`` when looking
    up a verification key in a JWKS. It must NEVER be used to select the
    verification algorithm or make authorization decisions.
    """
    if not token.isascii():
        return None
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        header: object = json.loads(_b64url_decode(parts[0]))
    except Exception:
        return None
    if not isinstance(header, dict):
        return None
    return cast("dict[str, Any]", header)


def decode_jwt_unverified(token: str) -> dict[str, Any] | None:
    """Decode JWT claims without verifying the signature.

    This is used only for local cache metadata such as expiry timestamps.
    It must not be used for authorization decisions.
    """
    if not token.isascii():
        return None
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        claims: object = json.loads(_b64url_decode(parts[1]))
    except Exception:
        return None
    if not isinstance(claims, dict):
        return None
    return cast("dict[str, Any]", claims)


def extract_jwt_expiry(token: str) -> float | None:
    """Return the ``exp`` claim from a JWT without verifying the signature."""
    claims = decode_jwt_unverified(token)
    if claims is None:
        return None
    exp = claims.get("exp")
    if isinstance(exp, int | float) and not isinstance(exp, bool):
        return float(exp)
    return None


def _sign_eddsa_jwt_input(signing_input: bytes, key: object) -> bytes:
    """Sign *signing_input* with Ed25519 private key material or a KMS signer.

    Routes PEM parsing through the lineage signer custody boundary so private
    key loading stays confined to that single module. Public keys and arbitrary
    shared-secret strings are explicitly rejected.
    """
    from pathlib import Path

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    from bernstein.core.persistence.lineage_signer import (
        LineageSignerError,
        _load_ed25519_private,  # pyright: ignore[reportPrivateUsage]
    )

    if isinstance(key, Ed25519PublicKey):
        msg = "EdDSA signing requires a private key, got Ed25519PublicKey"
        raise TypeError(msg)

    if isinstance(key, str | bytes):
        raw = key.encode("utf-8") if isinstance(key, str) else key
        if not raw.lstrip().startswith(b"-----BEGIN PRIVATE KEY-----"):
            msg = "EdDSA signing requires a PKCS#8 PEM Ed25519 private key or KMSAdapter"
            raise ValueError(msg)
        try:
            private_key = _load_ed25519_private(raw, Path("<jwt-eddsa-private-key>"))
        except LineageSignerError as exc:
            msg = f"EdDSA signing key is not a valid Ed25519 private key: {exc}"
            raise ValueError(msg) from exc
        return private_key.sign(signing_input)

    sign_fn = getattr(key, "sign", None)
    if callable(sign_fn):
        try:
            signature = sign_fn(signing_input)
        except TypeError as exc:
            msg = "EdDSA signing requires an Ed25519 private key or KMSAdapter"
            raise TypeError(msg) from exc
        if not isinstance(signature, bytes) or len(signature) != 64:
            msg = "EdDSA signer must return a 64-byte raw Ed25519 signature"
            raise ValueError(msg)
        return signature

    msg = f"EdDSA signing requires an Ed25519 private key or KMSAdapter, got {type(key).__name__}"
    raise TypeError(msg)


def _coerce_ed25519_public_key(key: object) -> Ed25519PublicKey | None:
    """Coerce supported public-key representations to ``Ed25519PublicKey``.

    Accepts an ``Ed25519PublicKey`` instance, SPKI PEM (``bytes`` or ``str``),
    raw 32-byte public key ``bytes``, or an RFC 8037 OKP/Ed25519 public JWK
    mapping. Private keys, KMS signers, and JWKs carrying private ``d``
    material are rejected so verification operates strictly on public material.
    """
    from collections.abc import Mapping

    from cryptography.exceptions import UnsupportedAlgorithm
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
        Ed25519PublicKey,
    )

    if isinstance(key, Ed25519PrivateKey) or callable(getattr(key, "sign", None)):
        return None
    if isinstance(key, Ed25519PublicKey):
        return key
    if isinstance(key, Mapping):
        jwk = cast("Mapping[str, Any]", key)
        if "d" in jwk:
            return None
        if jwk.get("kty") != "OKP" or jwk.get("crv") != "Ed25519":
            return None
        x_val = jwk.get("x")
        if not isinstance(x_val, str) or not x_val:
            return None
        try:
            raw_pub = _b64url_decode(x_val)
        except Exception:
            return None
        if len(raw_pub) != 32:
            return None
        try:
            return Ed25519PublicKey.from_public_bytes(raw_pub)
        except ValueError:
            return None
    if isinstance(key, str | bytes):
        raw = key.encode("utf-8") if isinstance(key, str) else key
        if raw.lstrip().startswith(b"-----BEGIN PUBLIC KEY-----"):
            try:
                loaded = serialization.load_pem_public_key(raw)
            except (ValueError, TypeError, UnsupportedAlgorithm):
                return None
            return loaded if isinstance(loaded, Ed25519PublicKey) else None
        if isinstance(key, bytes) and len(key) == 32:
            try:
                return Ed25519PublicKey.from_public_bytes(key)
            except ValueError:
                return None
    return None


def create_jwt(
    claims: dict[str, Any],
    secret: str | bytes | Ed25519PrivateKey | DetachedSigner,
    algorithm: str = "HS256",
    expiry_seconds: int = 86400,
    *,
    kid: str | None = None,
) -> str:
    """Create a signed JWT token.

    Supports symmetric HMAC (``HS256``, ``HS384``, ``HS512``) and asymmetric
    Ed25519 (``EdDSA``). When *kid* is supplied it is stamped into the JOSE
    header so verifiers can resolve the matching key in a JWKS.
    """
    header: dict[str, str] = {"alg": algorithm, "typ": "JWT"}
    if kid is not None:
        if not kid.strip():
            msg = "JWT kid must be a non-empty string"
            raise ValueError(msg)
        header["kid"] = kid
    now = int(time.time())
    payload = claims | {
        "iat": now,
        "exp": now + expiry_seconds,
        "jti": uuid.uuid4().hex,
    }

    header_b64 = _b64url_encode(json.dumps(header, separators=(",", ":")).encode())
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode())
    signing_input = f"{header_b64}.{payload_b64}"

    if algorithm in {"HS256", "HS384", "HS512"}:
        if not isinstance(secret, str | bytes):
            msg = f"{algorithm} signing requires a str or bytes secret, got {type(secret).__name__}"
            raise TypeError(msg)
        key_bytes = secret.encode("utf-8") if isinstance(secret, str) else secret
        digest = {"HS256": hashlib.sha256, "HS384": hashlib.sha384, "HS512": hashlib.sha512}[algorithm]
        sig = hmac.new(key_bytes, signing_input.encode("ascii"), digest).digest()
    elif algorithm == "EdDSA":
        sig = _sign_eddsa_jwt_input(signing_input.encode("ascii"), secret)
    else:
        msg = f"Unsupported algorithm: {algorithm}"
        raise ValueError(msg)

    return f"{signing_input}.{_b64url_encode(sig)}"


def verify_jwt(
    token: str,
    secret: str | bytes | Ed25519PublicKey | Mapping[str, Any],
    algorithm: str = "HS256",
    *,
    kid: str | None = None,
) -> dict[str, Any] | None:
    """Verify and decode a JWT token. Returns claims dict or None if invalid.

    The verification algorithm is selected strictly by the caller's *algorithm*
    argument, never by the unverified token header. For ``EdDSA``, *secret*
    must be public key material (``Ed25519PublicKey``, SPKI PEM, 32-byte raw
    public key, or OKP/Ed25519 JWK).
    """
    if not token.isascii():
        return None
    parts = token.split(".")
    if len(parts) != 3:
        return None

    header_b64, payload_b64, sig_b64 = parts

    try:
        raw_header: object = json.loads(_b64url_decode(header_b64))
    except Exception:
        return None
    if not isinstance(raw_header, dict):
        return None
    header = cast("dict[str, Any]", raw_header)

    header_alg = header.get("alg")
    if not isinstance(header_alg, str) or header_alg.lower() == "none" or header_alg != algorithm:
        return None
    if kid is not None and header.get("kid") != kid:
        return None

    try:
        actual = _b64url_decode(sig_b64)
    except Exception:
        return None

    signing_input = f"{header_b64}.{payload_b64}"
    if algorithm in {"HS256", "HS384", "HS512"}:
        if not isinstance(secret, str | bytes):
            return None
        key_bytes = secret.encode("utf-8") if isinstance(secret, str) else secret
        digest = {"HS256": hashlib.sha256, "HS384": hashlib.sha384, "HS512": hashlib.sha512}[algorithm]
        expected = hmac.new(key_bytes, signing_input.encode("ascii"), digest).digest()
        if not hmac.compare_digest(expected, actual):
            return None
    elif algorithm == "EdDSA":
        from cryptography.exceptions import InvalidSignature

        public_key = _coerce_ed25519_public_key(secret)
        if public_key is None or len(actual) != 64:
            return None
        try:
            public_key.verify(actual, signing_input.encode("ascii"))
        except InvalidSignature:
            return None
    else:
        return None

    try:
        raw_claims: object = json.loads(_b64url_decode(payload_b64))
    except Exception:
        return None
    if not isinstance(raw_claims, dict):
        return None
    claims = cast("dict[str, Any]", raw_claims)

    exp = claims.get("exp", 0)
    if not isinstance(exp, int | float) or isinstance(exp, bool) or time.time() > exp:
        return None

    return claims


# ---------------------------------------------------------------------------
# Group → Role mapper
# ---------------------------------------------------------------------------


def parse_group_role_map(raw: str) -> dict[str, AuthRole]:
    """Parse a comma-separated group=role mapping string.

    Example: "admins=admin,developers=operator,everyone=viewer"
    """
    mapping: dict[str, AuthRole] = {}
    if not raw.strip():
        return mapping
    for entry in raw.split(","):
        entry = entry.strip()
        if "=" not in entry:
            continue
        group, role_str = entry.split("=", 1)
        group = group.strip()
        role_str = role_str.strip().lower()
        try:
            mapping[group] = AuthRole(role_str)
        except ValueError:
            logger.warning("Invalid role %r in group mapping for group %r", role_str, group)
    return mapping


def resolve_role(
    user_groups: list[str],
    group_role_map: dict[str, AuthRole],
    default_role: AuthRole = AuthRole.VIEWER,
) -> AuthRole:
    """Resolve the highest-privilege role from a user's SSO groups.

    Admin > Operator > Viewer. First match at each level wins.
    """
    _ROLE_PRIORITY = {AuthRole.ADMIN: 0, AuthRole.OPERATOR: 1, AuthRole.VIEWER: 2}
    best_role = default_role
    best_priority = _ROLE_PRIORITY.get(default_role, 2)

    for group in user_groups:
        role = group_role_map.get(group)
        if role is not None:
            priority = _ROLE_PRIORITY.get(role, 2)
            if priority < best_priority:
                best_role = role
                best_priority = priority

    return best_role


# ---------------------------------------------------------------------------
# Auth store - file-based persistence in .sdd/auth/
# ---------------------------------------------------------------------------


class AuthStore:
    """File-based storage for users, sessions, and device auth requests.

    Data is stored in .sdd/auth/ as JSON files:
    - .sdd/auth/users/{user_id}.json
    - .sdd/auth/sessions/{session_id}.json
    - .sdd/auth/devices/{device_code}.json
    - .sdd/auth/group_mappings.json
    """

    def __init__(self, sdd_dir: Path) -> None:
        self._base = sdd_dir / "auth"
        self._users_dir = self._base / "users"
        self._sessions_dir = self._base / "sessions"
        self._devices_dir = self._base / "devices"
        self._audit_chain = AuditChainStore(sdd_dir / "audit")
        self._ensure_dirs()

    def _ensure_dirs(self) -> None:
        for d in (self._users_dir, self._sessions_dir, self._devices_dir):
            d.mkdir(parents=True, exist_ok=True)

    # -- Users --

    def save_user(self, user: AuthUser) -> None:
        path = self._users_dir / f"{user.id}.json"
        path.write_text(json.dumps(user.to_dict(), indent=2))

    def get_user(self, user_id: str) -> AuthUser | None:
        path = self._users_dir / f"{user_id}.json"
        if not path.exists():
            return None
        try:
            return AuthUser.from_dict(json.loads(path.read_text()))
        except (json.JSONDecodeError, KeyError) as exc:
            logger.warning("Failed to load user %s: %s", user_id, exc)
            return None

    def find_user_by_email(self, email: str) -> AuthUser | None:
        for path in self._users_dir.glob(_JSON_GLOB):
            try:
                data = json.loads(path.read_text())
                if data.get("email") == email:
                    return AuthUser.from_dict(data)
            except (json.JSONDecodeError, KeyError):
                continue
        return None

    def find_user_by_sso_subject(self, provider: str, subject: str) -> AuthUser | None:
        for path in self._users_dir.glob(_JSON_GLOB):
            try:
                data = json.loads(path.read_text())
                if data.get("sso_provider") == provider and data.get("sso_subject") == subject:
                    return AuthUser.from_dict(data)
            except (json.JSONDecodeError, KeyError):
                continue
        return None

    def list_users(self) -> list[AuthUser]:
        users: list[AuthUser] = []
        for path in self._users_dir.glob(_JSON_GLOB):
            try:
                users.append(AuthUser.from_dict(json.loads(path.read_text())))
            except (json.JSONDecodeError, KeyError):
                continue
        return users

    # -- Sessions --

    def save_session(self, session: AuthSession) -> None:
        path = self._sessions_dir / f"{session.id}.json"
        path.write_text(json.dumps(session.to_dict(), indent=2))

    def get_session(self, session_id: str) -> AuthSession | None:
        path = self._sessions_dir / f"{session_id}.json"
        if not path.exists():
            return None
        try:
            return AuthSession.from_dict(json.loads(path.read_text()))
        except (json.JSONDecodeError, KeyError):
            return None

    def revoke_session(self, session_id: str) -> bool:
        session = self.get_session(session_id)
        if session is None:
            return False
        session.revoked = True
        session.revoked_at = time.time()
        try:
            from bernstein.core.security.audit_chain import record_identity_revoked

            record = record_identity_revoked(
                chain=self._audit_chain,
                session_id=session.id,
                user_id=session.user_id,
                revoked_at=session.revoked_at,
            )
            session.revocation_chain_position = record.details.get("prev_chain_digest", "")
        except Exception:
            logger.warning("Could not record revocation chain event for session %s", session_id)
        self.save_session(session)
        return True

    def revoke_user_sessions(self, user_id: str) -> int:
        count = 0
        for path in self._sessions_dir.glob(_JSON_GLOB):
            try:
                data = json.loads(path.read_text())
                if data.get("user_id") == user_id and not data.get("revoked", False):
                    data["revoked"] = True
                    data["revoked_at"] = time.time()
                    try:
                        from bernstein.core.security.audit_chain import record_identity_revoked

                        record = record_identity_revoked(
                            chain=self._audit_chain,
                            session_id=data["id"],
                            user_id=user_id,
                            revoked_at=data["revoked_at"],
                        )
                        data["revocation_chain_position"] = record.details.get("prev_chain_digest", "")
                    except Exception:
                        logger.warning("Could not record revocation chain event for session %s", data.get("id"))
                    self.save_session(AuthSession.from_dict(data))
                    count += 1
            except (json.JSONDecodeError, KeyError):
                continue
        return count

    def cleanup_expired_sessions(self) -> int:
        """Remove expired session files. Returns count removed."""
        now = time.time()
        count = 0
        for path in self._sessions_dir.glob(_JSON_GLOB):
            try:
                data = json.loads(path.read_text())
                if data.get("expires_at", 0) < now:
                    path.unlink()
                    count += 1
            except (json.JSONDecodeError, OSError):
                continue
        return count

    # -- Device auth --

    def save_device_request(self, req: DeviceAuthRequest) -> None:
        path = self._devices_dir / f"{req.device_code}.json"
        path.write_text(
            json.dumps(
                {
                    "device_code": req.device_code,
                    "user_code": req.user_code,
                    "created_at": req.created_at,
                    "expires_at": req.expires_at,
                    "authorized": req.authorized,
                    "user_id": req.user_id,
                    "poll_interval_s": req.poll_interval_s,
                },
                indent=2,
            )
        )

    def get_device_request(self, device_code: str) -> DeviceAuthRequest | None:
        path = self._devices_dir / f"{device_code}.json"
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text())
            return DeviceAuthRequest(
                device_code=data["device_code"],
                user_code=data["user_code"],
                created_at=data["created_at"],
                expires_at=data["expires_at"],
                authorized=data.get("authorized", False),
                user_id=data.get("user_id"),
                poll_interval_s=data.get("poll_interval_s", 5),
            )
        except (json.JSONDecodeError, KeyError):
            return None

    def find_device_by_user_code(self, user_code: str) -> DeviceAuthRequest | None:
        for path in self._devices_dir.glob(_JSON_GLOB):
            try:
                data = json.loads(path.read_text())
                if data.get("user_code") == user_code:
                    return DeviceAuthRequest(
                        device_code=data["device_code"],
                        user_code=data["user_code"],
                        created_at=data["created_at"],
                        expires_at=data["expires_at"],
                        authorized=data.get("authorized", False),
                        user_id=data.get("user_id"),
                        poll_interval_s=data.get("poll_interval_s", 5),
                    )
            except (json.JSONDecodeError, KeyError):
                continue
        return None

    def delete_device_request(self, device_code: str) -> None:
        path = self._devices_dir / f"{device_code}.json"
        if path.exists():
            path.unlink()

    def cleanup_expired_devices(self) -> int:
        now = time.time()
        count = 0
        for path in self._devices_dir.glob(_JSON_GLOB):
            try:
                data = json.loads(path.read_text())
                if data.get("expires_at", 0) < now:
                    path.unlink()
                    count += 1
            except (json.JSONDecodeError, OSError):
                continue
        return count

    # -- Group mappings (from file, supplements env var config) --

    def load_group_mappings(self) -> dict[str, AuthRole]:
        path = self._base / "group_mappings.json"
        if not path.exists():
            return {}
        try:
            raw = json.loads(path.read_text())
            mapping: dict[str, AuthRole] = {}
            for group, role_str in raw.items():
                try:
                    mapping[group] = AuthRole(role_str)
                except ValueError:
                    logger.warning("Invalid role %r for group %r in mappings file", role_str, group)
            return mapping
        except (json.JSONDecodeError, OSError):
            return {}

    def save_group_mappings(self, mappings: dict[str, AuthRole]) -> None:
        path = self._base / "group_mappings.json"
        path.write_text(json.dumps({g: r.value for g, r in mappings.items()}, indent=2))


# ---------------------------------------------------------------------------
# Auth service - orchestrates authentication flows
# ---------------------------------------------------------------------------


_SAML_NS = {
    "samlp": "urn:oasis:names:tc:SAML:2.0:protocol",
    "saml": "urn:oasis:names:tc:SAML:2.0:assertion",
    "ds": "http://www.w3.org/2000/09/xmldsig#",
}


def _normalize_idp_cert(raw: str) -> str:
    """Normalize an IdP X.509 certificate from config into PEM form.

    Accepts either a full PEM block or a bare base64 body (as often
    pasted in env vars). ``\\n`` escape sequences are expanded into
    real newlines so that ``BERNSTEIN_SAML_IDP_X509_CERT`` values stored
    in ``.env`` files parse correctly.
    """
    cert = raw.strip()
    if not cert:
        return ""
    # Decode literal "\n" sequences to real newlines (common in .env files).
    cert = cert.replace("\\n", "\n")
    if "BEGIN CERTIFICATE" in cert:
        return cert
    # Re-wrap bare base64 payloads as a standard PEM block.
    body = "".join(cert.split())
    lines = [body[i : i + 64] for i in range(0, len(body), 64)]
    return "-----BEGIN CERTIFICATE-----\n" + "\n".join(lines) + "\n-----END CERTIFICATE-----\n"


def _verify_saml_signature(xml_bytes: bytes, idp_x509_cert: str) -> bytes:
    """Verify the XML signature on a SAML response/assertion.

    Args:
        xml_bytes: The raw (base64-decoded) SAML XML payload.
        idp_x509_cert: The IdP signing certificate (PEM) from
            :attr:`SAMLConfig.idp_x509_cert`.

    Returns:
        The canonical bytes of the element covered by the signature - the
        ``signed_xml`` returned by ``signxml``. Only this payload may be
        trusted; the raw input must not be parsed for claims.

    Raises:
        SAMLSignatureError: If no certificate is configured, the signxml
            library is unavailable, the signature is missing, or the
            signature does not verify (tampered, forged, or signed by
            another key).
    """
    if not idp_x509_cert.strip():
        msg = (
            "SAML is enabled but BERNSTEIN_SAML_IDP_X509_CERT is not set; "
            "refusing to accept assertions without a configured IdP cert"
        )
        raise SAMLSignatureError(msg)

    try:
        from lxml import etree
        from signxml import InvalidInput, InvalidSignature, XMLVerifier
    except ImportError as exc:  # pragma: no cover - hard dependency
        msg = "signxml/lxml not installed; cannot validate SAML signatures"
        raise SAMLSignatureError(msg) from exc

    cert_pem = _normalize_idp_cert(idp_x509_cert)

    try:
        # resolve_entities=False mitigates XXE; see prior audit.
        parser = etree.XMLParser(resolve_entities=False, no_network=True)
        root = etree.fromstring(xml_bytes, parser=parser)
    except etree.XMLSyntaxError as exc:
        msg = f"SAML assertion is not well-formed XML: {exc}"
        raise SAMLSignatureError(msg) from exc

    try:
        verified = XMLVerifier().verify(root, x509_cert=cert_pem)
    except (InvalidSignature, InvalidInput) as exc:
        # signxml raises InvalidSignature for tampered / untrusted / missing
        # <ds:Signature>. InvalidInput covers malformed signature structure.
        msg = f"SAML signature verification failed: {exc}"
        raise SAMLSignatureError(msg) from exc
    except Exception as exc:  # signxml wraps lower-level crypto errors broadly
        msg = f"SAML signature verification error: {exc}"
        raise SAMLSignatureError(msg) from exc

    # ``XMLVerifier.verify`` returns a list of results only when the
    # signature configuration expects more than one reference; this call
    # uses the default (``expect_references=1``), so the result is a single
    # ``VerifyResult``.
    signed_element = cast("VerifyResult", verified).signed_xml
    if signed_element is None:
        msg = "SAML signature verification returned no signed payload"
        raise SAMLSignatureError(msg)

    # Return the canonical bytes of the element that was actually signed -
    # following signxml's "see what is signed" guidance.
    return etree.tostring(signed_element)  # type: ignore[no-any-return]


def _saml_status_ok(root: Any) -> bool:
    """Return True if the SAML response status is Success."""
    status_code = root.find(".//samlp:Status/samlp:StatusCode", _SAML_NS)
    if status_code is None:
        return True
    status_value = status_code.get("Value", "")
    if "Success" not in status_value:
        logger.error("SAML response status: %s", status_value)
        return False
    return True


def _extract_saml_claims(root: Any) -> tuple[str, dict[str, list[str]]]:
    """Extract subject and attributes from a parsed SAML XML tree.

    Accepts either a ``<samlp:Response>`` root (existing callers) or a
    bare ``<saml:Assertion>`` root (produced by ``signxml`` when only the
    inner assertion is signed).
    """
    _assertion_tag = f"{{{_SAML_NS['saml']}}}Assertion"
    assertion = root if root.tag == _assertion_tag else root.find(".//saml:Assertion", _SAML_NS)
    if assertion is None:
        return "", {}

    name_id_el = assertion.find("saml:Subject/saml:NameID", _SAML_NS)
    subject = name_id_el.text if name_id_el is not None and name_id_el.text else ""

    attributes: dict[str, list[str]] = {}
    for attr_stmt in assertion.findall("saml:AttributeStatement/saml:Attribute", _SAML_NS):
        attr_name = attr_stmt.get("Name", "")
        values = [v.text for v in attr_stmt.findall("saml:AttributeValue", _SAML_NS) if v.text]
        if attr_name and values:
            attributes[attr_name] = values
    return subject, attributes


def _build_saml_assertion(
    subject: str, attributes: dict[str, list[str]], saml_config: Any
) -> ParsedSAMLAssertion | None:
    """Build a ParsedSAMLAssertion from extracted claims, or None if invalid."""
    email = (attributes.get(saml_config.attr_email, [""]) or [""])[0] or subject
    display_name = (attributes.get(saml_config.attr_name, [""]) or [""])[0] or email
    groups = attributes.get(saml_config.attr_groups, [])

    if not subject and not email:
        logger.error("SAML response missing both NameID and email attribute")
        return None

    return ParsedSAMLAssertion(
        subject=subject or email,
        email=email,
        display_name=display_name,
        groups=groups,
        attributes=attributes,
    )


class AuthService:
    """Central authentication service.

    Manages OIDC/SAML flows, JWT issuance, session management,
    and user lifecycle.
    """

    def __init__(
        self,
        config: SSOConfig,
        store: AuthStore,
        audit_chain: AuditChainStore | None = None,
    ) -> None:
        self.config = config
        self.store = store
        # Issue #5030 -- where proof-of-possession refusals are anchored. A
        # deployment without a chain still refuses the token; it just cannot
        # prove afterwards which proof failed, so wire one wherever the
        # service is constructed.
        self._audit_chain = audit_chain
        self._group_role_map: dict[str, AuthRole] = {}
        self._oidc_discovery: dict[str, Any] | None = None
        self._load_group_mappings()

    def _load_group_mappings(self) -> None:
        """Merge env-var and file-based group mappings."""
        self._group_role_map = parse_group_role_map(self.config.group_role_map)
        file_mappings = self.store.load_group_mappings()
        # File mappings take precedence over env var
        self._group_role_map.update(file_mappings)

    @property
    def group_role_map(self) -> dict[str, AuthRole]:
        return self._group_role_map.copy()

    # -- OIDC --

    async def oidc_discover(self) -> dict[str, Any]:
        """Fetch OIDC discovery document (cached)."""
        if self._oidc_discovery is not None:
            return self._oidc_discovery

        import httpx

        oidc = self.config.oidc
        discovery_url = f"{oidc.issuer_url.rstrip('/')}/.well-known/openid-configuration"
        async with httpx.AsyncClient() as client:
            resp = await client.get(discovery_url, timeout=10.0)
            resp.raise_for_status()
            self._oidc_discovery = resp.json()
        return self._oidc_discovery  # type: ignore[return-value]

    def get_oidc_auth_url(self, state: str, discovery: dict[str, Any] | None = None) -> str:
        """Build the OIDC authorization URL for redirect."""
        oidc = self.config.oidc
        auth_endpoint = oidc.authorization_endpoint
        if not auth_endpoint and discovery:
            auth_endpoint = discovery.get("authorization_endpoint", "")

        from urllib.parse import urlencode

        params = {
            "response_type": "code",
            "client_id": oidc.client_id,
            "redirect_uri": oidc.redirect_uri,
            "scope": oidc.scopes,
            "state": state,
        }
        return f"{auth_endpoint}?{urlencode(params)}"

    async def oidc_exchange_code(self, code: str) -> dict[str, Any] | None:
        """Exchange an authorization code for tokens."""
        import httpx

        oidc = self.config.oidc
        discovery = await self.oidc_discover()
        token_endpoint = oidc.token_endpoint or discovery.get("token_endpoint", "")

        async with httpx.AsyncClient() as client:
            resp = await client.post(
                token_endpoint,
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": oidc.redirect_uri,
                    "client_id": oidc.client_id,
                    "client_secret": oidc.client_secret,
                },
                timeout=10.0,
            )
            if resp.status_code != 200:
                # ``resp.text`` from an IdP token endpoint can echo back the
                # client_secret or contain an ``access_token`` even on
                # non-200 paths (some IdPs return tokens with HTTP 4xx); mask
                # the body before it reaches stdout/log files.
                from bernstein.core.security.redactor import mask

                # nosemgrep: python.lang.security.audit.logging.logger-credential-leak.python-logger-credential-disclosure  # noqa: E501
                logger.error(
                    "OIDC token exchange failed: %s %s",
                    resp.status_code,
                    mask(resp.text),
                )
                return None
            return resp.json()  # type: ignore[no-any-return]

    async def oidc_get_userinfo(self, access_token: str) -> dict[str, Any] | None:
        """Fetch user info from the OIDC provider."""
        import httpx

        oidc = self.config.oidc
        discovery = await self.oidc_discover()
        userinfo_endpoint = oidc.userinfo_endpoint or discovery.get("userinfo_endpoint", "")

        async with httpx.AsyncClient() as client:
            resp = await client.get(
                userinfo_endpoint,
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=10.0,
            )
            if resp.status_code != 200:
                logger.error("OIDC userinfo failed: %s", resp.status_code)
                return None
            return resp.json()  # type: ignore[no-any-return]

    async def handle_oidc_callback(
        self, code: str, ip_address: str = "", user_agent: str = ""
    ) -> tuple[AuthUser, str] | None:
        """Complete OIDC flow: exchange code → get userinfo → create/update user → issue JWT.

        Returns (user, jwt_token) or None on failure.
        """
        tokens = await self.oidc_exchange_code(code)
        if not tokens:
            return None

        access_token = tokens.get("access_token", "")
        userinfo = await self.oidc_get_userinfo(access_token)
        if not userinfo:
            return None

        subject = str(userinfo.get("sub", ""))
        email = str(userinfo.get("email", ""))
        name = str(userinfo.get("name", userinfo.get("preferred_username", email)))
        groups: list[str] = userinfo.get("groups", [])
        if isinstance(groups, str):
            groups = [groups]

        user = self._upsert_user(
            provider="oidc",
            subject=subject,
            email=email,
            display_name=name,
            groups=groups,
        )
        token = self._issue_token(user, ip_address=ip_address, user_agent=user_agent)
        return user, token

    # -- SAML --

    def get_saml_auth_redirect_url(self, relay_state: str = "") -> str:
        """Build SAML AuthnRequest redirect URL.

        Generates a minimal SAML 2.0 AuthnRequest using HTTP-Redirect binding.
        """
        import base64
        import zlib
        from urllib.parse import urlencode

        saml = self.config.saml
        request_id = f"_bernstein_{uuid.uuid4().hex}"
        issue_instant = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        authn_request = f"""<samlp:AuthnRequest
    xmlns:samlp="urn:oasis:names:tc:SAML:2.0:protocol"
    xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion"
    ID="{request_id}"
    Version="2.0"
    IssueInstant="{issue_instant}"
    Destination="{saml.idp_sso_url}"
    AssertionConsumerServiceURL="{saml.sp_acs_url}"
    ProtocolBinding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST">
    <saml:Issuer>{saml.sp_entity_id}</saml:Issuer>
    <samlp:NameIDPolicy Format="urn:oasis:names:tc:SAML:2.0:nameid-format:emailAddress"
        AllowCreate="true"/>
</samlp:AuthnRequest>"""

        # Deflate and base64 encode per SAML HTTP-Redirect binding spec
        compressed = zlib.compress(authn_request.encode())[2:-4]  # raw deflate
        encoded = base64.b64encode(compressed).decode()

        params: dict[str, str] = {"SAMLRequest": encoded}
        if relay_state:
            params["RelayState"] = relay_state
        return f"{saml.idp_sso_url}?{urlencode(params)}"

    def parse_saml_assertion(self, assertion_xml: str) -> ParsedSAMLAssertion | None:
        """Parse a SAML assertion XML payload into normalized Bernstein claims.

        Uses ``defusedxml.ElementTree`` instead of stdlib ``xml.etree`` so that
        DTDs, external entities, and *internal* entity expansion are refused
        outright. stdlib ``xml.etree`` happily expands nested internal entities,
        which is sufficient for a billion-laughs / quadratic-blowup DoS even
        though ``xml.etree`` blocks external entities by default.
        """
        # defusedxml.ElementTree is a drop-in for xml.etree.ElementTree and
        # re-exports stdlib ``ParseError``; it additionally raises
        # ``DefusedXmlException`` (ValueError subclass) when it detects a
        # disallowed construct such as an internal ENTITY declaration.
        from defusedxml import ElementTree as ET
        from defusedxml.common import DefusedXmlException

        try:
            root = ET.fromstring(assertion_xml)
        except ET.ParseError as exc:
            logger.error("Failed to parse SAML assertion XML: %s", exc)
            return None
        except DefusedXmlException as exc:
            # Internal entity expansion, DTD, or external entity reference.
            # Never trust the payload - reject and let the caller return 401.
            logger.error("Rejecting unsafe SAML assertion XML: %s", type(exc).__name__)
            return None

        if not _saml_status_ok(root):
            return None

        subject, attributes = _extract_saml_claims(root)
        return _build_saml_assertion(subject, attributes, self.config.saml)

    def handle_saml_response(
        self, saml_response_b64: str, ip_address: str = "", user_agent: str = ""
    ) -> tuple[AuthUser, str] | None:
        """Process SAML Response from IdP ACS POST.

        Validates the XML signature on the SAML payload against the IdP's
        configured X.509 certificate (see :attr:`SAMLConfig.idp_x509_cert`),
        then parses the signed assertion to extract user attributes.

        Returns ``(user, jwt_token)`` on success, ``None`` on any failure
        (malformed input, missing / invalid signature, missing IdP cert,
        malformed assertion). Failures are logged; the caller surfaces a
        401 to the SAML ACS endpoint.

        The raw (potentially attacker-controlled) XML is never parsed for
        claims. Only the subtree returned by ``signxml.XMLVerifier.verify``
        is trusted, per the "see what is signed" best practice.
        """
        import base64

        try:
            xml_bytes = base64.b64decode(saml_response_b64)
        except Exception as exc:
            logger.error("Failed to base64-decode SAML response: %s", exc)
            return None

        try:
            signed_bytes = _verify_saml_signature(xml_bytes, self.config.saml.idp_x509_cert)
        except SAMLSignatureError as exc:
            # SECURITY: reject - do NOT fall back to parsing the unsigned XML.
            logger.error("Rejecting SAML response: %s", exc)
            return None

        assertion = self.parse_saml_assertion(signed_bytes.decode("utf-8"))
        if assertion is None:
            return None

        user = self._upsert_user(
            provider="saml",
            subject=assertion.subject,
            email=assertion.email,
            display_name=assertion.display_name,
            groups=assertion.groups,
        )
        token = self._issue_token(user, ip_address=ip_address, user_agent=user_agent)
        return user, token

    def get_saml_sp_metadata(self) -> str:
        """Generate SAML SP metadata XML."""
        saml = self.config.saml
        return f"""<?xml version="1.0"?>
<md:EntityDescriptor xmlns:md="urn:oasis:names:tc:SAML:2.0:metadata"
    entityID="{saml.sp_entity_id}">
    <md:SPSSODescriptor
        protocolSupportEnumeration="urn:oasis:names:tc:SAML:2.0:protocol"
        AuthnRequestsSigned="false"
        WantAssertionsSigned="true">
        <md:NameIDFormat>urn:oasis:names:tc:SAML:2.0:nameid-format:emailAddress</md:NameIDFormat>
        <md:AssertionConsumerService
            Binding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST"
            Location="{saml.sp_acs_url}"
            index="0"
            isDefault="true"/>
    </md:SPSSODescriptor>
</md:EntityDescriptor>"""

    # -- User lifecycle --

    def _upsert_user(
        self,
        provider: str,
        subject: str,
        email: str,
        display_name: str,
        groups: list[str],
    ) -> AuthUser:
        """Create or update a user from SSO claims."""
        existing = self.store.find_user_by_sso_subject(provider, subject)
        role = resolve_role(
            groups,
            self._group_role_map,
            AuthRole(self.config.default_role),
        )

        if existing:
            existing.email = email
            existing.display_name = display_name
            existing.role = role
            existing.sso_groups = groups
            existing.last_login_at = time.time()
            self.store.save_user(existing)
            return existing

        user = AuthUser(
            id=uuid.uuid4().hex[:12],
            email=email,
            display_name=display_name,
            role=role,
            sso_provider=provider,
            sso_subject=subject,
            sso_groups=groups,
        )
        self.store.save_user(user)
        return user

    # -- Token issuance --

    def bound_audiences(self) -> frozenset[str]:
        """Return the audiences whose tokens must carry a proof of possession."""
        from bernstein.core.security.token_binding import parse_bound_audiences

        return parse_bound_audiences(self.config.bound_audiences)

    def issue_bound_token(
        self,
        user: AuthUser,
        *,
        audience: str = "",
        svid_reference: SvidReference | None = None,
        ip_address: str = "",
        user_agent: str = "",
    ) -> str:
        """Issue a token for *user*, optionally bound to an X.509-SVID (#5030).

        With *svid_reference* the token carries an RFC 8705 ``cnf`` claim
        holding the SVID leaf's ``x5t#S256`` thumbprint: it is then usable only
        on a connection that presents that same leaf, so a copy lifted out of a
        log, a trace, or a model context is inert.

        Args:
            user: The principal the token speaks for.
            audience: The audience the token is minted for, recorded as ``aud``.
            svid_reference: The SVID the holder must present. Required when
                *audience* is one of :meth:`bound_audiences`.
            ip_address: Recorded on the session.
            user_agent: Recorded on the session.

        Raises:
            AuthenticationError: If *audience* requires a binding and no SVID
                reference was supplied. Issuing an unbound token for a bound
                audience would hand out exactly the credential the audience
                refuses to accept.
        """
        if not svid_reference and audience and audience in self.bound_audiences():
            msg = f"audience {audience!r} requires proof-of-possession binding; no SVID reference supplied"
            raise AuthenticationError(msg)
        return self._issue_token(
            user,
            ip_address=ip_address,
            user_agent=user_agent,
            audience=audience,
            svid_reference=svid_reference,
        )

    def _issue_token(
        self,
        user: AuthUser,
        ip_address: str = "",
        user_agent: str = "",
        *,
        audience: str = "",
        svid_reference: SvidReference | None = None,
    ) -> str:
        """Issue a JWT token for a user and create a session."""
        session = AuthSession(
            user_id=user.id,
            expires_at=time.time() + self.config.session_expiry_seconds,
            ip_address=ip_address,
            user_agent=user_agent,
        )
        self.store.save_session(session)

        binding_claims: dict[str, Any] = {}
        if audience:
            binding_claims["aud"] = audience
        if svid_reference is not None:
            from bernstein.core.security.token_binding import (
                CNF_CLAIM,
                SVID_ID_CLAIM,
                confirmation_claim,
                x5t_s256_from_svid_reference,
            )

            binding_claims[CNF_CLAIM] = confirmation_claim(x5t_s256_from_svid_reference(svid_reference))
            binding_claims[SVID_ID_CLAIM] = svid_reference.spiffe_id

        return create_jwt(
            claims={
                "sub": user.id,
                "email": user.email,
                "role": user.role.value,
                "session_id": session.id,
                # Signed into the token so the auth middleware can bind the
                # request's tenant from the credential.  The value comes from
                # the persisted user record, never from the login request, so
                # a caller cannot influence which tenant their token carries.
                "tenant_id": normalize_tenant_id(user.tenant_id),
            }
            | binding_claims,
            secret=self.config.jwt_secret,
            algorithm=self.config.jwt_algorithm,
            expiry_seconds=self.config.jwt_expiry_seconds,
        )

    def validate_token(
        self,
        token: str,
        *,
        presented_cert_pem: bytes | None = None,
    ) -> tuple[AuthUser, dict[str, Any]] | None:
        """Validate a JWT token and return (user, claims) or None.

        *presented_cert_pem* is the client certificate the caller presented on
        this connection, when the transport supplied one. A token carrying an
        RFC 8705 confirmation claim is usable only on a connection presenting
        the certificate it names (#5030); the refusal is anchored in the audit
        chain and names which proof failed.
        """
        claims = verify_jwt(token, self.config.jwt_secret, self.config.jwt_algorithm)
        if not claims:
            return None

        # Verify session is still valid
        session_id = claims.get("session_id", "")
        if session_id:
            session = self.store.get_session(session_id)
            if session and not session.is_valid:
                return None

        user_id = claims.get("sub", "")
        user = self.store.get_user(user_id)
        if not user:
            return None

        # Proof of possession last: the checks above establish that the bytes
        # are a genuine, unexpired, still-authorised credential.  Recording a
        # refusal for anything weaker would let an unauthenticated caller
        # append to the audit chain at will.
        if self.check_token_binding(claims, presented_cert_pem=presented_cert_pem) is not None:
            return None

        return user, claims

    def check_token_binding(
        self,
        claims: dict[str, Any],
        *,
        presented_cert_pem: bytes | None = None,
    ) -> BindingRefusal | None:
        """Check a validated token's proof of possession, recording refusals (#5030).

        Returns ``None`` when the token may be used on this connection, or the
        :class:`~bernstein.core.security.token_binding.BindingRefusal` naming
        the failed check. Every refusal is appended to the audit chain when one
        is configured, so a replayed credential leaves a record that names the
        SVID that should have been presented and verifies offline.
        """
        from bernstein.core.security.token_binding import verify_token_binding

        refusal = verify_token_binding(
            claims,
            presented_cert_pem=presented_cert_pem,
            bound_audiences=self.bound_audiences(),
        )
        if refusal is None:
            return None

        # Only the verdict and the identifiers it names are logged; the token
        # and the certificate never reach a log line.
        logger.warning(
            "Token binding refused: %s (audience=%s, spiffe_id=%s)",
            refusal.code.value,
            sanitize_log(refusal.audience),
            sanitize_log(refusal.spiffe_id),
        )
        if self._audit_chain is not None:
            from bernstein.core.security.audit_chain import record_token_binding_refusal

            record_token_binding_refusal(
                chain=self._audit_chain,
                refusal_hash=refusal.content_hash(),
                refusal_code=refusal.code.value,
                audience=refusal.audience,
                spiffe_id=refusal.spiffe_id,
                expected_thumbprint=refusal.expected_thumbprint,
                presented_thumbprint=refusal.presented_thumbprint,
                session_id=refusal.session_id,
                detail=refusal.detail,
            )
        return refusal

    def validate_legacy_token(self, token: str) -> bool:
        """Check if a token matches the legacy bearer token."""
        legacy = self.config.legacy_token
        if not legacy:
            return False
        return hmac.compare_digest(token, legacy)

    # -- Device flow --

    def create_device_request(self) -> DeviceAuthRequest:
        """Create a new device authorization request for CLI auth."""
        req = DeviceAuthRequest()
        self.store.save_device_request(req)
        return req

    def authorize_device(self, user_code: str, user: AuthUser) -> bool:
        """Authorize a device code (called from web dashboard after SSO login)."""
        req = self.store.find_device_by_user_code(user_code)
        if not req or time.time() > req.expires_at:
            return False
        req.authorized = True
        req.user_id = user.id
        self.store.save_device_request(req)
        return True

    def poll_device_token(self, device_code: str) -> tuple[str, str] | None:
        """Poll for device authorization. Returns (jwt_token, "complete") or None.

        Returns:
            ("token", "complete") if authorized
            None if pending, expired, or not found
        """
        req = self.store.get_device_request(device_code)
        if not req:
            return None
        if time.time() > req.expires_at:
            self.store.delete_device_request(device_code)
            return None
        if not req.authorized or not req.user_id:
            return None

        user = self.store.get_user(req.user_id)
        if not user:
            return None

        token = self._issue_token(user)
        self.store.delete_device_request(device_code)
        return token, "complete"

    # -- Logout --

    def logout(self, session_id: str) -> bool:
        """Revoke a session."""
        return self.store.revoke_session(session_id)

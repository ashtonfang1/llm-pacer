"""Credential classification for key-aware lanes. Never stores the credential itself."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from typing import Dict, Iterable, Optional
from urllib.parse import parse_qs

# Lane bindings. A lane is bound to the first credential class that uses it:
# a static key fingerprint, or this shared marker for rotating / keyless traffic.
STATIC = "static"
ROTATING = "rotating"
NONE = "none"
SHARED = "shared"

# Lanes and /status need a stable id per key, never the key itself. The salt is per
# process, so a fingerprint cannot be matched against another run's /status output
# and a leaked status cannot be dictionary-tested offline.
_SALT = os.urandom(16)

# One name for the override, shared with the header stripper in upstream.py.
CREDENTIAL_OVERRIDE_HEADER = "x-pacer-credential"

_AUTH_VALUE_SCHEMES = ("bearer", "token", "key", "apikey", "api-key")
_STATIC_HEADERS = ("x-api-key", "x-goog-api-key", "api-key")
_QUERY_KEYS = ("key", "api_key", "apikey", "api-key")

# OAuth access tokens rotate and map to one account quota. Handing each refresh a
# fresh RPM/RPD window would defeat the pacer, so they stay on a shared lane.
_ROTATING_PREFIXES = ("1//", "ya29.", "sk-ant-oat", "ghu_", "gho_", "ghs_")


@dataclass(frozen=True)
class Credential:
    kind: str
    fingerprint: Optional[str] = None


def is_rotating_token(value: str, extra_prefixes: Iterable[str] = ()) -> bool:
    token = value.strip()
    if not token:
        return True
    prefixes = tuple(p.lower() for p in _ROTATING_PREFIXES + tuple(extra_prefixes))
    if token.lower().startswith(prefixes):
        return True
    # A JWT is a short-lived session credential, not a long-lived API key.
    return token.startswith("eyJ") and token.count(".") >= 2


def fingerprint(value: str) -> str:
    """Eight hex characters of a salted digest; the raw value never leaves here."""
    return hashlib.blake2s(
        value.encode("utf-8", errors="replace"), digest_size=4, key=_SALT
    ).hexdigest()


def _query_value(raw_query: str) -> str:
    if not raw_query:
        return ""
    params = parse_qs(raw_query)
    for name in _QUERY_KEYS:
        value = (params.get(name) or [""])[0].strip()
        if value:
            return value
    return ""


def _static_from_headers(
    lower_headers: Dict[str, str],
    raw_query: str,
    extra_prefixes: Iterable[str] = (),
) -> Optional[Credential]:
    for name in _STATIC_HEADERS:
        value = lower_headers.get(name, "")
        if value and not is_rotating_token(value, extra_prefixes):
            return Credential(STATIC, fingerprint(value))
    value = _query_value(raw_query)
    if value and not is_rotating_token(value, extra_prefixes):
        return Credential(STATIC, fingerprint(value))
    return None


def _forced_credential(
    lower_headers: Dict[str, str], raw_query: str
) -> Optional[Credential]:
    """Honour an explicit `X-Pacer-Credential` override.

    `shared` marks an opaque rotating token, `none` treats the request as keyless,
    and a header/query name chooses which credential to key by when a gateway key in
    `Authorization` masks the provider key the upstream actually charges. A named
    source with no value is keyless too: falling back to a different credential would
    bind the lane to something the caller explicitly did not choose.
    """
    choice = lower_headers.get(CREDENTIAL_OVERRIDE_HEADER, "").lower()
    if not choice:
        return None
    if choice == "shared":
        return Credential(ROTATING)
    if choice == "none":
        return Credential(NONE)
    if choice in _STATIC_HEADERS:
        value = lower_headers.get(choice, "")
        return Credential(STATIC, fingerprint(value)) if value else Credential(NONE)
    if choice in ("key", "query"):
        value = _query_value(raw_query)
        return Credential(STATIC, fingerprint(value)) if value else Credential(NONE)
    if choice in ("authorization", "bearer"):
        auth = lower_headers.get("authorization", "")
        value = auth.partition(" ")[2].strip() or auth
        return Credential(STATIC, fingerprint(value)) if value else Credential(NONE)
    return Credential(NONE)


def classify_credential(
    headers: Dict[str, str],
    raw_query: str = "",
    shared_token_prefixes: Iterable[str] = (),
) -> Credential:
    """Classify the credential a request carries without storing it.

    - A long-lived API key (`Bearer`/`Token`/`Key`, Basic, `x-api-key`,
      `x-goog-api-key`, `api-key`, Gemini `?key=`) is STATIC and gets a fingerprint.
    - OAuth tokens, JWTs and signed `Authorization` schemes (AWS SigV4, OAuth1,
      Digest, ...) are ROTATING: every request carries a different value, so they
      share a lane instead of creating a new one per signature.
    - No credential at all is NONE.

    If `Authorization` is a rotating session token but a static provider key is
    injected in another header (a JWT front door plus `x-api-key`), the static key
    wins: that is the credential whose quota the upstream actually charges.
    """
    lower = {k.lower(): str(v).strip() for k, v in headers.items()}
    forced = _forced_credential(lower, raw_query)
    if forced is not None:
        return forced

    auth = lower.get("authorization", "")

    if auth:
        scheme, separator, rest = auth.partition(" ")
        lowered_scheme = scheme.lower()

        if lowered_scheme in _AUTH_VALUE_SCHEMES:
            value = rest.strip() if separator else ""
            if value and not is_rotating_token(value, shared_token_prefixes):
                return Credential(STATIC, fingerprint(value))
            injected = _static_from_headers(lower, raw_query, shared_token_prefixes)
            if injected is not None:
                return injected
            return Credential(ROTATING if value else NONE)

        if separator and lowered_scheme == "basic":
            # Basic credentials are stable per user, unlike signed schemes.
            return Credential(STATIC, fingerprint(auth))

        if not separator:
            # A bare credential with no scheme is a key, not a signature.
            if not is_rotating_token(auth, shared_token_prefixes):
                return Credential(STATIC, fingerprint(auth))
            return _static_from_headers(
                lower, raw_query, shared_token_prefixes
            ) or Credential(ROTATING)

        # AWS4-HMAC-SHA256, OAuth, Digest and friends sign every request.
        return _static_from_headers(
            lower, raw_query, shared_token_prefixes
        ) or Credential(ROTATING)

    return _static_from_headers(lower, raw_query, shared_token_prefixes) or Credential(NONE)


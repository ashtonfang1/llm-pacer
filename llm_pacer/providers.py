"""Universal protocol detection, path auto-healing, dynamic routing & token reconciliation."""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from typing import Dict, Iterable, Optional, Set
from urllib.parse import parse_qs, urlparse

from .config import BUILTIN_PROVIDER_PRESETS


@dataclass
class RequestProfile:
    provider: str               # Target rate-limit lane (e.g. "gemini", "groq", "dynamic:api.x.ai")
    model: str                  # Extracted model ID (never rewritten)
    upstream_path_and_query: str
    is_streaming: bool
    is_sse: bool
    estimated_tokens: int
    wire_format: str = "openai"  # "gemini", "anthropic", "openai", or "passthrough"
    dynamic_upstream_url: Optional[str] = None
    is_websocket: bool = False
    credential: Optional[str] = None  # short salted fingerprint, never the key itself


_GEMINI_MODEL_RE = re.compile(
    r"^/(?:gemini/)?(v\d+(?:beta|alpha)?/models/([^/:?]+)(?::([^/?]+))?.*)$"
)
_BARE_GEMINI_MODEL_RE = re.compile(r"^/models/([^/:?]+):([^/?]+)(.*)$")

# Matches /https://host/path OR /https:/host/path (if client collapsed //) OR /u/https://host/path
_DYNAMIC_URL_IN_PATH_RE = re.compile(r"^/(?:u/)?(https?|wss?):/+([^/?#]+)(/.*)?$", re.IGNORECASE)

_VERSION_SEG_RE = re.compile(r"^v\d+(?:beta|alpha)?$", re.IGNORECASE)

# Lanes and /status need a stable id per credential, never the credential itself.
# The salt is per process, so a fingerprint cannot be matched against the /status
# output of another run, and a leaked status cannot be dictionary-tested offline.
_CREDENTIAL_SALT = os.urandom(16)
_CREDENTIAL_QUERY_KEYS = ("key", "api_key", "apikey", "api-key")
_AUTH_SCHEMES = ("bearer", "token", "key", "apikey", "api-key")
# OAuth access tokens rotate and share one account quota. Treating each refresh as a
# new key would hand out a fresh RPM/RPD window every hour, which is how a pacer
# stops pacing, so these stay on the provider lane.
_ROTATING_TOKEN_PREFIXES = ("ya29.", "sk-ant-oat", "ghu_", "gho_", "ghs_")


def _is_rotating_oauth_token(value: str) -> bool:
    token = value.strip()
    if not token:
        return True
    if token.lower().startswith(_ROTATING_TOKEN_PREFIXES):
        return True
    # A JWT is a short-lived session credential, not a long-lived API key.
    return token.startswith("eyJ") and token.count(".") >= 2


def credential_fingerprint(headers: Dict[str, str], raw_query: str = "") -> Optional[str]:
    """Fingerprint the static API credential in a request, if it carries one.

    Recognises `Authorization` (Bearer, Token, Key and custom schemes such as Basic),
    `x-api-key`, `x-goog-api-key`, `api-key` and Gemini's `?key=` parameter. Only eight
    hex characters of a salted BLAKE2s digest leave this function; the raw value is
    never stored, logged or echoed. Rotating OAuth tokens return None so they keep
    sharing the provider lane instead of resetting a fresh quota window per refresh.
    """
    lower = {k.lower(): str(v).strip() for k, v in headers.items()}
    value = ""

    auth = lower.get("authorization", "")
    if auth:
        scheme, _, rest = auth.partition(" ")
        if scheme.lower() in _AUTH_SCHEMES:
            value = rest.strip()
        else:
            value = auth  # Basic or a custom scheme: fingerprint the whole header

    if not value:
        value = (
            lower.get("x-goog-api-key")
            or lower.get("x-api-key")
            or lower.get("api-key")
            or ""
        )

    if not value and raw_query:
        params = parse_qs(raw_query)
        for query_key in _CREDENTIAL_QUERY_KEYS:
            candidate = (params.get(query_key) or [""])[0].strip()
            if candidate:
                value = candidate
                break

    if not value or _is_rotating_oauth_token(value):
        return None
    return hashlib.blake2s(
        value.encode("utf-8", errors="replace"), digest_size=4, key=_CREDENTIAL_SALT
    ).hexdigest()

# Path segments that are standard API roots, NOT custom provider lane names
_NON_LANE_FIRST_SEGMENTS: Set[str] = {
    "v1",
    "v1beta",
    "v1alpha",
    "v2",
    "v3",
    "v4",
    "api",
    "models",
    "chat",
    "completions",
    "responses",
    "messages",
    "complete",
    "embeddings",
    "moderations",
    "images",
    "audio",
    "files",
    "batches",
    "fine_tuning",
    "assistants",
    "threads",
    "vector_stores",
    "realtime",
    "_pacer",
    "healthz",
    "u",
}

# Bare standard endpoints that expect /v1 when upstream base URL has no version segment
_BARE_V1_PREFIXES = (
    "/chat/completions",
    "/completions",
    "/responses",
    "/messages",
    "/complete",
    "/embeddings",
    "/moderations",
    "/models",
    "/images/",
    "/audio/",
    "/files",
    "/batches",
    "/fine_tuning/",
    "/assistants",
    "/threads",
    "/vector_stores",
    "/realtime",
)


def collapse_duplicate_versions(path: str) -> str:
    """Normalize duplicate slashes and accidental double version prefixes (/v1/v1, /v1/v1beta, etc.)."""
    if not path:
        return "/"
    clean = re.sub(r"/{2,}", "/", path)
    if not clean.startswith("/"):
        clean = "/" + clean

    # Collapse repeated identical version segments: /v1/v1/... -> /v1/..., /api/v1/v1/... -> /api/v1/...
    prev = None
    while clean != prev:
        prev = clean
        clean = re.sub(
            r"(^|/)(v\d+(?:beta|alpha)?)/\2(?=/|$)",
            r"\1\2",
            clean,
            flags=re.IGNORECASE,
        )
        # Heal /v1/v1beta/... -> /v1beta/... when a /v1 base URL meets a /v1beta SDK path
        clean = re.sub(
            r"(^|/)v1/(v\d+(?:beta|alpha))(?=/|$)",
            r"\1\2",
            clean,
            flags=re.IGNORECASE,
        )
    return clean


def normalize_request_path(path: str, wire_format: str = "auto", base_has_version: bool = False) -> str:
    """Auto-heal sloppy CLI paths (/v1/v1/..., bare /chat/completions, bare /messages, etc.)."""
    clean = collapse_duplicate_versions(path)

    # Bare Gemini /models/{model}:{action} -> /v1beta/models/{model}:{action}
    m_bare_gem = _BARE_GEMINI_MODEL_RE.match(clean)
    if m_bare_gem and not base_has_version:
        return f"/v1beta{clean}"

    # Check if clean path already begins with a version or namespace segment (/v1, /v1beta, /api, /openai)
    segs = [s for s in clean.split("/") if s]
    if not segs:
        return "/"

    if _VERSION_SEG_RE.match(segs[0]) or segs[0].lower() in ("api", "openai"):
        return clean

    # If upstream base_url doesn't already carry a version segment, prepend /v1 to bare standard endpoints
    if not base_has_version:
        for bare in _BARE_V1_PREFIXES:
            if clean == bare or clean.startswith(bare.rstrip("/") + "/"):
                return f"/v1{clean}"

    return clean


def join_upstream_path(upstream_base_url: str, path_and_query: str) -> str:
    """Join upstream_base_url's path with request path, algebraically deduplicating /v1 overlaps."""
    parsed_base = urlparse(upstream_base_url)
    base_path = collapse_duplicate_versions(parsed_base.path) if parsed_base.path else ""
    if base_path == "/":
        base_path = ""

    if "?" in path_and_query:
        req_path, query_part = path_and_query.split("?", 1)
        query_suffix = f"?{query_part}"
    else:
        req_path = path_and_query
        query_suffix = ""

    base_segs = [s for s in base_path.split("/") if s]
    base_has_version = any(_VERSION_SEG_RE.match(s) for s in base_segs)

    # First collapse duplicate versions in req_path; if req_path came pre-healed as /v1/... when base_has_version
    # is True (e.g. base=/api/paas/v4 and req=/v1/chat/completions), strip synthetic leading v1 if base has v2/v3/v4!
    collapsed_req = collapse_duplicate_versions(req_path)
    norm_req = normalize_request_path(collapsed_req, base_has_version=base_has_version)
    req_segs = [s for s in norm_req.split("/") if s]

    if not base_segs:
        joined = "/" + "/".join(req_segs)
        return f"{joined}{query_suffix}"

    if not req_segs:
        joined = "/" + "/".join(base_segs)
        return f"{joined}{query_suffix}"

    # Special case 1: Google's OpenAI-compatible base `/v1beta/openai` + `/v1/chat/completions`
    if (
        len(base_segs) >= 2
        and _VERSION_SEG_RE.match(base_segs[-2])
        and base_segs[-1].lower() == "openai"
        and req_segs[0].lower() == "v1"
    ):
        req_segs = req_segs[1:]
    # Special case 2: Base ends with another version like `/v4` or `/v2`, and client/healer prefixed `/v1`
    elif (
        _VERSION_SEG_RE.match(base_segs[-1])
        and base_segs[-1].lower() != "v1"
        and req_segs[0].lower() == "v1"
    ):
        req_segs = req_segs[1:]

    # Deduplicate longest suffix of base_segs matching prefix of req_segs
    max_k = min(len(base_segs), len(req_segs))
    overlap = 0
    for k in range(max_k, 0, -1):
        if [s.lower() for s in base_segs[-k:]] == [s.lower() for s in req_segs[:k]]:
            overlap = k
            break

    merged = base_segs + req_segs[overlap:]
    joined = "/" + "/".join(merged)
    return f"{joined}{query_suffix}"


def _normalize_ws_or_http_scheme(scheme: str) -> str:
    s = scheme.lower()
    if s == "ws":
        return "http"
    if s == "wss":
        return "https"
    return s


def detect_and_profile_request(
    method: str,
    raw_target: str,
    headers: Dict[str, str],
    body: bytes,
    known_lanes: Optional[Iterable[str]] = None,
    lane_wire_formats: Optional[Dict[str, str]] = None,
) -> RequestProfile:
    """Detect target provider lane and wire protocol without rewriting request payloads."""
    lower_headers = {k.lower(): v for k, v in headers.items()}
    is_websocket = (
        "upgrade" in lower_headers.get("connection", "").lower()
        and lower_headers.get("upgrade", "").lower() == "websocket"
    )

    valid_lanes: Set[str] = {"gemini", "anthropic", "openai"} | set(BUILTIN_PROVIDER_PRESETS.keys())
    if known_lanes is not None:
        valid_lanes |= {k.lower() for k in known_lanes}

    wire_map = {k.lower(): v.lower() for k, v in (lane_wire_formats or {}).items()}

    dynamic_upstream_url: Optional[str] = None
    explicit_lane: Optional[str] = None

    # 1. Check forward-proxy absolute URI: POST https://api.groq.com/openai/v1/chat/completions
    if re.match(r"^(https?|wss?)://", raw_target, flags=re.IGNORECASE):
        parsed_abs = urlparse(raw_target)
        scheme = _normalize_ws_or_http_scheme(parsed_abs.scheme)
        origin = f"{scheme}://{parsed_abs.netloc}"
        host_key = parsed_abs.netloc.lower() if parsed_abs.port not in (None, 80, 443) else (parsed_abs.hostname or "unknown").lower()
        explicit_lane = lower_headers.get("x-pacer-lane") or f"dynamic:{host_key}"
        dynamic_upstream_url = origin
        path = parsed_abs.path or "/"
        raw_query = parsed_abs.query
    else:
        # Note: inspect raw_target BEFORE urlparse if dynamic URL is embedded in path with its own query
        m_dyn = _DYNAMIC_URL_IN_PATH_RE.match(raw_target.split("?", 1)[0])
        parsed = urlparse(raw_target)
        raw_query = parsed.query
        if m_dyn:
            scheme = _normalize_ws_or_http_scheme(m_dyn.group(1))
            netloc = m_dyn.group(2)
            path = m_dyn.group(3) or "/"
            origin = f"{scheme}://{netloc}"
            p_orig = urlparse(origin)
            host_key = p_orig.netloc.lower() if p_orig.port not in (None, 80, 443) else (p_orig.hostname or netloc).lower()
            explicit_lane = lower_headers.get("x-pacer-lane") or f"dynamic:{host_key}"
            dynamic_upstream_url = origin
        else:
            path = parsed.path or "/"

    # 3. Check explicit routing headers (X-Pacer-Upstream / X-Pacer-Lane / X-Pacer-Provider)
    if dynamic_upstream_url is None and "x-pacer-upstream" in lower_headers:
        hdr_up = lower_headers["x-pacer-upstream"].strip()
        p_up = urlparse(hdr_up)
        if p_up.scheme and p_up.netloc:
            dynamic_upstream_url = hdr_up.rstrip("/")
            host_key = p_up.netloc.lower() if p_up.port not in (None, 80, 443) else (p_up.hostname or p_up.netloc).lower()
            explicit_lane = (
                lower_headers.get("x-pacer-lane")
                or lower_headers.get("x-pacer-provider")
                or f"dynamic:{host_key}"
            )

    if explicit_lane is None:
        hdr_lane = lower_headers.get("x-pacer-lane") or lower_headers.get("x-pacer-provider")
        if hdr_lane and hdr_lane.strip().lower() in valid_lanes:
            explicit_lane = hdr_lane.strip().lower()

    # 4. Check named lane path prefix: /<lane>/... (e.g., /groq/v1/chat/completions, /openrouter/v1/...)
    if explicit_lane is None:
        collapsed = collapse_duplicate_versions(path)
        m_seg = re.match(r"^/([a-zA-Z0-9._-]+)(/.*)?$", collapsed)
        if m_seg:
            candidate = m_seg.group(1).lower()
            if candidate not in _NON_LANE_FIRST_SEGMENTS and candidate in valid_lanes:
                explicit_lane = candidate
                path = m_seg.group(2) or "/"

    query = f"?{raw_query}" if raw_query else ""
    qparams = parse_qs(raw_query)

    payload: dict = {}
    if body:
        try:
            parsed_json = json.loads(body.decode("utf-8", errors="replace"))
            if isinstance(parsed_json, dict):
                payload = parsed_json
        except json.JSONDecodeError:
            payload = {}

    collapsed_path = collapse_duplicate_versions(path)

    # 5. Determine lane + wire format
    m_gemini = _GEMINI_MODEL_RE.match(collapsed_path) or _BARE_GEMINI_MODEL_RE.match(collapsed_path)
    is_gemini_openai_compat = "/openai/" in collapsed_path or collapsed_path.endswith("/openai")

    if explicit_lane is not None:
        lane = explicit_lane
        configured_wf = wire_map.get(lane, "auto")
        if configured_wf != "auto":
            wire_format = configured_wf
        elif (m_gemini or "x-goog-api-key" in lower_headers) and not is_gemini_openai_compat:
            wire_format = "gemini"
        elif (
            collapsed_path.startswith("/v1/messages")
            or collapsed_path == "/messages"
            or collapsed_path.startswith("/messages/")
            or "anthropic-version" in lower_headers
        ):
            wire_format = "anthropic"
        else:
            wire_format = "openai"
    else:
        # Native root protocol auto-detection
        if collapsed_path.startswith(("/v1beta/openai", "/v1/openai")):
            # Gemini's OpenAI-compatible endpoint: OpenAI wire format, Gemini quota.
            lane = "gemini"
            wire_format = "openai"
        elif (m_gemini or "x-goog-api-key" in lower_headers) and not is_gemini_openai_compat:
            lane = "gemini"
            wire_format = "gemini"
        elif (
            collapsed_path.startswith("/v1/messages")
            or collapsed_path == "/messages"
            or collapsed_path.startswith("/messages/")
            or "anthropic-version" in lower_headers
        ):
            lane = "anthropic"
            wire_format = "anthropic"
        else:
            lane = "openai"
            wire_format = "openai"

    # Normalize path according to wire_format
    clean_path = normalize_request_path(collapsed_path, wire_format=wire_format, base_has_version=False)

    # Extract model, streaming flags, and token estimates
    accept_sse = "text/event-stream" in lower_headers.get("accept", "").lower()
    query_stream = qparams.get("stream", [""])[0].lower() in ("true", "1")

    if wire_format == "gemini":
        m_gem_norm = _GEMINI_MODEL_RE.match(clean_path)
        model = m_gem_norm.group(2) if m_gem_norm else str(payload.get("model", "gemini-default"))
        action = (m_gem_norm.group(3) or "") if m_gem_norm else ""
        is_streaming = ("stream" in action.lower()) or bool(payload.get("stream", False)) or query_stream
        is_sse = is_streaming and (qparams.get("alt", [""])[0].lower() == "sse" or accept_sse)
        est_tokens = _estimate_gemini_tokens(body, payload)
    elif wire_format == "anthropic":
        model = str(payload.get("model", "claude-default"))
        is_streaming = bool(payload.get("stream", False)) or query_stream or accept_sse
        is_sse = is_streaming
        est_tokens = _estimate_anthropic_tokens(body, payload)
    else:
        model = str(payload.get("model") or qparams.get("model", ["openai-default"])[0])
        is_streaming = bool(payload.get("stream", False)) or query_stream or accept_sse
        is_sse = is_streaming and not is_websocket
        est_tokens = _estimate_openai_tokens(body, payload)

    return RequestProfile(
        provider=lane,
        model=model,
        upstream_path_and_query=f"{clean_path}{query}",
        is_streaming=is_streaming,
        is_sse=is_sse,
        estimated_tokens=est_tokens,
        wire_format=wire_format,
        dynamic_upstream_url=dynamic_upstream_url,
        is_websocket=is_websocket,
        credential=credential_fingerprint(headers, raw_query),
    )


def _char_token_estimate(raw_body: bytes) -> int:
    # Conservative ~3.8 chars per token for JSON payloads
    return max(1, int(len(raw_body) / 3.8))


def _estimate_gemini_tokens(raw_body: bytes, payload: dict) -> int:
    prompt_est = _char_token_estimate(raw_body)
    gen_cfg = payload.get("generationConfig") or {}
    out_buffer = min(int(gen_cfg.get("maxOutputTokens", 512) or 512), 1024)
    return prompt_est + out_buffer


def _estimate_anthropic_tokens(raw_body: bytes, payload: dict) -> int:
    prompt_est = _char_token_estimate(raw_body)
    out_buffer = min(int(payload.get("max_tokens", 512) or 512), 1024)
    return prompt_est + out_buffer


def _estimate_openai_tokens(raw_body: bytes, payload: dict) -> int:
    prompt_est = _char_token_estimate(raw_body)
    max_toks = (
        payload.get("max_completion_tokens")
        or payload.get("max_output_tokens")
        or payload.get("max_tokens")
        or 512
    )
    try:
        max_toks_int = int(max_toks)
    except (TypeError, ValueError):
        max_toks_int = 512
    return prompt_est + min(max(0, max_toks_int), 2048)


def extract_actual_tokens_from_json(wire_or_provider: str, data: dict) -> Optional[int]:
    """Extract authoritative total tokens across Gemini, Anthropic, OpenAI, and compatible gateways."""
    if not isinstance(data, dict):
        return None

    wf = wire_or_provider.lower()

    # 1. Try Gemini usageMetadata
    if wf == "gemini" or "usageMetadata" in data:
        usage = data.get("usageMetadata")
        if isinstance(usage, dict) and "totalTokenCount" in usage:
            return int(usage["totalTokenCount"])

    # 2. Try Anthropic message_start / message_delta / usage
    if wf == "anthropic" or data.get("type") in ("message_start", "message_delta"):
        if data.get("type") == "message_start":
            msg = data.get("message") or {}
            u = msg.get("usage") or {}
            if "input_tokens" in u:
                return int(u.get("input_tokens", 0)) + int(u.get("output_tokens", 0))
        usage = data.get("usage")
        if isinstance(usage, dict) and ("input_tokens" in usage or "output_tokens" in usage):
            if "total_tokens" not in usage:
                return int(usage.get("input_tokens", 0)) + int(usage.get("output_tokens", 0))

    # 3. Universal OpenAI / Groq / OpenRouter / DeepSeek / Responses API usage
    usage = data.get("usage")
    if isinstance(usage, dict):
        if "total_tokens" in usage and usage["total_tokens"] is not None:
            return int(usage["total_tokens"])
        if "prompt_tokens" in usage or "completion_tokens" in usage:
            return int(usage.get("prompt_tokens", 0) or 0) + int(usage.get("completion_tokens", 0) or 0)
        if "input_tokens" in usage or "output_tokens" in usage:
            return int(usage.get("input_tokens", 0) or 0) + int(usage.get("output_tokens", 0) or 0)

    # OpenAI /v1/responses nested response.usage
    resp = data.get("response")
    if isinstance(resp, dict) and isinstance(resp.get("usage"), dict):
        u = resp["usage"]
        if "total_tokens" in u and u["total_tokens"] is not None:
            return int(u["total_tokens"])
        if "input_tokens" in u or "output_tokens" in u:
            return int(u.get("input_tokens", 0) or 0) + int(u.get("output_tokens", 0) or 0)

    # Groq x_groq.usage fallback
    x_groq = data.get("x_groq")
    if isinstance(x_groq, dict) and isinstance(x_groq.get("usage"), dict):
        gu = x_groq["usage"]
        if "total_tokens" in gu:
            return int(gu["total_tokens"])

    return None


class StreamUsageTracker:
    """Incrementally parses SSE and NDJSON chunks without buffering to extract actual token usage."""

    def __init__(self, wire_or_provider: str) -> None:
        self.wire_format = wire_or_provider.lower()
        self._anthropic_input = 0
        self._anthropic_output = 0
        self._latest_total: Optional[int] = None
        self._remainder = ""

    def feed(self, chunk: bytes) -> None:
        text = self._remainder + chunk.decode("utf-8", errors="ignore")
        lines = text.split("\n")
        self._remainder = lines.pop()

        for line in lines:
            self._process_line(line)

    def flush(self) -> None:
        if self._remainder:
            self._process_line(self._remainder)
            self._remainder = ""

    def _process_line(self, line: str) -> None:
        stripped = line.strip()
        if not stripped or stripped.startswith(":"):
            return
        if stripped.startswith("data:"):
            data_str = stripped[5:].strip()
        elif stripped.startswith("{") and stripped.endswith("}"):
            data_str = stripped
        else:
            return

        if not data_str or data_str == "[DONE]":
            return
        try:
            obj = json.loads(data_str)
        except json.JSONDecodeError:
            return

        if not isinstance(obj, dict):
            return

        if obj.get("type") == "message_start":
            u = (obj.get("message") or {}).get("usage") or {}
            self._anthropic_input = int(u.get("input_tokens", self._anthropic_input) or 0)
            self._anthropic_output = int(u.get("output_tokens", self._anthropic_output) or 0)
            self._latest_total = self._anthropic_input + self._anthropic_output
        elif obj.get("type") == "message_delta":
            u = obj.get("usage") or {}
            self._anthropic_output = int(u.get("output_tokens", self._anthropic_output) or 0)
            self._latest_total = self._anthropic_input + self._anthropic_output
        else:
            extracted = extract_actual_tokens_from_json(self.wire_format, obj)
            if extracted is not None:
                self._latest_total = extracted

    @property
    def actual_tokens(self) -> Optional[int]:
        return self._latest_total

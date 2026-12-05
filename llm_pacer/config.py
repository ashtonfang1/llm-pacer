"""Configuration schema, well-known provider presets, and env/JSON loader for llm-pacer."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional


@dataclass
class ProviderLimits:
    """Rate limit and upstream configuration for a single LLM provider lane."""

    upstream_base_url: str
    rpm: int = 30
    tpm: int = 100_000
    rpd: int = 5_000
    concurrency: int = 3
    safety_margin: float = 0.92  # Stay slightly below hard window cliffs
    wire_format: str = "auto"    # "auto", "openai", "anthropic", "gemini", or "passthrough"


# Well-known provider route aliases (lazily instantiated on demand if not explicitly configured)
BUILTIN_PROVIDER_PRESETS: Dict[str, ProviderLimits] = {
    "openrouter": ProviderLimits(
        upstream_base_url="https://openrouter.ai/api/v1",
        rpm=60,
        tpm=200_000,
        rpd=10_000,
        concurrency=4,
    ),
    "groq": ProviderLimits(
        upstream_base_url="https://api.groq.com/openai/v1",
        rpm=30,
        tpm=60_000,
        rpd=14_400,
        concurrency=2,
    ),
    "deepseek": ProviderLimits(
        upstream_base_url="https://api.deepseek.com/v1",
        rpm=60,
        tpm=200_000,
        rpd=10_000,
        concurrency=4,
    ),
    "mistral": ProviderLimits(
        upstream_base_url="https://api.mistral.ai/v1",
        rpm=60,
        tpm=200_000,
        rpd=10_000,
        concurrency=3,
    ),
    "together": ProviderLimits(
        upstream_base_url="https://api.together.xyz/v1",
        rpm=60,
        tpm=200_000,
        rpd=10_000,
        concurrency=4,
    ),
    "xai": ProviderLimits(
        upstream_base_url="https://api.x.ai/v1",
        rpm=60,
        tpm=200_000,
        rpd=10_000,
        concurrency=3,
    ),
    "fireworks": ProviderLimits(
        upstream_base_url="https://api.fireworks.ai/inference/v1",
        rpm=60,
        tpm=200_000,
        rpd=10_000,
        concurrency=4,
    ),
    "cerebras": ProviderLimits(
        upstream_base_url="https://api.cerebras.ai/v1",
        rpm=30,
        tpm=60_000,
        rpd=14_400,
        concurrency=2,
    ),
    "perplexity": ProviderLimits(
        upstream_base_url="https://api.perplexity.ai",
        rpm=50,
        tpm=100_000,
        rpd=5_000,
        concurrency=3,
    ),
    "cohere": ProviderLimits(
        upstream_base_url="https://api.cohere.com/compatibility/v1",
        rpm=40,
        tpm=100_000,
        rpd=5_000,
        concurrency=3,
    ),
    "ollama": ProviderLimits(
        upstream_base_url="http://127.0.0.1:11434/v1",
        rpm=600,
        tpm=2_000_000,
        rpd=100_000,
        concurrency=2,
    ),
}

_RESERVED_ENV_PREFIXES = {
    "HOST",
    "PORT",
    "MAX",
    "HEARTBEAT",
    "BASE",
    "UPSTREAM",
    "ALLOW",
    "DEFAULT",
}

_ENV_PROVIDER_RE = re.compile(
    r"^PACER_([A-Z0-9_]+)_(UPSTREAM|RPM|TPM|RPD|CONCURRENCY|SAFETY_MARGIN|WIRE_FORMAT)$"
)


def _parse_bool(val: str, default: bool = True) -> bool:
    v = val.strip().lower()
    if v in ("1", "true", "yes", "on"):
        return True
    if v in ("0", "false", "no", "off"):
        return False
    return default


def _parse_prefixes(raw: str) -> List[str]:
    return [prefix.strip() for prefix in raw.split(",") if prefix.strip()]


@dataclass
class PacerConfig:
    """Global proxy, custom provider lanes, and dynamic upstream pacing configuration."""

    host: str = "127.0.0.1"
    port: int = 8787
    max_queue_size: int = 128
    max_queue_wait_sec: float = 300.0
    heartbeat_interval_sec: float = 8.0
    max_upstream_retries: int = 2
    base_backoff_sec: float = 2.0
    upstream_timeout_sec: float = 180.0
    allow_dynamic_upstreams: bool = True
    allow_connect_tunnel: bool = True
    # Give each distinct static API key its own lane. The first credential class a
    # provider sees keeps the provider lane, so single-key setups are unchanged;
    # additional keys get isolated windows and cooldowns instead of inheriting 429s.
    lane_by_key: bool = True
    # Cap for sibling key lanes; the provider's base lane does not count. Shared
    # traffic still gets one lane at the cap so it never inherits a static key's day.
    max_key_lanes: int = 256
    # Extra token prefixes that mark opaque rotating credentials as shared.
    shared_token_prefixes: List[str] = field(default_factory=list)
    default_provider_limits: ProviderLimits = field(
        default_factory=lambda: ProviderLimits(
            upstream_base_url="",
            rpm=30,
            tpm=100_000,
            rpd=10_000,
            concurrency=3,
            safety_margin=0.92,
        )
    )
    providers: Dict[str, ProviderLimits] = field(default_factory=dict)

    @classmethod
    def default(cls) -> "PacerConfig":
        providers: Dict[str, ProviderLimits] = {
            "gemini": ProviderLimits(
                upstream_base_url=os.getenv(
                    "PACER_GEMINI_UPSTREAM",
                    "https://generativelanguage.googleapis.com",
                ),
                rpm=int(os.getenv("PACER_GEMINI_RPM", "15")),
                tpm=int(os.getenv("PACER_GEMINI_TPM", "250000")),
                rpd=int(os.getenv("PACER_GEMINI_RPD", "1500")),
                concurrency=int(os.getenv("PACER_GEMINI_CONCURRENCY", "2")),
                wire_format="gemini",
            ),
            "anthropic": ProviderLimits(
                upstream_base_url=os.getenv(
                    "PACER_ANTHROPIC_UPSTREAM",
                    "https://api.anthropic.com",
                ),
                rpm=int(os.getenv("PACER_ANTHROPIC_RPM", "50")),
                tpm=int(os.getenv("PACER_ANTHROPIC_TPM", "40000")),
                rpd=int(os.getenv("PACER_ANTHROPIC_RPD", "10000")),
                concurrency=int(os.getenv("PACER_ANTHROPIC_CONCURRENCY", "3")),
                wire_format="anthropic",
            ),
            "openai": ProviderLimits(
                upstream_base_url=os.getenv(
                    "PACER_OPENAI_UPSTREAM",
                    "https://api.openai.com",
                ),
                rpm=int(os.getenv("PACER_OPENAI_RPM", "60")),
                tpm=int(os.getenv("PACER_OPENAI_TPM", "60000")),
                rpd=int(os.getenv("PACER_OPENAI_RPD", "10000")),
                concurrency=int(os.getenv("PACER_OPENAI_CONCURRENCY", "4")),
                wire_format="openai",
            ),
        }

        default_limits = ProviderLimits(
            upstream_base_url="",
            rpm=int(os.getenv("PACER_DEFAULT_RPM", "30")),
            tpm=int(os.getenv("PACER_DEFAULT_TPM", "100000")),
            rpd=int(os.getenv("PACER_DEFAULT_RPD", "10000")),
            concurrency=int(os.getenv("PACER_DEFAULT_CONCURRENCY", "3")),
            safety_margin=float(os.getenv("PACER_DEFAULT_SAFETY_MARGIN", "0.92")),
        )

        # Auto-discover arbitrary custom provider lanes from PACER_<NAME>_* environment variables
        discovered: Dict[str, Dict[str, str]] = {}
        for env_key, env_val in os.environ.items():
            m = _ENV_PROVIDER_RE.match(env_key)
            if not m:
                continue
            raw_name, field_key = m.group(1), m.group(2)
            first_token = raw_name.split("_", 1)[0]
            if raw_name in _RESERVED_ENV_PREFIXES or first_token in ("MAX", "BASE", "DEFAULT", "ALLOW"):
                continue
            lane_name = raw_name.lower().replace("_", "-")
            discovered.setdefault(lane_name, {})[field_key] = env_val

        for lane_name, fields in discovered.items():
            if lane_name in providers:
                target = providers[lane_name]
            elif lane_name in BUILTIN_PROVIDER_PRESETS:
                preset = BUILTIN_PROVIDER_PRESETS[lane_name]
                target = ProviderLimits(
                    upstream_base_url=preset.upstream_base_url,
                    rpm=preset.rpm,
                    tpm=preset.tpm,
                    rpd=preset.rpd,
                    concurrency=preset.concurrency,
                    safety_margin=preset.safety_margin,
                    wire_format=preset.wire_format,
                )
            elif "UPSTREAM" in fields:
                target = ProviderLimits(
                    upstream_base_url=fields["UPSTREAM"],
                    rpm=default_limits.rpm,
                    tpm=default_limits.tpm,
                    rpd=default_limits.rpd,
                    concurrency=default_limits.concurrency,
                    safety_margin=default_limits.safety_margin,
                )
            else:
                continue

            if "UPSTREAM" in fields:
                target.upstream_base_url = fields["UPSTREAM"]
            if "RPM" in fields:
                target.rpm = int(fields["RPM"])
            if "TPM" in fields:
                target.tpm = int(fields["TPM"])
            if "RPD" in fields:
                target.rpd = int(fields["RPD"])
            if "CONCURRENCY" in fields:
                target.concurrency = int(fields["CONCURRENCY"])
            if "SAFETY_MARGIN" in fields:
                target.safety_margin = float(fields["SAFETY_MARGIN"])
            if "WIRE_FORMAT" in fields:
                target.wire_format = fields["WIRE_FORMAT"].lower()
            providers[lane_name] = target

        return cls(
            providers=providers,
            default_provider_limits=default_limits,
            host=os.getenv("PACER_HOST", "127.0.0.1"),
            port=int(os.getenv("PACER_PORT", "8787")),
            max_queue_size=int(os.getenv("PACER_MAX_QUEUE_SIZE", "128")),
            max_queue_wait_sec=float(os.getenv("PACER_MAX_QUEUE_WAIT_SEC", "300.0")),
            heartbeat_interval_sec=float(os.getenv("PACER_HEARTBEAT_SEC", "8.0")),
            max_upstream_retries=int(os.getenv("PACER_MAX_RETRIES", "2")),
            base_backoff_sec=float(os.getenv("PACER_BASE_BACKOFF_SEC", "2.0")),
            upstream_timeout_sec=float(os.getenv("PACER_UPSTREAM_TIMEOUT_SEC", "180.0")),
            allow_dynamic_upstreams=_parse_bool(os.getenv("PACER_ALLOW_DYNAMIC_UPSTREAMS", "true"), True),
            allow_connect_tunnel=_parse_bool(os.getenv("PACER_ALLOW_CONNECT_TUNNEL", "true"), True),
            lane_by_key=_parse_bool(os.getenv("PACER_LANE_BY_KEY", "true"), True),
            max_key_lanes=int(os.getenv("PACER_MAX_KEY_LANES", "256")),
            shared_token_prefixes=_parse_prefixes(
                os.getenv("PACER_SHARED_TOKEN_PREFIXES", "")
            ),
        )

    @classmethod
    def from_file(cls, path: str | Path) -> "PacerConfig":
        cfg = cls.default()
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        for key in (
            "host",
            "port",
            "max_queue_size",
            "max_queue_wait_sec",
            "heartbeat_interval_sec",
            "max_upstream_retries",
            "base_backoff_sec",
            "upstream_timeout_sec",
            "allow_dynamic_upstreams",
            "allow_connect_tunnel",
            "lane_by_key",
            "max_key_lanes",
            "shared_token_prefixes",
        ):
            if key in raw:
                value = raw[key]
                if key in ("allow_dynamic_upstreams", "allow_connect_tunnel", "lane_by_key"):
                    value = _parse_bool(value, True) if isinstance(value, str) else bool(value)
                elif key == "max_key_lanes":
                    value = int(value)
                elif key == "shared_token_prefixes":
                    value = (
                        _parse_prefixes(value)
                        if isinstance(value, str)
                        else [str(prefix) for prefix in value]
                    )
                setattr(cfg, key, value)

        if "default_provider_limits" in raw and isinstance(raw["default_provider_limits"], dict):
            for dkey, dval in raw["default_provider_limits"].items():
                if hasattr(cfg.default_provider_limits, dkey):
                    setattr(cfg.default_provider_limits, dkey, dval)

        for raw_name, prov_data in raw.get("providers", {}).items():
            prov_name = raw_name.strip().strip("/").lower()
            if prov_name in cfg.providers:
                existing = cfg.providers[prov_name]
                for pkey, pval in prov_data.items():
                    if hasattr(existing, pkey):
                        setattr(existing, pkey, pval)
            else:
                preset = BUILTIN_PROVIDER_PRESETS.get(prov_name)
                merged = {
                    "upstream_base_url": preset.upstream_base_url if preset else "",
                    "rpm": preset.rpm if preset else cfg.default_provider_limits.rpm,
                    "tpm": preset.tpm if preset else cfg.default_provider_limits.tpm,
                    "rpd": preset.rpd if preset else cfg.default_provider_limits.rpd,
                    "concurrency": preset.concurrency if preset else cfg.default_provider_limits.concurrency,
                    "safety_margin": preset.safety_margin if preset else cfg.default_provider_limits.safety_margin,
                    "wire_format": preset.wire_format if preset else "auto",
                }
                for pkey, pval in prov_data.items():
                    if pkey in merged:
                        merged[pkey] = pval
                if not merged["upstream_base_url"]:
                    raise ValueError(
                        f"Provider '{prov_name}' in {path} must specify 'upstream_base_url'."
                    )
                cfg.providers[prov_name] = ProviderLimits(**merged)
        return cfg

    def resolve_preset_limits(self, lane_name: str) -> Optional[ProviderLimits]:
        """Return a fresh copy of a built-in provider preset if lane_name is known."""
        preset = BUILTIN_PROVIDER_PRESETS.get(lane_name.lower())
        if preset is None:
            return None
        return ProviderLimits(
            upstream_base_url=preset.upstream_base_url,
            rpm=preset.rpm,
            tpm=preset.tpm,
            rpd=preset.rpd,
            concurrency=preset.concurrency,
            safety_margin=preset.safety_margin,
            wire_format=preset.wire_format,
        )

    def build_dynamic_limits(self, upstream_base_url: str, wire_format: str = "auto") -> ProviderLimits:
        """Build isolated lane limits for a dynamically routed upstream origin."""
        d = self.default_provider_limits
        return ProviderLimits(
            upstream_base_url=upstream_base_url,
            rpm=d.rpm,
            tpm=d.tpm,
            rpd=d.rpd,
            concurrency=d.concurrency,
            safety_margin=d.safety_margin,
            wire_format=wire_format,
        )

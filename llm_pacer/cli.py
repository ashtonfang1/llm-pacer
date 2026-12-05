"""Command-line interface for llm-pacer."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys
import urllib.request
from typing import Dict

from . import __version__
from .config import PacerConfig, ProviderLimits
from .proxy import PacerProxyServer

CLI_CONFIG_TEMPLATES = (
    "shell",
    "all",
    "opencode",
    "codex",
    "goose",
    "aichat",
    "mods",
    "gemini",
    "claude",
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="llm-pacer",
        description=(
            "Universal local FIFO rate-limit queue, SSE heartbeat & multi-provider "
            "routing proxy for AI CLIs and SDKs (zero fallbacks)."
        ),
    )
    parser.add_argument("--version", action="version", version=f"llm-pacer {__version__}")

    sub = parser.add_subparsers(dest="command")

    # serve (default)
    serve_p = sub.add_parser("serve", help="Start the local rate-limiting proxy server")
    serve_p.add_argument("--config", "-c", help="Path to JSON configuration file")
    serve_p.add_argument("--host", help="Bind host (default: 127.0.0.1)")
    serve_p.add_argument("--port", "-p", type=int, help="Bind port (default: 8787)")
    serve_p.add_argument("--gemini-rpm", type=int, help="Override Gemini RPM limit")
    serve_p.add_argument("--gemini-tpm", type=int, help="Override Gemini TPM limit")
    serve_p.add_argument("--anthropic-rpm", type=int, help="Override Anthropic RPM limit")
    serve_p.add_argument("--openai-rpm", type=int, help="Override OpenAI RPM limit")
    serve_p.add_argument(
        "--set-rpm",
        action="append",
        default=[],
        metavar="LANE=RPM",
        help="Override or set RPM for any provider lane (e.g. --set-rpm groq=25)",
    )
    serve_p.add_argument(
        "--set-tpm",
        action="append",
        default=[],
        metavar="LANE=TPM",
        help="Override or set TPM for any provider lane (e.g. --set-tpm openrouter=150000)",
    )
    serve_p.add_argument(
        "--upstream",
        action="append",
        default=[],
        metavar="LANE=URL",
        help="Register or override upstream URL for a custom lane (e.g. --upstream vllm=http://127.0.0.1:8000/v1)",
    )
    serve_p.add_argument(
        "--lane-by-key",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Give each distinct API key its own queue, windows and 429 cooldown "
            "(default: on; use --no-lane-by-key to share one lane per provider)"
        ),
    )
    serve_p.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])

    # demo
    demo_p = sub.add_parser(
        "demo",
        help="Run a zero-key local demo of FIFO pacing, SSE heartbeats and telemetry",
    )
    demo_p.add_argument(
        "--requests",
        type=int,
        default=5,
        help="Number of streaming requests to fire at once (default: 5)",
    )

    # status
    status_p = sub.add_parser("status", help="Inspect live queue depths and RPM/TPM windows")
    status_p.add_argument("--url", default="http://127.0.0.1:8787/_pacer/status", help="Status endpoint URL")

    # env
    env_p = sub.add_parser(
        "env",
        help="Print shell exports and ready-to-copy config snippets for CLIs",
    )
    env_p.add_argument("--port", "-p", type=int, default=8787, help="Local proxy port")
    env_p.add_argument(
        "--cli",
        default="all",
        choices=CLI_CONFIG_TEMPLATES,
        help="Print raw config block for a specific CLI (default: all, shell-safe commented)",
    )

    return parser


def render_cli_snippet(cli_name: str, port: int) -> str:
    base = f"http://127.0.0.1:{port}"
    templates: Dict[str, str] = {
        "shell": (
            f'# --- Universal Base-URL Exports ({base}) ---\n'
            f'export GOOGLE_GEMINI_BASE_URL="{base}"\n'
            f'export GEMINI_API_BASE_URL="{base}"\n'
            f'export ANTHROPIC_BASE_URL="{base}"\n'
            f'export OPENAI_BASE_URL="{base}/v1"\n'
            f'export OPENAI_API_BASE="{base}/v1"\n'
            f'export GROQ_BASE_URL="{base}/groq/v1"\n'
            f'export OPENROUTER_BASE_URL="{base}/openrouter/v1"\n'
            f'export DEEPSEEK_BASE_URL="{base}/deepseek/v1"\n'
            f'# Disable SDK retry storms so llm-pacer paces bursts cleanly:\n'
            f'export OPENAI_MAX_RETRIES=0\n'
        ),
        "opencode": json.dumps(
            {
                "$schema": "https://opencode.ai/config.json",
                "provider": {
                    "openai": {"options": {"baseURL": f"{base}/v1"}},
                    "anthropic": {"options": {"baseURL": f"{base}/v1"}},
                    "google": {"options": {"baseURL": f"{base}/v1beta"}},
                    "openrouter": {"options": {"baseURL": f"{base}/openrouter/v1"}},
                    "groq": {"options": {"baseURL": f"{base}/groq/v1"}},
                },
            },
            indent=2,
        ),
        "codex": (
            f'# ~/.codex/config.toml (OpenAI Codex CLI v0.119+)\n'
            f'model_provider = "pacer_openai"\n\n'
            f'[model_providers.pacer_openai]\n'
            f'name = "OpenAI via llm-pacer"\n'
            f'base_url = "{base}/v1"\n'
            f'env_key = "OPENAI_API_KEY"\n'
            f'wire_api = "responses"\n\n'
            f'[model_providers.pacer_openrouter]\n'
            f'name = "OpenRouter via llm-pacer"\n'
            f'base_url = "{base}/openrouter/v1"\n'
            f'env_key = "OPENROUTER_API_KEY"\n'
            f'wire_api = "chat"\n'
        ),
        "goose": (
            f'# ~/.config/goose/config.yaml (or via `goose configure`)\n'
            f'GOOSE_PROVIDER: openai\n'
            f'OPENAI_HOST: {base}\n'
            f'OPENAI_BASE_PATH: v1/chat/completions\n'
            f'# For Anthropic in Goose:\n'
            f'# ANTHROPIC_HOST: {base}\n'
        ),
        "aichat": (
            f'# ~/.config/aichat/config.yaml\n'
            f'clients:\n'
            f'  - type: openai\n'
            f'    api_base: {base}/v1\n'
            f'  - type: claude\n'
            f'    api_base: {base}/v1\n'
            f'  - type: gemini\n'
            f'    api_base: {base}/v1beta\n'
            f'  - type: openai-compatible\n'
            f'    name: openrouter\n'
            f'    api_base: {base}/openrouter/v1\n'
            f'  - type: openai-compatible\n'
            f'    name: groq\n'
            f'    api_base: {base}/groq/v1\n'
        ),
        "mods": (
            f'# ~/.config/mods/mods.yml (Charmbracelet mods)\n'
            f'default-api: openai\n'
            f'apis:\n'
            f'  openai:\n'
            f'    base-url: {base}/v1\n'
            f'    api-key-env: OPENAI_API_KEY\n'
            f'  groq:\n'
            f'    base-url: {base}/groq/v1\n'
            f'    api-key-env: GROQ_API_KEY\n'
            f'  openrouter:\n'
            f'    base-url: {base}/openrouter/v1\n'
            f'    api-key-env: OPENROUTER_API_KEY\n'
        ),
        "gemini": json.dumps({"baseUrl": base}, indent=2),
        "claude": json.dumps({"env": {"ANTHROPIC_BASE_URL": base}}, indent=2),
    }

    if cli_name != "all":
        return templates[cli_name].rstrip() + "\n"

    def _comment_block(title: str, content: str) -> str:
        commented = "\n".join(f"# {line}" if line else "#" for line in content.strip().splitlines())
        return f"# --- {title} ---\n{commented}"

    sections = [
        templates["shell"].rstrip(),
        f'# --- Zero-Config Any-Provider URL Prefix ---\n'
        f'# Route ANY provider without editing pacer.config.json:\n'
        f'#   {base}/https://api.mistral.ai/v1\n'
        f'#   {base}/https://api.together.xyz/v1\n'
        f'# Optional CONNECT tunnel fallback for hardcoded-endpoint CLIs:\n'
        f'#   export HTTPS_PROXY="{base}"',
        _comment_block("opencode (opencode.json) — raw: `llm-pacer env --cli opencode`", templates["opencode"]),
        _comment_block("OpenAI Codex v0.119+ (~/.codex/config.toml) — raw: `llm-pacer env --cli codex`", templates["codex"]),
        _comment_block("Goose (~/.config/goose/config.yaml) — raw: `llm-pacer env --cli goose`", templates["goose"]),
        _comment_block("AIChat (~/.config/aichat/config.yaml) — raw: `llm-pacer env --cli aichat`", templates["aichat"]),
        _comment_block("Mods (~/.config/mods/mods.yml) — raw: `llm-pacer env --cli mods`", templates["mods"]),
    ]
    return "\n\n".join(sections) + "\n"


def _apply_kv_overrides(cfg: PacerConfig, args: argparse.Namespace) -> None:
    def _ensure_lane(lane: str, upstream_url: str | None = None) -> ProviderLimits:
        key = lane.strip().strip("/").lower()
        if key in cfg.providers:
            if upstream_url:
                cfg.providers[key].upstream_base_url = upstream_url
            return cfg.providers[key]
        preset = cfg.resolve_preset_limits(key)
        if preset is not None:
            if upstream_url:
                preset.upstream_base_url = upstream_url
            cfg.providers[key] = preset
            return preset
        if not upstream_url:
            raise ValueError(
                f"Unknown provider lane '{key}'. Pass --upstream {key}=https://... or add it to config."
            )
        lim = cfg.build_dynamic_limits(upstream_url)
        cfg.providers[key] = lim
        return lim

    for item in args.upstream:
        if "=" not in item:
            raise ValueError(f"Invalid --upstream '{item}', expected LANE=URL")
        lane, url = item.split("=", 1)
        _ensure_lane(lane, url.strip())

    for item in args.set_rpm:
        if "=" not in item:
            raise ValueError(f"Invalid --set-rpm '{item}', expected LANE=RPM")
        lane, val = item.split("=", 1)
        _ensure_lane(lane).rpm = int(val)

    for item in args.set_tpm:
        if "=" not in item:
            raise ValueError(f"Invalid --set-tpm '{item}', expected LANE=TPM")
        lane, val = item.split("=", 1)
        _ensure_lane(lane).tpm = int(val)


async def _run_server(cfg: PacerConfig) -> None:
    server = PacerProxyServer(cfg)
    await server.start()

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    lanes_str = ", ".join(sorted(cfg.providers.keys()))
    print(
        f"llm-pacer v{__version__} running at http://{cfg.host}:{server.bound_port}\n"
        f"  Active lanes : {lanes_str} (+ lazy presets & dynamic /https://... routing)\n"
        f"  Key lanes    : {'one per API key' if cfg.lane_by_key else 'shared per provider'}\n"
        f"  Live metrics : http://{cfg.host}:{server.bound_port}/_pacer/status\n"
        f"  CLI configs  : llm-pacer env --port {server.bound_port}",
        flush=True,
    )
    await stop_event.wait()
    print("\nShutting down llm-pacer...", flush=True)
    await server.close()


def main(argv: list[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    if not args_list or args_list[0].startswith("-"):
        if "--version" not in args_list and "-h" not in args_list and "--help" not in args_list:
            args_list = ["serve"] + args_list

    parser = build_parser()
    args = parser.parse_args(args_list)

    if args.command == "env":
        sys.stdout.write(render_cli_snippet(args.cli, args.port))
        return 0

    if args.command == "demo":
        from .demo import run_demo

        try:
            return asyncio.run(run_demo(args.requests))
        except KeyboardInterrupt:
            return 130

    if args.command == "status":
        try:
            with urllib.request.urlopen(args.url, timeout=5.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            print(json.dumps(data, indent=2))
            return 0
        except Exception as exc:
            print(f"Could not reach llm-pacer at {args.url}: {exc}", file=sys.stderr)
            return 1

    # serve
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )
    cfg = PacerConfig.from_file(args.config) if args.config else PacerConfig.default()
    if args.host:
        cfg.host = args.host
    if args.port:
        cfg.port = args.port
    if args.lane_by_key is not None:
        cfg.lane_by_key = args.lane_by_key
    if args.gemini_rpm:
        cfg.providers["gemini"].rpm = args.gemini_rpm
    if args.gemini_tpm:
        cfg.providers["gemini"].tpm = args.gemini_tpm
    if args.anthropic_rpm:
        cfg.providers["anthropic"].rpm = args.anthropic_rpm
    if args.openai_rpm:
        cfg.providers["openai"].rpm = args.openai_rpm

    try:
        _apply_kv_overrides(cfg, args)
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    try:
        asyncio.run(_run_server(cfg))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Zero-polling CLI entrypoint around local Claude Code CLI (`claude -p`).

Implementation modules live under `scripts/claude_pair/`:
- `common.py`: constants, atomic I/O, CLI discovery, image encoding, recursion guard
- `config.py`: settings parsing, OS sandbox policy builder, HTTPS network preflight
- `receipts.py`: Draft-07 JSON Schema validation and review grounding pre-checks
- `git_ops.py`: wrapper-managed Git worktrees, automatic diff summaries, worktree audit
- `events.py`: stream-json event extraction, terminal formatting, zero-token `watch`
- `print_backend.py`: command builder and single-turn `print` backend
- `stream_backend.py`: persistent bidirectional `stream-json` backend and control channel
- `runner.py`: top-level `start` / `resume` / `fork` orchestration
- `ops.py`: `status` / `steer` / `interrupt` / `runs` / `worktrees` / `prune`
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from claude_pair.common import (  # noqa: E402
    CANDIDATE_CLAUDE_BINS,
    DEFAULT_BACKEND,
    DEFAULT_IDLE_TIMEOUT_SECONDS,
    DEFAULT_MAX_IMAGE_BYTES,
    DEFAULT_MAX_INLINE_BYTES,
    DEFAULT_MODE,
    DEFAULT_RUNS_ROOT,
    DEFAULT_TIMEOUT_SECONDS,
    DEFAULT_WORKTREES_ROOT,
    PROVIDER,
    RECEIPT_PRESETS,
    SCHEMAS_DIR,
    SKILL_ROOT,
    _read_json_safe,
    build_child_env,
    build_user_message_payload,
    check_recursion_guard,
    encode_image_to_content_block,
    find_claude_bin,
    find_latest_run_dir,
    load_prompt,
    resolve_images,
    truncate_utf8_bytes,
)
from claude_pair.config import (  # noqa: E402
    HEADLESS_BLOCKED_TOOLS,
    READ_ONLY_ALLOWED_TOOLS,
    READ_ONLY_DISALLOWED_TOOLS,
    build_effective_settings,
    load_claude_settings,
    preflight_network_check,
    resolve_preflight_targets,
)
from claude_pair.events import (  # noqa: E402
    extract_init_metadata,
    extract_last_message_from_events,
    extract_result_payload,
    extract_session_id,
    format_event_line,
    normalize_usage_totals,
    run_watch,
)
from claude_pair.git_ops import (  # noqa: E402
    collect_git_diff_summary,
    create_managed_worktree,
    inspect_tracked_worktrees,
    remove_managed_worktree,
)
from claude_pair.ops import (  # noqa: E402
    collect_run_summary,
    run_interrupt,
    run_prune,
    run_runs,
    run_status,
    run_steer,
    run_worktrees,
)
from claude_pair.print_backend import (  # noqa: E402
    build_command,
    run_print_backend,
)
from claude_pair.receipts import (  # noqa: E402
    extract_receipt_json,
    ground_review_receipt,
    resolve_output_schema,
    validate_json_schema,
)
from claude_pair.runner import run_claude  # noqa: E402
from claude_pair.stream_backend import (  # noqa: E402
    run_stream_backend,
    send_control_command,
)

__all__ = [
    "CANDIDATE_CLAUDE_BINS",
    "DEFAULT_BACKEND",
    "DEFAULT_IDLE_TIMEOUT_SECONDS",
    "DEFAULT_MAX_IMAGE_BYTES",
    "DEFAULT_MAX_INLINE_BYTES",
    "DEFAULT_MODE",
    "DEFAULT_RUNS_ROOT",
    "DEFAULT_TIMEOUT_SECONDS",
    "DEFAULT_WORKTREES_ROOT",
    "HEADLESS_BLOCKED_TOOLS",
    "PROVIDER",
    "READ_ONLY_ALLOWED_TOOLS",
    "READ_ONLY_DISALLOWED_TOOLS",
    "RECEIPT_PRESETS",
    "SCHEMAS_DIR",
    "SKILL_ROOT",
    "_read_json_safe",
    "build_child_env",
    "build_command",
    "build_effective_settings",
    "build_user_message_payload",
    "check_recursion_guard",
    "collect_git_diff_summary",
    "collect_run_summary",
    "create_managed_worktree",
    "encode_image_to_content_block",
    "extract_init_metadata",
    "extract_last_message_from_events",
    "extract_receipt_json",
    "extract_result_payload",
    "extract_session_id",
    "find_claude_bin",
    "find_latest_run_dir",
    "format_event_line",
    "ground_review_receipt",
    "inspect_tracked_worktrees",
    "load_claude_settings",
    "load_prompt",
    "main",
    "normalize_usage_totals",
    "parse_args",
    "preflight_network_check",
    "remove_managed_worktree",
    "resolve_images",
    "resolve_output_schema",
    "resolve_preflight_targets",
    "run_claude",
    "run_interrupt",
    "run_print_backend",
    "run_prune",
    "run_runs",
    "run_status",
    "run_steer",
    "run_stream_backend",
    "run_watch",
    "run_worktrees",
    "send_control_command",
    "truncate_utf8_bytes",
    "validate_json_schema",
]


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run local Claude Code CLI non-interactively with zero polling.")
    subparsers = parser.add_subparsers(dest="action", required=True)

    def add_common(sub: argparse.ArgumentParser, *, allow_worktree: bool) -> None:
        sub.add_argument("--cwd", default=os.getcwd(), help="Project root working directory for Claude.")
        sub.add_argument("--prompt", default=None, help="Prompt string (or '-' for stdin).")
        sub.add_argument("--prompt-file", default=None, help="Path to UTF-8 markdown/text file containing prompt.")
        sub.add_argument(
            "--backend",
            choices=("print", "stream"),
            default=DEFAULT_BACKEND,
            help=(
                "'print' (default) uses single-turn `claude -p --output-format stream-json`; "
                "'stream' uses persistent bidirectional `stream-json` for live mid-turn status/steer/interrupt."
            ),
        )
        sub.add_argument(
            "--mode",
            choices=("workspace-write", "read-only", "full-access"),
            default=DEFAULT_MODE,
            help=(
                "'workspace-write' (default) restricts writes to workspace via acceptEdits + OS sandbox; "
                "'read-only' enforces read-only tools + dontAsk + OS sandbox; "
                "'full-access' bypasses approvals and sandbox (use only when explicitly needed)."
            ),
        )
        sub.add_argument(
            "--model",
            default=None,
            help="Claude model alias or ID (defaults to ~/.claude/settings.json).",
        )
        sub.add_argument(
            "--effort",
            default=None,
            help="Reasoning effort level (low, medium, high, xhigh, max).",
        )
        sub.add_argument(
            "--fallback-model",
            default=None,
            help="Fallback Claude model if primary model is overloaded.",
        )
        sub.add_argument(
            "--max-budget-usd",
            type=float,
            default=None,
            help="Maximum API spend in USD (> 0) passed as --max-budget-usd.",
        )
        sub.add_argument(
            "--settings",
            default=None,
            help="Path to a Claude settings JSON file or inline JSON object string.",
        )
        sub.add_argument(
            "--mcp-config",
            action="append",
            default=[],
            help="Explicit MCP config file path or JSON string (repeatable).",
        )
        sub.add_argument(
            "--allowed-tools",
            action="append",
            default=[],
            help="Additional allowed tool rule(s) merged into --allowedTools (repeatable).",
        )
        sub.add_argument(
            "--disallowed-tools",
            action="append",
            default=[],
            help="Additional disallowed tool rule(s) merged into --disallowedTools (repeatable).",
        )
        sub.add_argument(
            "--append-system-prompt",
            default=None,
            help="Additional system prompt text appended via --append-system-prompt.",
        )
        sub.add_argument(
            "-i",
            "--image",
            action="append",
            default=[],
            help="Attach local image file(s) to the prompt (repeatable; max 20 MB each).",
        )
        sub.add_argument(
            "--claude-bin",
            default=None,
            help="Explicit path to claude CLI binary (defaults to CLAUDE_BIN / PATH / standard locations).",
        )
        if allow_worktree:
            sub.add_argument(
                "--worktree",
                action="store_true",
                help="Run Claude in a new wrapper-managed detached Git worktree (supported by print & stream).",
            )
            sub.add_argument(
                "--worktrees-root",
                default=str(DEFAULT_WORKTREES_ROOT),
                help=f"Root directory for wrapper-managed worktrees (default: {DEFAULT_WORKTREES_ROOT}).",
            )
        else:
            sub.add_argument(
                "--worktree",
                action="store_true",
                help=argparse.SUPPRESS,
            )
            sub.add_argument(
                "--worktrees-root",
                default=str(DEFAULT_WORKTREES_ROOT),
                help=argparse.SUPPRESS,
            )
        sub.add_argument(
            "--trust",
            action="store_true",
            help="Opt-in: load user,project,local setting sources (default isolates to `--setting-sources user`).",
        )
        sub.add_argument(
            "--allow-desktop",
            action="store_true",
            help=(
                "Opt-in: omit --no-chrome and default --strict-mcp-config so Claude can access "
                "desktop/Chrome integrations and user MCP servers."
            ),
        )
        sub.add_argument(
            "--no-sandbox",
            action="store_true",
            help="Opt-in: disable wrapper-injected OS sandbox settings in workspace-write / read-only modes.",
        )
        sub.add_argument(
            "--allow-nested",
            action="store_true",
            help="Opt-in: bypass PAIR_CALL_STACK recursion depth guard.",
        )
        sub.add_argument(
            "--ephemeral",
            action="store_true",
            help="Run without persisting Claude session files (--no-session-persistence).",
        )
        sub.add_argument(
            "--receipt",
            choices=tuple(sorted(RECEIPT_PRESETS.keys())),
            default=None,
            help="Use a bundled structured JSON receipt schema ('review' or 'task') and save validated receipt.json.",
        )
        sub.add_argument(
            "--output-schema",
            default=None,
            help="Path to a custom JSON Schema file for structured final output (validated and saved as receipt.json).",
        )
        sub.add_argument(
            "--no-native-json-schema",
            action="store_true",
            help=(
                "Opt-in: do not pass --json-schema to Claude CLI; instead validate JSON extracted "
                "from the final report text."
            ),
        )
        sub.add_argument(
            "--dry-run",
            action="store_true",
            help="Print resolved binary and command without executing or creating run directories/worktrees.",
        )
        sub.add_argument(
            "--no-preflight",
            action="store_true",
            help="Skip preflight HTTPS network check before launching claude.",
        )
        sub.add_argument(
            "--watch-terminal",
            action="store_true",
            help="Auto-open macOS Terminal to watch live progress (disabled by default).",
        )
        sub.add_argument(
            "--timeout",
            type=int,
            default=DEFAULT_TIMEOUT_SECONDS,
            help=f"Wall-clock timeout in seconds (0 = unlimited; default: {DEFAULT_TIMEOUT_SECONDS}).",
        )
        sub.add_argument(
            "--idle-timeout",
            type=float,
            default=DEFAULT_IDLE_TIMEOUT_SECONDS,
            help="Abort if no events or stderr output arrive for N seconds (0 = disabled; default: 0).",
        )
        sub.add_argument("--run-dir", default=None, help="Directory to store run logs and report.")
        sub.add_argument(
            "--max-inline-bytes",
            type=int,
            default=DEFAULT_MAX_INLINE_BYTES,
            help=f"Safety cap for stdout report bytes (0 = no cap; default: {DEFAULT_MAX_INLINE_BYTES}).",
        )

    p_start = subparsers.add_parser("start", help="Start a new Claude session.")
    add_common(p_start, allow_worktree=True)
    p_start.add_argument(
        "--add-dir",
        action="append",
        default=[],
        help="Additional writable directory alongside primary workspace (repeatable; start only).",
    )

    p_resume = subparsers.add_parser("resume", help="Resume an existing Claude session by session_id.")
    add_common(p_resume, allow_worktree=False)
    p_resume.add_argument(
        "--session-id",
        "--thread-id",
        dest="session_id",
        required=True,
        help="Claude session UUID to resume (also accepts --thread-id alias).",
    )

    p_fork = subparsers.add_parser("fork", help="Fork an existing Claude session into a new session.")
    add_common(p_fork, allow_worktree=True)
    p_fork.add_argument(
        "--session-id",
        "--thread-id",
        dest="session_id",
        required=True,
        help="Source Claude session UUID to fork from (also accepts --thread-id alias).",
    )

    p_watch = subparsers.add_parser("watch", help="Watch real-time Claude run progress in terminal (0 token cost).")
    p_watch.add_argument(
        "--run-dir",
        default=None,
        help="Specific run directory to watch (defaults to latest under --runs-root).",
    )
    p_watch.add_argument(
        "--runs-root",
        default=str(DEFAULT_RUNS_ROOT),
        help=f"Root directory of claude-pair runs (default: {DEFAULT_RUNS_ROOT}).",
    )
    p_watch.add_argument(
        "--no-follow",
        action="store_true",
        help="Replay existing events and exit immediately without tailing.",
    )
    p_watch.add_argument(
        "--heartbeat",
        type=int,
        default=15,
        help="Seconds between idle heartbeat lines while running (0 disables; default: 15).",
    )

    p_status = subparsers.add_parser("status", help="Inspect compact status of a running or completed run.")
    p_status.add_argument("--run-dir", default=None, help="Specific run directory (defaults to latest).")
    p_status.add_argument(
        "--runs-root",
        default=str(DEFAULT_RUNS_ROOT),
        help=f"Root directory of claude-pair runs (default: {DEFAULT_RUNS_ROOT}).",
    )
    p_status.add_argument("--json", action="store_true", help="Output status as JSON.")

    p_steer = subparsers.add_parser(
        "steer",
        help="Inject mid-turn steering instructions into a running --backend stream session.",
    )
    p_steer.add_argument("--run-dir", default=None, help="Target run directory (defaults to latest steerable run).")
    p_steer.add_argument(
        "--runs-root",
        default=str(DEFAULT_RUNS_ROOT),
        help=f"Root directory of claude-pair runs (default: {DEFAULT_RUNS_ROOT}).",
    )
    p_steer.add_argument("--message", default=None, help="Steering instruction text (or '-' for stdin).")
    p_steer.add_argument("--message-file", default=None, help="Path to UTF-8 file containing steering instruction.")
    p_steer.add_argument(
        "-i",
        "--image",
        action="append",
        default=[],
        help="Attach local image file(s) to the steering message (repeatable).",
    )

    p_interrupt = subparsers.add_parser(
        "interrupt",
        help="Gracefully interrupt a running --backend stream turn while preserving session and logs.",
    )
    p_interrupt.add_argument(
        "--run-dir",
        default=None,
        help="Target run directory (defaults to latest steerable run).",
    )
    p_interrupt.add_argument(
        "--runs-root",
        default=str(DEFAULT_RUNS_ROOT),
        help=f"Root directory of claude-pair runs (default: {DEFAULT_RUNS_ROOT}).",
    )

    p_runs = subparsers.add_parser("runs", help="List active and recent claude-pair runs.")
    p_runs.add_argument(
        "--runs-root",
        default=str(DEFAULT_RUNS_ROOT),
        help=f"Root directory of claude-pair runs (default: {DEFAULT_RUNS_ROOT}).",
    )
    p_runs.add_argument("--limit", type=int, default=20, help="Maximum runs to display (0 = all; default: 20).")
    p_runs.add_argument("--active", action="store_true", help="Show only currently running sessions.")
    p_runs.add_argument("--json", action="store_true", help="Output run list as JSON.")

    p_worktrees = subparsers.add_parser("worktrees", help="Audit tracked Git worktrees across runs.")
    p_worktrees.add_argument(
        "--runs-root",
        default=str(DEFAULT_RUNS_ROOT),
        help=f"Root directory of claude-pair runs (default: {DEFAULT_RUNS_ROOT}).",
    )
    p_worktrees.add_argument(
        "--existing-only",
        action="store_true",
        help="Show only worktrees that still exist on disk or remain registered in Git.",
    )
    p_worktrees.add_argument(
        "--dirty-only",
        action="store_true",
        help="Show only worktrees with uncommitted changes or HEAD movement.",
    )
    p_worktrees.add_argument("--json", action="store_true", help="Output worktree audit as JSON.")

    p_prune = subparsers.add_parser("prune", help="Delete old finished/orphaned run archive directories.")
    p_prune.add_argument(
        "--runs-root",
        default=str(DEFAULT_RUNS_ROOT),
        help=f"Root directory of claude-pair runs (default: {DEFAULT_RUNS_ROOT}).",
    )
    p_prune.add_argument("--days", type=float, default=14.0, help="Remove finished runs older than N days (default: 14).")
    p_prune.add_argument("--keep", type=int, default=20, help="Always keep at least the N newest runs (default: 20).")
    p_prune.add_argument("--dry-run", action="store_true", help="Preview runs to prune without deleting.")

    return parser.parse_args(argv)


def _configure_stdio_utf8() -> None:
    """Prevent UnicodeEncodeError/UnicodeDecodeError on legacy Windows pipe codepages (e.g. cp936/cp1252)."""
    if sys.platform != "win32":
        return
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def main(argv: list[str]) -> int:
    _configure_stdio_utf8()
    try:
        args = parse_args(argv)
        if args.action == "watch":
            return run_watch(args)
        if args.action == "status":
            return run_status(args)
        if args.action == "steer":
            return run_steer(args)
        if args.action == "interrupt":
            return run_interrupt(args)
        if args.action == "runs":
            return run_runs(args)
        if args.action == "worktrees":
            return run_worktrees(args)
        if args.action == "prune":
            return run_prune(args)
        return run_claude(args)
    except Exception as exc:
        print(f"claude_run.py error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

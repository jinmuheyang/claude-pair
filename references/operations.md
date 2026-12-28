# Live Control, Maintenance & Recovery

On-demand reference for mid-turn `--backend stream` control, run/worktree maintenance, and gateway/sandbox/recursion recovery. Run `claude_run.py <subcommand> --help` for exact flags.

## Mid-Turn Control (`--backend stream`)

Use only when the user asks to check progress, redirect an active turn, or stop early (requires launching the run with `--backend stream`):

- **Inspect progress**: `claude_run.py status` (`--run-dir`, `--json`)
- **Redirect mid-turn**: `claude_run.py steer --message "..."` (supports `--message-file` and repeatable `--image`) — sends a soft interrupt followed immediately by the redirected turn inside the same live `stream-json` process.
- **Stop early**: `claude_run.py interrupt` — sends a `control_request` interrupt (the `interrupt` command itself returns `0` on success / `1` on failure; the original interrupted `start`/`resume`/`fork` process exits with code `5` while preserving `session_id` and logs for `resume`).

## Session, Worktree & Archive Maintenance

Default roots are `~/.claude-pair/runs` (`CLAUDE_PAIR_RUNS_ROOT`) and `~/.claude-pair/worktrees` (`CLAUDE_PAIR_WORKTREES_ROOT`):

- **List sessions, usage & cost**: `claude_run.py runs` (`--active`, `--limit`, `--json`)
- **Audit lingering worktrees**: `claude_run.py worktrees` (`--existing-only`, `--dirty-only`, `--json`)
- **Clean old finished archives**: `claude_run.py prune --days 14 --keep 20` (preview with `--dry-run`; active runs are untouched)
- **Live event stream viewer**: `claude_run.py watch` (`--run-dir`, `--no-follow`; zero token cost)

## Recovery

- **Custom gateway / `StructuredOutput` errors (`error_max_structured_output_retries` or schema tool rejection)**: rerun with `--no-native-json-schema` so `claude_run.py` omits Claude CLI's `--json-schema` flag and validates JSON extracted from `report.md` instead.
- **Permission denials (`permission_denials` in summary / `meta.json`)**: inspect which tool or command was denied under `read-only` or the OS sandbox. Keep minimal scope: add narrow `--allowed-tools` or `--add-dir` where appropriate, and request explicit user approval before using `--no-sandbox` or `--mode full-access`.
- **Recursion guard blocked (exit code `2`)**: `PAIR_CALL_STACK` prevents nested Claude calls (or exceeding `PAIR_MAX_DEPTH`, default `1`). Stop and get explicit user approval before passing `--allow-nested`.
- **Preflight / network failure (exit code `3`)**: `claude_run.py` reads `ANTHROPIC_BASE_URL` from env or `~/.claude/settings.json` (`env`) and auto-skips direct Anthropic preflight when `CLAUDE_CODE_USE_BEDROCK`, `CLAUDE_CODE_USE_VERTEX`, or `CLAUDE_CODE_USE_FOUNDRY` is enabled. Check connectivity/auth first; pass `--no-preflight` only for custom non-HTTPS or special gateway setups.
- **Idle hang (`--idle-timeout`, exit code `1`)**: aborts cleanly after silent seconds while preserving `session_id` and logs; inspect `stderr.log` and `events.jsonl` before deciding to `resume` or `start` fresh.

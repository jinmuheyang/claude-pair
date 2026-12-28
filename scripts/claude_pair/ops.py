"""Lifecycle & inspection commands: `status`, `steer`, `interrupt`, `runs`, `worktrees`, and `prune`."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import shutil
import sys
import time
from pathlib import Path
from typing import Any

from .common import (
    DEFAULT_BACKEND,
    PROVIDER,
    _dir_size_bytes,
    _format_bytes,
    _is_run_dir,
    _pid_alive,
    _read_json_safe,
    _run_sort_key,
    _run_started_timestamp,
    find_latest_run_dir,
    load_prompt,
    resolve_images,
)
from .events import extract_session_id, format_event_line, normalize_usage_totals
from .git_ops import git_repo_root, inspect_tracked_worktrees, list_git_worktrees
from .stream_backend import send_control_command


def _pick_session_id(*sources: dict[str, Any] | None) -> Any:
    for src in sources:
        if not isinstance(src, dict):
            continue
        sid = src.get("session_id")
        if sid:
            return sid
        tid = src.get("thread_id")
        if tid:
            return tid
    return None


def _pick_source_session_id(*sources: dict[str, Any] | None) -> Any:
    for src in sources:
        if not isinstance(src, dict):
            continue
        sid = src.get("source_session_id")
        if sid:
            return sid
        tid = src.get("source_thread_id")
        if tid:
            return tid
    return None


def _pick_cost_usd(*sources: dict[str, Any] | None) -> float | None:
    for src in sources:
        if not isinstance(src, dict):
            continue
        for key in ("total_cost_usd", "cost_usd"):
            val = src.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                return float(val)
    return None


def _format_cost_usd(cost: Any) -> str | None:
    if not isinstance(cost, (int, float)) or isinstance(cost, bool):
        return None
    val = float(cost)
    if val < 0:
        return None
    return f"${val:.4f}"


def _resolve_control_dir(run_dir: Path) -> Path:
    meta = _read_json_safe(run_dir / "meta.json")
    if meta is not None:
        raise RuntimeError(
            f"Run already finished (status={meta.get('status')}, run_dir={run_dir}). "
            "Use `resume` for follow-up turns."
        )
    live = _read_json_safe(run_dir / "live.json")
    if not live:
        raise RuntimeError(f"No live.json found in {run_dir}.")
    if not live.get("steerable") or not live.get("control_dir"):
        raise RuntimeError(
            f"Run {run_dir} is not steerable (backend={live.get('backend', DEFAULT_BACKEND)}). "
            "Launch with `--backend stream` to enable mid-turn steer/interrupt."
        )
    if not _pid_alive(live.get("wrapper_pid")):
        raise RuntimeError(f"Wrapper process is no longer alive for {run_dir}.")
    control_dir = Path(str(live["control_dir"]))
    if not control_dir.is_dir():
        raise RuntimeError(f"Control directory does not exist: {control_dir}")
    return control_dir


def run_status(args: argparse.Namespace) -> int:
    runs_root = Path(args.runs_root).expanduser().resolve()
    run_dir = (
        Path(args.run_dir).expanduser().resolve()
        if args.run_dir
        else find_latest_run_dir(runs_root, active_steerable_only=False)
    )
    if not run_dir.is_dir():
        raise FileNotFoundError(f"Run directory does not exist: {run_dir}")

    meta = _read_json_safe(run_dir / "meta.json")
    if meta is not None:
        raw_cost = _pick_cost_usd(meta)
        usage_totals = normalize_usage_totals(meta.get("usage"), raw_cost)
        if raw_cost is None:
            raw_cost = _pick_cost_usd(usage_totals)
        sid = _pick_session_id(meta)
        src_sid = _pick_source_session_id(meta)
        summary = {
            "provider": meta.get("provider") or PROVIDER,
            "running": False,
            "run_dir": str(run_dir),
            "backend": meta.get("backend", DEFAULT_BACKEND),
            "steerable": False,
            "status": meta.get("status"),
            "exit_code": meta.get("exit_code"),
            "cwd": meta.get("cwd"),
            "worktree_path": meta.get("worktree_path"),
            "mode": meta.get("mode"),
            "effective_model": meta.get("effective_model") or meta.get("model"),
            "source_session_id": src_sid,
            "session_id": sid,
            "num_turns": meta.get("num_turns"),
            "steers_sent": meta.get("steers_sent", 0),
            "elapsed_seconds": meta.get("elapsed_seconds"),
            "events_count": meta.get("events_count"),
            "total_cost_usd": raw_cost,
            "cost_usd": raw_cost,
            "usage_totals": usage_totals,
            "receipt_valid": meta.get("receipt_valid"),
            "receipt_path": meta.get("receipt_path"),
            "report_path": meta.get("report_path"),
        }
        if args.json:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        else:
            print("=== CLAUDE STATUS (DONE) ===")
            for k in (
                "provider",
                "run_dir",
                "backend",
                "status",
                "exit_code",
                "worktree_path",
                "effective_model",
                "source_session_id",
                "session_id",
                "num_turns",
                "steers_sent",
                "elapsed_seconds",
                "events_count",
                "total_cost_usd",
                "receipt_valid",
                "receipt_path",
                "report_path",
            ):
                val = summary.get(k)
                if val is not None:
                    if k == "total_cost_usd":
                        cost_fmt = _format_cost_usd(val)
                        print(f"{k}: {cost_fmt if cost_fmt is not None else val}")
                    else:
                        print(f"{k}: {val}")
        return 0

    live = _read_json_safe(run_dir / "live.json") or {}
    if live.get("steerable") and live.get("control_dir") and _pid_alive(live.get("wrapper_pid")):
        control_dir = Path(str(live["control_dir"]))
        if control_dir.is_dir():
            resp = send_control_command(control_dir, {"cmd": "status"})
            if isinstance(resp, dict):
                resp = dict(resp)
                resp.setdefault("provider", live.get("provider") or PROVIDER)
                sid = _pick_session_id(resp, live)
                if sid and not resp.get("session_id"):
                    resp["session_id"] = sid
                cost = _pick_cost_usd(resp, live)
                if cost is not None:
                    resp.setdefault("total_cost_usd", cost)
                    resp.setdefault("cost_usd", cost)
            if args.json:
                print(json.dumps(resp, ensure_ascii=False, indent=2))
            else:
                print("=== CLAUDE STATUS (RUNNING · STEERABLE) ===")
                for k in (
                    "provider",
                    "run_dir",
                    "backend",
                    "mode",
                    "cwd",
                    "worktree_path",
                    "effective_model",
                    "session_id",
                    "current_step",
                    "elapsed_seconds",
                    "events_count",
                    "steers_sent",
                    "total_cost_usd",
                ):
                    val = resp.get(k)
                    if val is not None:
                        if k == "total_cost_usd":
                            cost_fmt = _format_cost_usd(val)
                            print(f"{k}: {cost_fmt if cost_fmt is not None else val}")
                        else:
                            print(f"{k}: {val}")
                if resp.get("changed_files"):
                    print(f"changed_files: {', '.join(resp['changed_files'])}")
                if resp.get("recent_items"):
                    print("recent_items:")
                    for item in resp["recent_items"]:
                        print(f"  - {item}")
            return 0 if resp.get("ok") else 1

    # Fallback read-only status for non-steerable print runs
    events_path = run_dir / "events.jsonl"
    events_count = 0
    current_step = "等待响应"
    sid = _pick_session_id(live)
    seen_cost = _pick_cost_usd(live)
    if events_path.exists():
        with events_path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                events_count += 1
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    if not sid:
                        sid = extract_session_id(obj)
                    ev_cost = _pick_cost_usd(obj)
                    if ev_cost is not None:
                        seen_cost = ev_cost
                    _, hint = format_event_line(obj, "--:--:--")
                    if hint:
                        current_step = hint

    alive = _pid_alive(live.get("wrapper_pid"))
    elapsed = round(max(0.0, time.time() - float(live.get("started_at") or time.time())), 2)
    summary = {
        "provider": live.get("provider") or PROVIDER,
        "running": alive,
        "run_dir": str(run_dir),
        "backend": live.get("backend", DEFAULT_BACKEND),
        "steerable": False,
        "mode": live.get("mode"),
        "cwd": live.get("cwd"),
        "worktree_path": live.get("worktree_path"),
        "session_id": sid,
        "current_step": current_step,
        "elapsed_seconds": elapsed,
        "events_count": events_count,
        "total_cost_usd": seen_cost,
        "cost_usd": seen_cost,
    }
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        label = "RUNNING" if alive else "EXITED (no meta.json)"
        print(f"=== CLAUDE STATUS ({label}) ===")
        for k, v in summary.items():
            if v is None or k == "cost_usd":
                continue
            if k == "total_cost_usd":
                cost_fmt = _format_cost_usd(v)
                print(f"{k}: {cost_fmt if cost_fmt is not None else v}")
            else:
                print(f"{k}: {v}")
    return 0


def run_steer(args: argparse.Namespace) -> int:
    runs_root = Path(args.runs_root).expanduser().resolve()
    run_dir = (
        Path(args.run_dir).expanduser().resolve()
        if args.run_dir
        else find_latest_run_dir(runs_root, active_steerable_only=True)
    )
    msg = load_prompt(args.message, args.message_file).strip()
    if not msg:
        raise ValueError("Steer message is empty.")
    steer_images = resolve_images(getattr(args, "image", None))
    control_dir = _resolve_control_dir(run_dir)
    payload: dict[str, Any] = {"cmd": "steer", "message": msg}
    if steer_images:
        payload["images"] = [str(p) for p in steer_images]
    resp = send_control_command(control_dir, payload)
    if not resp.get("ok"):
        print(f"claude_run.py steer failed: {resp.get('error')}", file=sys.stderr)
        return 1
    sid = _pick_session_id(resp)
    print("=== CLAUDE STEERED ===")
    print(f"run_dir: {run_dir}")
    print(f"session_id: {sid}")
    print(f"steers_sent: {resp.get('steers_sent')}")
    if resp.get("num_turns") is not None:
        print(f"num_turns: {resp.get('num_turns')}")
    return 0


def run_interrupt(args: argparse.Namespace) -> int:
    runs_root = Path(args.runs_root).expanduser().resolve()
    run_dir = (
        Path(args.run_dir).expanduser().resolve()
        if args.run_dir
        else find_latest_run_dir(runs_root, active_steerable_only=True)
    )
    control_dir = _resolve_control_dir(run_dir)
    resp = send_control_command(control_dir, {"cmd": "interrupt"})
    if not resp.get("ok"):
        print(f"claude_run.py interrupt failed: {resp.get('error')}", file=sys.stderr)
        return 1
    sid = _pick_session_id(resp)
    print("=== CLAUDE INTERRUPT REQUESTED ===")
    print(f"run_dir: {run_dir}")
    print(f"session_id: {sid}")
    return 0


def collect_run_summary(run_dir: Path) -> dict[str, Any]:
    meta = _read_json_safe(run_dir / "meta.json")
    live = _read_json_safe(run_dir / "live.json") or {}
    started_ts = _run_started_timestamp(run_dir)
    started_iso = live.get("started_at_iso") or (
        dt.datetime.fromtimestamp(started_ts).isoformat(timespec="seconds") if started_ts > 0 else None
    )

    if meta is not None:
        raw_cost = _pick_cost_usd(meta, live)
        usage_totals = normalize_usage_totals(meta.get("usage"), raw_cost)
        if raw_cost is None:
            raw_cost = _pick_cost_usd(usage_totals)
        return {
            "provider": meta.get("provider") or live.get("provider") or PROVIDER,
            "name": run_dir.name,
            "run_dir": str(run_dir),
            "running": False,
            "status": meta.get("status") or "unknown",
            "exit_code": meta.get("exit_code"),
            "action": meta.get("action") or live.get("action") or "unknown",
            "backend": meta.get("backend") or live.get("backend") or DEFAULT_BACKEND,
            "steerable": False,
            "mode": meta.get("mode") or live.get("mode"),
            "cwd": meta.get("cwd") or live.get("cwd"),
            "worktree_path": meta.get("worktree_path"),
            "session_id": _pick_session_id(meta, live),
            "effective_model": meta.get("effective_model") or meta.get("model") or live.get("model"),
            "elapsed_seconds": meta.get("elapsed_seconds"),
            "total_cost_usd": raw_cost,
            "cost_usd": raw_cost,
            "usage_totals": usage_totals,
            "started_at": started_ts,
            "started_at_iso": started_iso,
        }

    alive = _pid_alive(live.get("wrapper_pid"))
    elapsed = round(max(0.0, time.time() - started_ts), 2) if started_ts > 0 else None
    raw_cost = _pick_cost_usd(live)
    return {
        "provider": live.get("provider") or PROVIDER,
        "name": run_dir.name,
        "run_dir": str(run_dir),
        "running": alive,
        "status": "running" if alive else "orphaned",
        "exit_code": None,
        "action": live.get("action") or "unknown",
        "backend": live.get("backend") or DEFAULT_BACKEND,
        "steerable": bool(alive and live.get("steerable") and live.get("control_dir")),
        "mode": live.get("mode"),
        "cwd": live.get("cwd"),
        "worktree_path": live.get("worktree_path"),
        "session_id": _pick_session_id(live),
        "effective_model": live.get("effective_model") or live.get("model"),
        "elapsed_seconds": elapsed,
        "total_cost_usd": raw_cost,
        "cost_usd": raw_cost,
        "usage_totals": None,
        "started_at": started_ts,
        "started_at_iso": started_iso,
    }


def run_runs(args: argparse.Namespace) -> int:
    runs_root = Path(args.runs_root).expanduser().resolve()
    if not runs_root.is_dir():
        if args.json:
            print("[]")
        else:
            print(f"No runs directory found at {runs_root}.")
        return 0

    dirs = [p for p in runs_root.iterdir() if _is_run_dir(p)]
    dirs.sort(key=_run_sort_key, reverse=True)
    summaries = [collect_run_summary(d) for d in dirs]
    if args.active:
        summaries = [s for s in summaries if s["running"]]
    if args.limit and args.limit > 0:
        summaries = summaries[: args.limit]

    if args.json:
        print(json.dumps(summaries, ensure_ascii=False, indent=2))
        return 0

    if not summaries:
        label = "active " if args.active else ""
        print(f"No {label}runs found under {runs_root}.")
        return 0

    print(f"=== CLAUDE RUNS ({len(summaries)} shown) ===")
    for s in summaries:
        flags = []
        if s["steerable"]:
            flags.append("steerable")
        if s.get("worktree_path"):
            flags.append("worktree")
        flag_str = f" [{', '.join(flags)}]" if flags else ""
        elapsed_str = f"{s['elapsed_seconds']}s" if s.get("elapsed_seconds") is not None else "-"
        sid_short = (s.get("session_id") or "-")[:12]
        cwd_label = Path(s["cwd"]).name if s.get("cwd") else "-"
        usage_str = ""
        ut = s.get("usage_totals")
        parts: list[str] = []
        if isinstance(ut, dict) and ut:
            if "input" in ut:
                parts.append(f"in={ut['input']}")
            if "cached" in ut:
                parts.append(f"cached={ut['cached']}")
            if "cache_write" in ut:
                parts.append(f"cw={ut['cache_write']}")
            if "output" in ut:
                parts.append(f"out={ut['output']}")
        cost_val = s.get("total_cost_usd")
        if cost_val is None and isinstance(ut, dict):
            cost_val = ut.get("cost_usd")
        cost_fmt = _format_cost_usd(cost_val)
        if cost_fmt is not None:
            parts.append(f"cost={cost_fmt}")
        if parts:
            usage_str = f" | {'/'.join(parts)}"
        print(
            f"{s['name']} | {s['status']:<12} | {s['action']:<6} | {s['backend']:<6} "
            f"| {elapsed_str:<7} | sid={sid_short:<12} | {cwd_label}{usage_str}{flag_str}"
        )
        if s.get("worktree_path"):
            print(f"  ↳ worktree: {s['worktree_path']}")
    return 0


def run_worktrees(args: argparse.Namespace) -> int:
    runs_root = Path(args.runs_root).expanduser().resolve()
    entries = inspect_tracked_worktrees(runs_root)
    if args.existing_only:
        entries = [e for e in entries if e["exists"] or e["registered"]]
    if args.dirty_only:
        entries = [e for e in entries if e["dirty"] or e["head_changed"]]

    if args.json:
        print(json.dumps(entries, ensure_ascii=False, indent=2))
        return 0

    if not entries:
        print(f"No tracked worktrees found under {runs_root}.")
        return 0

    print(f"=== CLAUDE WORKTREES ({len(entries)} shown) ===")
    for e in entries:
        if e["running"]:
            state_lbl = "ACTIVE"
        elif not e["exists"]:
            state_lbl = "PRUNABLE" if e["registered"] else "REMOVED"
        elif e["dirty"] or e["head_changed"]:
            state_lbl = "DIRTY"
        else:
            state_lbl = "CLEAN"
        kind = "managed" if e["managed"] else "external"
        detail = f"tracked={e['tracked_count']}, untracked={e['untracked_count']}"
        if e["head_changed"]:
            detail += ", head_changed"
        print(f"{e['run_name']} | {state_lbl:<8} | {kind:<8} | {detail}")
        print(f"  ↳ path: {e['worktree_path']}")
        if e.get("repo_root"):
            print(f"  ↳ repo: {e['repo_root']}")
    return 0


def _has_active_managed_worktree(run_dir: Path, repo_wt_cache: dict[str, dict[str, dict[str, str]]]) -> bool:
    """Return True if a run owns a managed worktree that still exists on disk or in Git registry."""
    meta = _read_json_safe(run_dir / "meta.json")
    live = _read_json_safe(run_dir / "live.json") or {}
    managed = bool((meta or {}).get("worktree_managed", live.get("worktree_managed", False)))
    if not managed:
        return False
    wt_path_str = (meta or {}).get("worktree_path") or live.get("worktree_path")
    if not isinstance(wt_path_str, str) or not wt_path_str.strip():
        return False
    wt_path = Path(wt_path_str)
    if wt_path.is_dir():
        return True
    repo_root_str = (meta or {}).get("worktree_repo_root") or live.get("worktree_repo_root")
    if not repo_root_str:
        orig_cwd = (meta or {}).get("cwd") or live.get("cwd")
        if isinstance(orig_cwd, str) and Path(orig_cwd).is_dir():
            rr = git_repo_root(Path(orig_cwd))
            if rr is not None:
                repo_root_str = str(rr)
    if isinstance(repo_root_str, str) and Path(repo_root_str).is_dir():
        repo_key = str(Path(repo_root_str).resolve())
        if repo_key not in repo_wt_cache:
            repo_wt_cache[repo_key] = list_git_worktrees(Path(repo_root_str))
        wt_norm = str(wt_path.resolve()) if wt_path.exists() else wt_path_str
        for info in repo_wt_cache[repo_key].values():
            if info.get("path") == wt_norm or info.get("path") == wt_path_str:
                return True
    return False


def run_prune(args: argparse.Namespace) -> int:
    if args.days < 0:
        raise ValueError("--days must be >= 0.")
    if args.keep < 0:
        raise ValueError("--keep must be >= 0.")

    runs_root = Path(args.runs_root).expanduser().resolve()
    if not runs_root.is_dir():
        print(f"No runs directory found at {runs_root} (nothing to prune).")
        return 0

    dirs = [p for p in runs_root.iterdir() if _is_run_dir(p)]
    dirs.sort(key=_run_sort_key, reverse=True)

    cutoff = time.time() - (args.days * 86400.0)
    removed: list[tuple[Path, int]] = []
    skipped_active = 0
    skipped_worktree = 0
    kept_recent = 0
    repo_wt_cache: dict[str, dict[str, dict[str, str]]] = {}

    for idx, d in enumerate(dirs):
        summary = collect_run_summary(d)
        if summary["running"]:
            skipped_active += 1
            continue
        if _has_active_managed_worktree(d, repo_wt_cache):
            skipped_worktree += 1
            continue
        if idx < args.keep:
            kept_recent += 1
            continue
        if summary["started_at"] > cutoff:
            continue
        size = _dir_size_bytes(d)
        if not args.dry_run:
            shutil.rmtree(d)
        removed.append((d, size))

    total_bytes = sum(sz for _, sz in removed)
    header = "=== CLAUDE PRUNE (DRY RUN) ===" if args.dry_run else "=== CLAUDE PRUNE ==="
    print(header)
    print(f"runs_root: {runs_root}")
    print(f"policy: older than {args.days:g} day(s), keep newest {args.keep}")
    print(
        f"{'would_remove' if args.dry_run else 'removed'}: {len(removed)} run(s) ({_format_bytes(total_bytes)})"
    )
    print(
        f"kept_recent: {kept_recent} | skipped_active: {skipped_active} | skipped_worktree: {skipped_worktree}"
    )
    if skipped_worktree:
        print(
            "hint: Runs with existing/registered managed worktrees were preserved; "
            "audit with `claude_run.py worktrees --existing-only` and remove via `git worktree remove` first."
        )
    for path, size in removed:
        print(f"  - {path.name} ({_format_bytes(size)})")
    return 0

"""Shared constants, atomic I/O, process helpers, image encoding, recursion guard, and CLI discovery."""

from __future__ import annotations

import base64
import ctypes
import datetime as dt
import errno
import json
import os
import platform
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

PROVIDER = "claude"
DEFAULT_MODE = "workspace-write"
DEFAULT_BACKEND = "print"
DEFAULT_TIMEOUT_SECONDS = 21600  # 6 hours
DEFAULT_IDLE_TIMEOUT_SECONDS = 0.0  # 0 = disabled
DEFAULT_MAX_INLINE_BYTES = 45000
DEFAULT_MAX_IMAGE_BYTES = 20 * 1024 * 1024  # 20 MB


def _env_path_or_default(env_var: str, default: Path) -> Path:
    raw = os.environ.get(env_var, "").strip()
    return Path(raw).expanduser().resolve() if raw else default.expanduser().resolve()


DEFAULT_RUNS_ROOT = _env_path_or_default(
    "CLAUDE_PAIR_RUNS_ROOT",
    Path.home() / ".claude-pair" / "runs",
)
DEFAULT_WORKTREES_ROOT = _env_path_or_default(
    "CLAUDE_PAIR_WORKTREES_ROOT",
    Path.home() / ".claude-pair" / "worktrees",
)

SKILL_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPT_ENTRYPOINT = Path(__file__).resolve().parent.parent / "claude_run.py"
SCHEMAS_DIR = SKILL_ROOT / "schemas"
RECEIPT_PRESETS: dict[str, Path] = {
    "review": SCHEMAS_DIR / "review-receipt.json",
    "task": SCHEMAS_DIR / "task-receipt.json",
}

CANDIDATE_CLAUDE_BINS = (
    "~/.local/bin/claude",
    "/opt/homebrew/bin/claude",
    "/usr/local/bin/claude",
)

_IMAGE_EXT_MIME: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}

_RUN_DIR_RE = re.compile(r"^(\d{8}-\d{6})-[0-9a-f]{6,}$")
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5
_WIN_CREATE_NEW_PROCESS_GROUP = 0x00000200
_WIN_RETRY_ERRNOS = frozenset({errno.EACCES, errno.EPERM})
_WIN_RETRY_WINERRORS = frozenset({5, 32})
_CMD_META_RE = re.compile(r'([()%!^"<>&| \t])')
_CMD_UNSAFE_QUOTED_CHARS = frozenset(' \t&|<>^%!()')


def _windows_pathext() -> tuple[str, ...]:
    raw = os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD"
    exts = [ext.strip().lower() for ext in raw.split(";") if ext.strip()]
    return tuple(dict.fromkeys(exts)) if exts else (".com", ".exe", ".bat", ".cmd")


def _is_executable_file(path: str | Path) -> bool:
    p = Path(path).expanduser()
    if not p.is_file():
        return False
    if sys.platform == "win32":
        return p.suffix.lower() in _windows_pathext()
    return os.access(p, os.X_OK)


def _is_transient_replace_error(exc: OSError) -> bool:
    winerror = getattr(exc, "winerror", None)
    if winerror is not None:
        return winerror in _WIN_RETRY_WINERRORS
    return isinstance(exc, PermissionError) or exc.errno in _WIN_RETRY_ERRNOS


def _replace_with_retry(
    src: Path,
    dst: Path,
    *,
    max_attempts: int = 10,
    initial_delay: float = 0.01,
    max_delay: float = 0.1,
) -> None:
    """Atomically replace dst with src, retrying briefly on transient Windows lock errors."""
    delay = initial_delay
    for attempt in range(max_attempts):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            should_retry = sys.platform == "win32" and _is_transient_replace_error(exc)
            if not should_retry or attempt + 1 >= max_attempts:
                raise
            time.sleep(delay)
            delay = min(max_delay, delay * 1.6)


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    tmp_path = path.with_name(
        f".{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
    )
    data = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    replaced = False
    try:
        tmp_path.write_text(data, encoding="utf-8")
        _replace_with_retry(tmp_path, path)
        replaced = True
    finally:
        if not replaced:
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _one_line(text: str, limit: int = 160) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: max(0, limit - 1)] + "…"


def _pid_alive_win32(
    pid_int: int,
    *,
    kernel32: Any | None = None,
    get_last_error: Any | None = None,
) -> bool:
    if pid_int <= 0 or pid_int > 0xFFFFFFFF:
        return False
    if kernel32 is None:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        k32.GetExitCodeProcess.restype = ctypes.c_int
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.restype = ctypes.c_int
    else:
        k32 = kernel32
    last_err_fn = get_last_error if get_last_error is not None else ctypes.get_last_error

    handle = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, 0, pid_int)
    if not handle:
        return int(last_err_fn()) == _ERROR_ACCESS_DENIED
    try:
        exit_code = ctypes.c_uint32(0)
        if not k32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return int(last_err_fn()) == _ERROR_ACCESS_DENIED
        return int(exit_code.value) == _STILL_ACTIVE
    finally:
        k32.CloseHandle(handle)


def _pid_alive(pid: Any) -> bool:
    try:
        if isinstance(pid, bool):
            return False
        pid_int = int(pid)
        if pid_int <= 0:
            return False
        if sys.platform == "win32":
            return _pid_alive_win32(pid_int)
        os.kill(pid_int, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (ValueError, TypeError, OSError):
        return False


def _is_run_dir(path: Path) -> bool:
    if path.is_symlink() or not path.is_dir():
        return False
    if _RUN_DIR_RE.match(path.name):
        return True
    return any(
        (path / marker).exists()
        for marker in ("meta.json", "live.json", "events.jsonl", "prompt.md")
    )


def _run_started_timestamp(path: Path) -> float:
    live = _read_json_safe(path / "live.json")
    if live and isinstance(live.get("started_at"), (int, float)):
        return float(live["started_at"])
    m = _RUN_DIR_RE.match(path.name)
    if m:
        try:
            return dt.datetime.strptime(m.group(1), "%Y%m%d-%H%M%S").timestamp()
        except ValueError:
            pass
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _run_sort_key(path: Path) -> tuple[float, str]:
    return (_run_started_timestamp(path), path.name)


def find_latest_run_dir(runs_root: Path, *, active_steerable_only: bool = False) -> Path:
    if not runs_root.is_dir():
        raise FileNotFoundError(f"Runs directory does not exist: {runs_root}")
    dirs = [p for p in runs_root.iterdir() if _is_run_dir(p)]
    if not dirs:
        raise FileNotFoundError(f"No run directories found under: {runs_root}")
    dirs.sort(key=_run_sort_key, reverse=True)
    if active_steerable_only:
        for d in dirs:
            if (d / "meta.json").exists():
                continue
            live = _read_json_safe(d / "live.json")
            if (
                live
                and live.get("steerable")
                and live.get("control_dir")
                and _pid_alive(live.get("wrapper_pid"))
            ):
                return d
    return dirs[0]


def _windows_candidate_claude_bins() -> list[str]:
    candidates: list[str] = []
    user_profile = os.environ.get("USERPROFILE")
    local_app_data = os.environ.get("LOCALAPPDATA")
    app_data = os.environ.get("APPDATA")
    program_files = os.environ.get("ProgramFiles") or os.environ.get("PROGRAMFILES")
    scoop_root = os.environ.get("SCOOP")

    if user_profile:
        up = Path(user_profile)
        candidates.append(str(up / ".local" / "bin" / "claude.exe"))
    if local_app_data:
        lad = Path(local_app_data)
        candidates.extend(
            [
                str(lad / "Programs" / "Claude" / "claude.exe"),
                str(lad / "Programs" / "Anthropic" / "Claude" / "claude.exe"),
                str(lad / "Microsoft" / "WinGet" / "Links" / "claude.exe"),
            ]
        )
    if scoop_root:
        candidates.append(str(Path(scoop_root) / "shims" / "claude.exe"))
    if user_profile:
        candidates.append(str(Path(user_profile) / "scoop" / "shims" / "claude.exe"))
    if program_files:
        candidates.append(str(Path(program_files) / "Claude" / "claude.exe"))
    if app_data:
        npm_dir = Path(app_data) / "npm"
        candidates.extend([str(npm_dir / "claude.exe"), str(npm_dir / "claude.cmd")])
    return candidates


def _unwrap_windows_claude_exe(shim_path: Path) -> str:
    """Resolve a Windows .cmd/.bat shim to its native claude.exe when available."""
    if shim_path.suffix.lower() not in (".cmd", ".bat"):
        return str(shim_path)
    sibling_exe = shim_path.with_suffix(".exe")
    if sibling_exe.is_file():
        return str(sibling_exe)
    if shim_path.name.lower() not in ("claude.cmd", "claude.bat"):
        return str(shim_path)

    machine = platform.machine().lower()
    if machine in ("arm64", "aarch64"):
        pkg_names = ("claude-code-win32-arm64", "claude-code-win32-x64")
    else:
        pkg_names = ("claude-code-win32-x64", "claude-code-win32-arm64")

    parent = shim_path.parent
    candidates = [
        parent / "node_modules" / "@anthropic-ai" / "claude-code" / "claude.exe",
        parent / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe",
    ]
    for pkg in pkg_names:
        candidates.extend(
            [
                parent
                / "node_modules"
                / "@anthropic-ai"
                / "claude-code"
                / "node_modules"
                / "@anthropic-ai"
                / pkg
                / "claude.exe",
                parent / "node_modules" / "@anthropic-ai" / pkg / "claude.exe",
            ]
        )
    for exe in candidates:
        if exe.is_file():
            return str(exe)
    return str(shim_path)


def _escape_cmd_meta_twice(match: re.Match[str]) -> str:
    ch = match.group(1)
    return "^^^^" if ch == "^" else f"^^^{ch}"


def _quote_windows_cmd_arg(arg: str) -> str:
    """Quote a single argument for invocation through `cmd.exe /d /s /c` into a .cmd/.bat shim.

    Applies MSVC CRT quoting first, then double-escapes cmd.exe metacharacters when embedded
    quotes combine with whitespace/metacharacters or when `%`, `!`, or `^` appear (since npm
    shims forward `%*` through a second cmd.exe parse pass). Prefer native `claude.exe` when present.
    """
    if "\r" in arg or "\n" in arg or "\0" in arg:
        raise ValueError("Refusing to pass newline or NUL characters through a Windows .cmd/.bat shim.")
    crt = subprocess.list2cmdline([arg])
    is_quoted = len(crt) >= 2 and crt[0] == '"' and crt[-1] == '"'
    if '"' not in arg and not any(ch in arg for ch in "%!^"):
        if is_quoted or not any(ch in arg for ch in "&|<>()"):
            return crt
    if '"' in arg and not any(ch in arg for ch in _CMD_UNSAFE_QUOTED_CHARS):
        return crt
    return _CMD_META_RE.sub(_escape_cmd_meta_twice, crt)


def _prepare_popen_command(cmd: list[str]) -> list[str] | str:
    """Prepare a command for subprocess.Popen, safely wrapping Windows .cmd/.bat shims."""
    if sys.platform != "win32" or not cmd or not cmd[0].lower().endswith((".cmd", ".bat")):
        return cmd
    exe = cmd[0]
    if any(ch in exe for ch in ('"', "\r", "\n", "\0")):
        raise ValueError(f"Unsafe characters in Windows batch executable path: {exe!r}")
    comspec = (os.environ.get("COMSPEC") or "cmd.exe").strip().strip('"')
    inner_parts = [f'"{exe}"', *(_quote_windows_cmd_arg(arg) for arg in cmd[1:])]
    return f'"{comspec}" /d /s /c "{" ".join(inner_parts)}"'


def _format_command_for_display(cmd: list[str]) -> str:
    if sys.platform == "win32":
        return subprocess.list2cmdline(cmd)
    return shlex.join(cmd)


def find_claude_bin(explicit_bin: str | None = None) -> str:
    """Resolve the local Claude Code CLI executable path."""
    if explicit_bin:
        expanded = str(Path(explicit_bin).expanduser())
        if _is_executable_file(expanded):
            return expanded
        raise FileNotFoundError(f"Specified --claude-bin is not an executable file: {expanded}")

    env_bin = os.environ.get("CLAUDE_BIN")
    if env_bin:
        expanded = str(Path(env_bin).expanduser())
        if _is_executable_file(expanded):
            return expanded
        raise FileNotFoundError(f"CLAUDE_BIN is not an executable file: {expanded}")

    if sys.platform == "win32":
        found_exe = shutil.which("claude.exe")
        if found_exe:
            return found_exe
        found = shutil.which("claude")
        if found and _is_executable_file(found):
            return _unwrap_windows_claude_exe(Path(found))
        for candidate in _windows_candidate_claude_bins():
            if _is_executable_file(candidate):
                return _unwrap_windows_claude_exe(Path(candidate))
    else:
        found = shutil.which("claude")
        if found:
            return found
        for candidate in CANDIDATE_CLAUDE_BINS:
            expanded = str(Path(candidate).expanduser())
            if _is_executable_file(expanded):
                return expanded

    raise FileNotFoundError(
        "Could not find `claude` CLI in PATH or standard macOS/Linux/Windows install locations "
        "(~/.local/bin, Homebrew, WinGet, Scoop, or npm). Set --claude-bin or CLAUDE_BIN."
    )


def load_prompt(
    prompt: str | None,
    prompt_file: str | None,
    *,
    allow_empty_dry_run: bool = False,
) -> str:
    """Load prompt text from --prompt-file, --prompt, or stdin."""
    if prompt_file:
        return Path(prompt_file).expanduser().read_text(encoding="utf-8")
    if prompt is not None:
        if prompt == "-":
            return sys.stdin.read()
        return prompt
    if allow_empty_dry_run:
        return "<dry-run>"
    if not sys.stdin.isatty():
        return sys.stdin.read()
    raise ValueError("Provide --prompt-file, --prompt, or pipe prompt via stdin.")


def resolve_images(images: list[str] | None) -> list[Path]:
    """Resolve and verify local image paths passed via --image."""
    resolved: list[Path] = []
    for raw in images or []:
        p = Path(raw).expanduser().resolve()
        if not p.is_file():
            raise FileNotFoundError(f"Image file does not exist: {p}")
        resolved.append(p)
    return resolved


def _detect_image_mime(raw: bytes, path: Path) -> str:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    ext_mime = _IMAGE_EXT_MIME.get(path.suffix.lower())
    if ext_mime is not None:
        return ext_mime
    raise ValueError(
        f"Unsupported image format for {path} (supported formats: PNG, JPEG, GIF, WebP)."
    )


def encode_image_to_content_block(path: Path) -> dict[str, Any]:
    """Encode a local image file as an Anthropic base64 image content block."""
    p = Path(path).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"Image file does not exist: {p}")
    size = p.stat().st_size
    if size > DEFAULT_MAX_IMAGE_BYTES:
        raise ValueError(
            f"Image file exceeds {DEFAULT_MAX_IMAGE_BYTES} byte limit ({size} bytes): {p}"
        )
    raw = p.read_bytes()
    if len(raw) > DEFAULT_MAX_IMAGE_BYTES:
        raise ValueError(
            f"Image file exceeds {DEFAULT_MAX_IMAGE_BYTES} byte limit ({len(raw)} bytes): {p}"
        )
    mime = _detect_image_mime(raw, p)
    b64 = base64.b64encode(raw).decode("ascii")
    return {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": mime,
            "data": b64,
        },
    }


def build_user_message_payload(
    text: str,
    images: list[Path] | None = None,
) -> dict[str, Any]:
    """Build a Claude Code `stream-json` stdin user message payload."""
    if not images:
        return {
            "type": "user",
            "message": {
                "role": "user",
                "content": text,
            },
        }
    content: list[dict[str, Any]] = [
        {"type": "text", "text": text},
        *(encode_image_to_content_block(Path(p)) for p in images),
    ]
    return {
        "type": "user",
        "message": {
            "role": "user",
            "content": content,
        },
    }


def check_recursion_guard(
    target: str = "claude",
    *,
    allow_nested: bool = False,
) -> list[str]:
    """Enforce PAIR_CALL_STACK / PAIR_MAX_DEPTH recursion limits and return the updated stack."""
    clean_target = target.strip() or PROVIDER
    raw_stack = os.environ.get("PAIR_CALL_STACK", "")
    stack = [entry.strip() for entry in raw_stack.split(":") if entry.strip()]

    if not allow_nested:
        if clean_target in stack:
            raise RuntimeError(
                f"Recursion guard blocked invoking '{clean_target}': "
                f"already in PAIR_CALL_STACK ({':'.join(stack)}). "
                "Pass --allow-nested to override."
            )
        raw_max_depth = os.environ.get("PAIR_MAX_DEPTH", "").strip()
        max_depth = 1
        if raw_max_depth:
            try:
                max_depth = max(1, int(raw_max_depth))
            except ValueError:
                max_depth = 1
        if len(stack) >= max_depth:
            raise RuntimeError(
                f"Recursion guard blocked invoking '{clean_target}': "
                f"PAIR_CALL_STACK depth {len(stack)} reached PAIR_MAX_DEPTH ({max_depth}) "
                f"[{':'.join(stack)}]. Pass --allow-nested or raise PAIR_MAX_DEPTH to override."
            )

    return [*stack, clean_target]


def build_child_env(new_stack: list[str]) -> dict[str, str]:
    """Create child process environment with CLAUDECODE stripped and PAIR_CALL_STACK updated."""
    env = dict(os.environ)
    env.pop("CLAUDECODE", None)
    if sys.platform == "win32":
        for key in [k for k in env if k.upper() == "CLAUDECODE"]:
            env.pop(key, None)
    env["PAIR_CALL_STACK"] = ":".join(entry for entry in new_stack if entry)
    return env


def truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    """Truncate text safely to at most max_bytes UTF-8 bytes without splitting code points."""
    if max_bytes <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore")


def tail_text(path: Path, max_chars: int = 3000) -> str:
    if not path.exists():
        return ""
    data = path.read_text(encoding="utf-8", errors="replace")
    if len(data) <= max_chars:
        return data.strip()
    return "...(truncated)...\n" + data[-max_chars:].strip()


def _popen_process_group_kwargs() -> dict[str, Any]:
    """Return subprocess.Popen kwargs that place the child in its own process group."""
    if sys.platform == "win32":
        return {
            "creationflags": getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", _WIN_CREATE_NEW_PROCESS_GROUP
            )
        }
    return {"start_new_session": True}


def _signal_process_group_graceful(proc: subprocess.Popen[Any]) -> None:
    """Send a best-effort graceful termination signal to a child process group."""
    if sys.platform == "win32":
        if proc.poll() is not None:
            return
        ctrl_break = getattr(signal, "CTRL_BREAK_EVENT", None)
        if ctrl_break is not None:
            try:
                os.kill(proc.pid, ctrl_break)
                return
            except (OSError, ValueError):
                pass
        try:
            proc.terminate()
        except OSError:
            pass
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass


def _force_kill_process_group(proc: subprocess.Popen[Any]) -> None:
    """Force-terminate a child process and its descendants."""
    if sys.platform == "win32":
        if proc.poll() is not None:
            return
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _terminate_process_group(proc: subprocess.Popen[Any], grace_seconds: float = 5.0) -> int:
    _signal_process_group_graceful(proc)
    try:
        return proc.wait(timeout=grace_seconds)
    except subprocess.TimeoutExpired:
        _force_kill_process_group(proc)
        return proc.wait()


def _dir_size_bytes(path: Path) -> int:
    total = 0
    for root, _, files in os.walk(path):
        for fname in files:
            fpath = Path(root) / fname
            try:
                if not fpath.is_symlink():
                    total += fpath.stat().st_size
            except OSError:
                pass
    return total


def _format_bytes(num_bytes: int) -> str:
    val = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024.0 or unit == "GB":
            return f"{int(val)} {unit}" if unit == "B" else f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{num_bytes} B"

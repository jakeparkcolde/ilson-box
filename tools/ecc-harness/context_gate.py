#!/usr/bin/env python3
"""ECC PreCompact Auto-Checkpoint + PostCompact Restore + Context-Gate.

Python 3.9+ standard library only.
Compatible with ~/.cache/context-watch/<session_id>.json
({"agent": "claude-code", "percent": 82, "updated": ...}).
Checkpoints live under ECC_CHECKPOINT_ROOT (default: ~/.local/share/context-watch/checkpoints)
and NEVER pollute the project's git repository.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    from . import profiles as _profiles
    from . import redact as _redact
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import profiles as _profiles
    import redact as _redact


SID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
MAX_STDIN_BYTES = 1024 * 1024
MAX_TRANSCRIPT_TAIL_BYTES = 256 * 1024  # 256KB
POST_COMPACT_MAX_AGE_SECONDS = 6 * 3600  # 6 hours
CONTEXT_FRESH_MAX_AGE_SECONDS = 30 * 60  # 30 minutes
MAX_CHANGED_PATHS = 20
MAX_USER_REQUESTS = 5
MAX_TOOL_CALLS = 10
MAX_REDACT_INPUT_CHARS = 8192


def get_checkpoint_root(override: Optional[str] = None) -> Path:
    raw = (
        override
        or os.environ.get("ECC_CHECKPOINT_ROOT")
        or str(Path.home() / ".local/share/context-watch/checkpoints")
    )
    return Path(raw).expanduser()


def get_cache_root(override: Optional[str] = None) -> Path:
    raw = (
        override
        or os.environ.get("ECC_CONTEXT_CACHE_ROOT")
        or str(Path.home() / ".cache/context-watch")
    )
    return Path(raw).expanduser()


def get_gate_mode(override: Optional[str] = None) -> str:
    explicit = (
        str(override).strip()
        if (override is not None and str(override).strip())
        else os.environ.get("ECC_CONTEXT_GATE_MODE", "").strip()
    )
    if explicit:
        return "enforce" if explicit.lower() == "enforce" else "advisory"
    return _profiles.resolve_prompt_gate_default_mode()


def project_slug_for(proj: Dict[str, str]) -> str:
    base = _redact.safe_slug(proj.get("project_name", "project"), fallback="project", max_len=36)
    pid = re.sub(r"[^A-Za-z0-9]", "", proj.get("project_id", ""))[:12] or "000000000000"
    return f"{base}-{pid}"


def valid_session_id(sid: Any) -> Optional[str]:
    if isinstance(sid, str) and SID_RE.fullmatch(sid):
        return sid
    return None


def read_context_usage(sid: Optional[str], cache_root: Path) -> Optional[Dict[str, Any]]:
    """Read ~/.cache/context-watch/<sid>.json safely."""
    valid_sid = valid_session_id(sid)
    if not valid_sid:
        return None
    cache_file = cache_root / f"{valid_sid}.json"
    if not cache_file.is_file() or cache_file.is_symlink():
        return None
    try:
        data = json.loads(cache_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    pct = data.get("percent")
    updated = data.get("updated")
    agent = data.get("agent")
    if isinstance(pct, bool) or not isinstance(pct, (int, float)) or not (0 <= pct <= 100):
        return None
    if isinstance(updated, bool) or not isinstance(updated, (int, float)):
        return None
    if agent is not None and agent != "claude-code":
        return None
    return {
        "session_id": valid_sid,
        "agent": agent or "claude-code",
        "percent": pct,
        "updated": float(updated),
    }


def _run_git(cwd: str, args: Sequence[str], timeout: float = 3.0) -> Optional[str]:
    if not os.path.isdir(cwd):
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", cwd, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def collect_git_summary(cwd: str) -> Dict[str, Any]:
    """Collect git branch, HEAD, and top 20 changed paths without reading file contents."""
    branch_out = _run_git(cwd, ["rev-parse", "--abbrev-ref", "HEAD"])
    if branch_out is None:
        return {"is_git": False}

    branch = _redact.redact_text(branch_out.strip())
    head_out = _run_git(cwd, ["log", "-1", "--format=%h %s"])
    head = _redact.redact_text(head_out.strip()) if head_out else "(no commits)"

    status_out = _run_git(cwd, ["status", "--porcelain"])
    changed_paths: List[str] = []
    if status_out:
        for line in status_out.splitlines():
            if not line.strip():
                continue
            code = line[:2]
            rel_path = line[3:].strip() if len(line) > 3 else line.strip()
            changed_paths.append(f"{code.strip() or '?'} {_redact.redact_text(rel_path)}")

    return {
        "is_git": True,
        "branch": branch,
        "head": head,
        "changed_count": len(changed_paths),
        "changed_paths": changed_paths[:MAX_CHANGED_PATHS],
    }


def _summarize_tool_use_input(tool_input: Any) -> str:
    if not isinstance(tool_input, dict):
        if not tool_input:
            return ""
        red = _redact.redact_text(str(tool_input).strip()[:MAX_REDACT_INPUT_CHARS])
        first_line = next((ln.strip() for ln in red.splitlines() if ln.strip()), "")
        return first_line[:120]
    for key in ("file_path", "path", "command", "pattern", "query", "url"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            # Redact full input (up to 8KB) BEFORE extracting first line and truncating.
            red = _redact.redact_text(val.strip()[:MAX_REDACT_INPUT_CHARS])
            first_line = next((ln.strip() for ln in red.splitlines() if ln.strip()), "")
            return f"{key}={first_line[:120]}"
    return ""


def extract_transcript_summary(transcript_path: Optional[str]) -> Dict[str, List[str]]:
    """Safely inspect the last 256KB of a JSONL transcript for user requests & tool calls."""
    user_requests: List[str] = []
    tool_calls: List[str] = []
    if not isinstance(transcript_path, str) or not transcript_path.strip():
        return {"user_requests": user_requests, "tool_calls": tool_calls}

    tpath = Path(transcript_path).expanduser()
    if not tpath.is_file() or tpath.is_symlink():
        return {"user_requests": user_requests, "tool_calls": tool_calls}

    try:
        size = tpath.stat().st_size
        with tpath.open("rb") as fh:
            if size > MAX_TRANSCRIPT_TAIL_BYTES:
                fh.seek(size - MAX_TRANSCRIPT_TAIL_BYTES)
                fh.readline()  # discard truncated first line
            raw = fh.read(MAX_TRANSCRIPT_TAIL_BYTES)
    except OSError:
        return {"user_requests": user_requests, "tool_calls": tool_calls}

    for line in raw.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue

        msg = obj.get("message") if isinstance(obj.get("message"), dict) else None
        role = obj.get("role") or (msg.get("role") if msg else None) or obj.get("type")
        content = msg.get("content") if (msg and "content" in msg) else obj.get("content")

        if role in ("user", "human"):
            text = ""
            if isinstance(content, str):
                text = content.strip()
            elif isinstance(content, list):
                parts = [
                    blk.get("text", "").strip()
                    for blk in content
                    if isinstance(blk, dict) and blk.get("type") == "text" and isinstance(blk.get("text"), str)
                ]
                text = " ".join(p for p in parts if p)
            if text:
                red_text = _redact.redact_text(text[:MAX_REDACT_INPUT_CHARS])
                compact = " ".join(red_text.split())
                user_requests.append(compact[:240])

        # Assistant tool_use blocks
        if isinstance(content, list):
            for blk in content:
                if isinstance(blk, dict) and blk.get("type") == "tool_use":
                    tname = _redact.redact_text(str(blk.get("name") or "tool")[:256])[:64]
                    tsum = _summarize_tool_use_input(blk.get("input"))
                    tool_calls.append(f"{tname} ({tsum})" if tsum else tname)

        # Flat tool event style
        if obj.get("tool_name") and obj.get("type") not in ("user", "human"):
            tname = _redact.redact_text(str(obj.get("tool_name"))[:256])[:64]
            tsum = _summarize_tool_use_input(obj.get("tool_input"))
            tool_calls.append(f"{tname} ({tsum})" if tsum else tname)

    return {
        "user_requests": user_requests[-MAX_USER_REQUESTS:],
        "tool_calls": tool_calls[-MAX_TOOL_CALLS:],
    }


def run_pre_compact(
    payload: Dict[str, Any],
    checkpoint_root: Optional[Path] = None,
    cache_root: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """Save a redacted PreCompact checkpoint markdown and atomically update latest.json."""
    if not _profiles.is_hook_enabled("pre-compact"):
        return None
    if not isinstance(payload, dict):
        return None

    cp_root = checkpoint_root if checkpoint_root is not None else get_checkpoint_root()
    c_root = cache_root if cache_root is not None else get_cache_root()

    cwd_raw = payload.get("cwd")
    cwd = cwd_raw if isinstance(cwd_raw, str) and cwd_raw.strip() else os.getcwd()
    proj = _redact.resolve_project(cwd)
    slug = project_slug_for(proj)

    raw_sid = payload.get("session_id")
    sid_valid = valid_session_id(raw_sid)
    sid_display = sid_valid if sid_valid else (_redact.safe_slug(str(raw_sid or "unknown"), fallback="unknown", max_len=32))
    sid8 = _redact.safe_slug(sid_display[:8], fallback="unknown", max_len=8)
    trigger = _redact.redact_text(str(payload.get("trigger") or "unknown")[:256])[:64]

    now_dt = _redact.now_kst()
    now_iso = _redact.iso_kst(now_dt)
    now_ts = time.time()
    stamp = now_dt.strftime("%Y%m%d-%H%M%S")

    proj_dir = cp_root / slug
    cp_path = proj_dir / f"{stamp}-{sid8}.md"
    if cp_path.exists():
        ms = int((now_ts % 1.0) * 1000)
        cp_path = proj_dir / f"{stamp}-{ms:03d}-{sid8}.md"

    usage = read_context_usage(sid_valid, c_root)
    git_info = collect_git_summary(proj["root"])
    transcript_info = extract_transcript_summary(payload.get("transcript_path"))

    lines: List[str] = [
        "# ECC PreCompact Checkpoint",
        "",
        f"- **시각 (KST)**: {now_dt.strftime('%Y-%m-%d %H:%M:%S KST')} ({now_iso})",
        f"- **session_id**: `{sid_display}`",
        f"- **trigger**: `{trigger}`",
        f"- **project**: `{proj['project_name']}` (`{proj['project_id']}`)",
        f"- **cwd**: `{_redact.redact_text(cwd)}`",
    ]
    if usage is not None:
        upd_str = _redact.iso_kst(datetime.fromtimestamp(usage["updated"], tz=_redact.KST))
        lines.append(f"- **context_usage**: `{usage['percent']}%` (updated `{upd_str}`, agent `{usage['agent']}`)")
    else:
        lines.append("- **context_usage**: unavailable")

    lines.extend(["", "## Git 상태", ""])
    if git_info.get("is_git"):
        lines.append(f"- **branch**: `{git_info['branch']}`")
        lines.append(f"- **HEAD**: `{git_info['head']}`")
        lines.append(f"- **changed_files**: {git_info['changed_count']}건")
        if git_info["changed_paths"]:
            lines.append("")
            lines.append("### 변경 파일 (상위 20개 경로, 내용 미포함)")
            lines.append("")
            for p in git_info["changed_paths"]:
                lines.append(f"- `{p}`")
    else:
        lines.append("- Git 저장소 아님")

    lines.extend(["", "## 최근 사용자 요청 (트랜스크립트 끝부분 요약)", ""])
    if transcript_info["user_requests"]:
        for idx, req in enumerate(transcript_info["user_requests"], 1):
            lines.append(f"{idx}. {req}")
    else:
        lines.append("- (추출된 사용자 요청 없음)")

    lines.extend(["", "## 최근 도구 실행 요약", ""])
    if transcript_info["tool_calls"]:
        for tc in transcript_info["tool_calls"]:
            lines.append(f"- {tc}")
    else:
        lines.append("- (추출된 도구 실행 없음)")
    lines.append("")

    # Defense-in-depth fail-closed redaction across the entire markdown document.
    rendered = _redact.redact_text("\n".join(lines))
    written_cp = _redact.atomic_write_text(cp_path, rendered, base_dir=cp_root)

    pointer: Dict[str, Any] = {
        "checkpoint_path": str(written_cp),
        "session_id": sid_display,
        "project_id": proj["project_id"],
        "project_name": proj["project_name"],
        "trigger": trigger,
        "created_at": now_iso,
        "created_ts": now_ts,
        "percent": usage["percent"] if usage is not None else None,
    }
    _redact.atomic_write_json(proj_dir / "latest.json", pointer, base_dir=cp_root, redact=True)
    if sid_valid:
        _redact.atomic_write_json(proj_dir / f"{sid_valid}.latest.json", pointer, base_dir=cp_root, redact=True)
    return pointer


def _parse_created_ts(pointer: Dict[str, Any]) -> Optional[float]:
    ts = pointer.get("created_ts")
    if isinstance(ts, (int, float)) and not isinstance(ts, bool):
        return float(ts)
    created_at = pointer.get("created_at")
    if isinstance(created_at, str) and created_at.strip():
        try:
            return datetime.fromisoformat(created_at).timestamp()
        except ValueError:
            return None
    return None


def _load_pointer_if_valid(
    pointer_path: Path,
    cp_root: Path,
    cur_ts: float,
) -> Tuple[Optional[Dict[str, Any]], Optional[Path], bool]:
    """Read a pointer JSON and validate its checkpoint path + 6h freshness.

    Returns (pointer, safe_checkpoint_path, existed_and_parsed).
    """
    if not pointer_path.is_file() or pointer_path.is_symlink():
        return None, None, False
    try:
        pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, None, False
    if not isinstance(pointer, dict):
        return None, None, False

    cp_path_str = pointer.get("checkpoint_path")
    if not isinstance(cp_path_str, str) or not cp_path_str.strip():
        return None, None, True

    try:
        safe_cp = _redact.ensure_safe_path(cp_root, cp_path_str)
    except ValueError:
        return None, None, True
    if not safe_cp.is_file() or safe_cp.is_symlink():
        return None, None, True

    created_ts = _parse_created_ts(pointer)
    if created_ts is None:
        return None, None, True
    age = cur_ts - created_ts
    if age < -60 or age > POST_COMPACT_MAX_AGE_SECONDS:
        return None, None, True

    return pointer, safe_cp, True


def run_post_compact(
    payload: Dict[str, Any],
    checkpoint_root: Optional[Path] = None,
    now_ts: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """Return a concise 2-line restore hint for SessionStart(matcher='compact') or PostCompact."""
    if not _profiles.is_hook_enabled("post-compact"):
        return None
    if not isinstance(payload, dict):
        return None
    cp_root = checkpoint_root if checkpoint_root is not None else get_checkpoint_root()
    cwd_raw = payload.get("cwd")
    cwd = cwd_raw if isinstance(cwd_raw, str) and cwd_raw.strip() else os.getcwd()
    proj = _redact.resolve_project(cwd)
    slug = project_slug_for(proj)
    proj_dir = cp_root / slug
    cur_ts = now_ts if now_ts is not None else time.time()

    pointer: Optional[Dict[str, Any]] = None
    safe_cp: Optional[Path] = None

    # Prefer session-specific pointer (<sid>.latest.json) to prevent cross-pane mixups;
    # fall back to project-wide latest.json only when no session-specific pointer exists.
    sid_valid = valid_session_id(payload.get("session_id"))
    if sid_valid:
        sid_ptr_path = proj_dir / f"{sid_valid}.latest.json"
        pointer, safe_cp, existed = _load_pointer_if_valid(sid_ptr_path, cp_root, cur_ts)
        if existed and pointer is None:
            return None

    if pointer is None or safe_cp is None:
        pointer, safe_cp, _ = _load_pointer_if_valid(proj_dir / "latest.json", cp_root, cur_ts)

    if pointer is None or safe_cp is None:
        return None

    pct = pointer.get("percent")
    pct_text = f"{pct}%" if isinstance(pct, (int, float)) and not isinstance(pct, bool) else "N/A"
    created_at = _redact.redact_text(str(pointer.get("created_at") or ""))
    safe_cp_text = _redact.redact_text(str(safe_cp))

    line1 = f"[ECC PreCompact 체크포인트] 직전 작업 상태가 저장되어 있습니다: {safe_cp_text}"
    line2 = f"시각: {created_at} | 컨텍스트: {pct_text} — 필요 시 위 체크포인트를 읽어 작업을 이어가세요."
    message = f"{line1}\n{line2}"

    # Claude Code PostCompact does not support hookSpecificOutput.additionalContext;
    # emit schema-compatible systemMessage only when explicitly called from PostCompact.
    if payload.get("hook_event_name") == "PostCompact":
        return {"systemMessage": message}

    return {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": message,
        }
    }


def _resolve_validated_cp_hint(cp_root: Path, proj_dir: Path, sid: str) -> str:
    """Resolve and validate checkpoint path hint without leaking invalid/escaped paths."""
    for ptr_path in (proj_dir / f"{sid}.latest.json", proj_dir / "latest.json"):
        if not ptr_path.is_file() or ptr_path.is_symlink():
            continue
        try:
            ptr = json.loads(ptr_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(ptr, dict):
            continue
        cp_path_str = ptr.get("checkpoint_path")
        if not isinstance(cp_path_str, str) or not cp_path_str.strip():
            continue
        try:
            safe_cp = _redact.ensure_safe_path(cp_root, cp_path_str)
        except ValueError:
            continue
        if safe_cp.is_file() and not safe_cp.is_symlink():
            return _redact.redact_text(str(safe_cp))
    return _redact.redact_text(str(proj_dir))


def run_prompt_gate(
    payload: Dict[str, Any],
    checkpoint_root: Optional[Path] = None,
    cache_root: Optional[Path] = None,
    mode: Optional[str] = None,
    now_ts: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """Context-gate at UserPromptSubmit with cross-repo per-session 80%/90% deduplication via flock."""
    if not _profiles.is_hook_enabled("prompt-gate"):
        return None
    if not isinstance(payload, dict):
        return None

    sid = valid_session_id(payload.get("session_id"))
    if not sid:
        return None

    cp_root = checkpoint_root if checkpoint_root is not None else get_checkpoint_root()
    c_root = cache_root if cache_root is not None else get_cache_root()
    gate_mode = get_gate_mode(mode)
    cur_ts = now_ts if now_ts is not None else time.time()

    usage = read_context_usage(sid, c_root)
    if usage is None:
        return None

    pct = usage["percent"]
    age = cur_ts - usage["updated"]
    if not (80 <= pct <= 100) or not (0 <= age <= CONTEXT_FRESH_MAX_AGE_SECONDS):
        return None

    level = "90" if pct >= 90 else "80"

    cwd_raw = payload.get("cwd")
    cwd = cwd_raw if isinstance(cwd_raw, str) and cwd_raw.strip() else os.getcwd()
    proj = _redact.resolve_project(cwd)
    slug = project_slug_for(proj)
    proj_dir = cp_root / slug

    # Shared gate state at checkpoint root (keyed by session_id) prevents duplicate alerts
    # when one Claude session moves across multiple repositories.
    state_path = cp_root / "gate_state.json"
    now_dt = datetime.fromtimestamp(cur_ts, tz=_redact.KST)
    today = now_dt.date().isoformat()
    now_iso = _redact.iso_kst(now_dt)

    should_notify = {"value": False}

    def _updater(current: Any) -> Dict[str, Any]:
        state = current if isinstance(current, dict) else {}
        raw_sessions = state.get("sessions") if isinstance(state.get("sessions"), dict) else {}
        # Prune stale-date entries to keep gate_state.json bounded.
        sessions: Dict[str, Any] = {
            k: v for k, v in raw_sessions.items() if isinstance(v, dict) and v.get("date") == today
        }
        entry = sessions.get(sid) if isinstance(sessions.get(sid), dict) else {}

        raw_levels = entry.get("notified_levels")
        notified = [str(x) for x in raw_levels] if isinstance(raw_levels, list) else []

        if level in notified:
            should_notify["value"] = False
            return {
                "version": 1,
                "updated_at": state.get("updated_at") or now_iso,
                "sessions": sessions,
            }

        new_levels = set(notified)
        new_levels.add(level)
        if level == "90":
            new_levels.add("80")

        sessions[sid] = {
            "date": today,
            "notified_levels": sorted(new_levels),
            "last_percent": pct,
            "last_mode": gate_mode,
            "updated_at": now_iso,
        }
        should_notify["value"] = True
        return {
            "version": 1,
            "updated_at": now_iso,
            "sessions": sessions,
        }

    _redact.locked_update_json(
        state_path,
        updater=_updater,
        default_factory=lambda: {"version": 1, "sessions": {}},
        base_dir=cp_root,
        redact=True,
    )

    if not should_notify["value"]:
        return None

    cp_hint = _resolve_validated_cp_hint(cp_root, proj_dir, sid)

    if gate_mode == "enforce":
        if level == "90":
            msg = (
                f"[ECC Context-Gate: ENFORCE | 컨텍스트 {pct}%] 임계치 90% 초과. "
                f"현재 작은 단계만 즉시 마무리하고 안전한 정지점에서 체크포인트({cp_hint})에 상태를 저장한 뒤 즉시 /compact 를 실행하세요."
            )
        else:
            msg = (
                f"[ECC Context-Gate: ENFORCE | 컨텍스트 {pct}%] 임계치 80% 도달. "
                f"다음 안전한 정지점에서 체크포인트({cp_hint})에 상태를 저장하고 /compact 를 실행하세요."
            )
    else:
        if level == "90":
            msg = (
                f"[ECC Context-Gate: ADVISORY | 컨텍스트 {pct}%] 사용률이 높습니다. "
                f"체크포인트 경로({cp_hint})를 확인하고 가급적 빠르게 /compact 를 권고합니다."
            )
        else:
            msg = (
                f"[ECC Context-Gate: ADVISORY | 컨텍스트 {pct}%] 다음 안전한 시점에 상태를 정리하고 /compact 를 권고합니다. "
                f"체크포인트 경로: {cp_hint}"
            )

    return {
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": msg,
        }
    }


def _read_stdin_json_safe() -> Optional[Dict[str, Any]]:
    if sys.stdin is None or sys.stdin.isatty():
        return None
    try:
        raw = sys.stdin.read(MAX_STDIN_BYTES)
        if not raw or not raw.strip():
            return None
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="context_gate.py",
        description="ECC PreCompact Auto-Checkpoint & Context-Gate hooks",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("pre-compact", help="PreCompact hook: save redacted checkpoint & update latest.json")
    sub.add_parser("post-compact", help="PostCompact/SessionStart hook: emit 2-line restore hint")
    sub.add_parser("prompt-gate", help="UserPromptSubmit hook: 80%%/90%% advisory/enforce context gate")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    # All subcommands of context_gate.py are hooks -> always fail-safe exit 0.
    try:
        parser = build_parser()
        raw_argv = _redact.strip_ecc_marker_argv(argv)
        args = parser.parse_args(raw_argv)
    except (SystemExit, Exception):
        # Allow --help cleanly (code 0); fail-safe exit 0 for hook invocations.
        return 0

    try:
        if not _profiles.is_hook_enabled(args.command):
            return 0

        payload = _read_stdin_json_safe()
        if payload is None:
            return 0

        if args.command == "pre-compact":
            run_pre_compact(payload)
            return 0

        if args.command == "post-compact":
            out = run_post_compact(payload)
            if out:
                print(json.dumps(out, ensure_ascii=False))
            return 0

        if args.command == "prompt-gate":
            out = run_prompt_gate(payload)
            if out:
                print(json.dumps(out, ensure_ascii=False))
            return 0
    except Exception:
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

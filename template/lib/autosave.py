#!/usr/bin/env python3
"""ilson-autosave: Cross-platform safe local Git commit & shadow snapshot engine.

Python 3.9+ standard library only (macOS + Windows).

Core Security & Safety Invariants:
- NEVER invokes ``git push`` anywhere (local commits and shadow snapshots ONLY).
- Fail-closed secret, blocked-path, size (> 10 MiB), and symlink-escape scanner.
- NEVER prints raw secret values in stdout, stderr, logs, or JSON output.
- Background snapshots use an isolated temporary ``GIT_INDEX_FILE`` and
  ``git commit-tree`` + ``git update-ref`` on ``refs/heads/wip/auto-save/<YYYYMMDD>-<slug>``
  so the user's real ``.git/index``, working tree, and current branch ``HEAD``
  are never modified.
- Always uses ``subprocess.run(..., shell=False)`` with explicit argv lists.
"""
from __future__ import annotations

import argparse
import base64
from datetime import datetime, timedelta, timezone
import difflib
import errno
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import plistlib
import re
import secrets
import stat
import subprocess
import sys
import tempfile
from typing import Any, Callable, Optional

_O_BINARY = getattr(os, "O_BINARY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400

KST = timezone(timedelta(hours=9))
AUTOSAVE_REF_PREFIX = "refs/heads/wip/auto-save/"
AUTOSAVE_SUBJECT_PREFIX = "wip(autosave):"
DEFAULT_MAX_REFS = 7
DEFAULT_EVERY_MINUTES = 60
MIN_EVERY_MINUTES = 5
MAX_EVERY_MINUTES = 1440

MAX_FILE_BYTES = 10 * 1024 * 1024  # 10 MiB
MAX_CONTENT_SCAN_BYTES = MAX_FILE_BYTES  # Fail-closed: scan all candidate files up to MAX_FILE_BYTES
SCAN_CHUNK_BYTES = 1024 * 1024  # 1 MiB streaming chunks
SCAN_OVERLAP_BYTES = 4096  # 4 KiB overlap across chunk boundaries
MAX_DIFF_BYTES = 512 * 1024  # 512 KiB

MAC_SCHEDULE_LABEL = "com.ilson.autosave"
WIN_SCHEDULE_TASK = "IlsonAutoSave"

DEFAULT_GIT_USER_NAME = "Ilson User"
DEFAULT_GIT_USER_EMAIL = "@".join(("autosave", "local.invalid"))

IN_PROGRESS_MARKERS = (
    "MERGE_HEAD",
    "REBASE_HEAD",
    "rebase-merge",
    "rebase-apply",
    "CHERRY_PICK_HEAD",
    "BISECT_LOG",
)

# Exact lowercase filenames that must never be committed or snapshotted
BLOCKED_EXACT_NAMES = frozenset({
    ".env",
    "id_rsa",
    "id_ed25519",
    "credentials.json",
    "cloud-runner.json",
    "sns-tokens.json",
    "pairing.json",
    ".ds_store",
    "thumbs.db",
})

# Lowercase filename suffixes that must never be committed or snapshotted
BLOCKED_SUFFIXES = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".jks",
    ".serial",
    ".serial.short",
)

# Lowercase directory names whose contents must never be committed or snapshotted
BLOCKED_DIR_PARTS = frozenset({
    ".credentials",
    "secrets",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
})

UTF16_BOMS = (b"\xff\xfe", b"\xfe\xff")

# Content secret detection patterns (compiled on bytes; matched values are NEVER printed)
SECRET_PATTERNS: tuple[tuple[str, re.Pattern[bytes]], ...] = tuple(
    (name, re.compile(pattern))
    for name, pattern in (
        ("private_key", rb"-{5}BEGIN [A-Z0-9 ]*PRIVATE KEY-{5}"),
        ("anthropic_api_key", rb"\bsk-ant-[A-Za-z0-9_-]{20,}\b"),
        ("openai_api_key", rb"\bsk-(?!ant-)(?:proj-|svcacct-|live-|test-)?[A-Za-z0-9_-]{20,}\b"),
        ("github_token", rb"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
        ("aws_access_key", rb"\bAKIA[0-9A-Z]{16}\b"),
        ("google_api_key", rb"\bAIza[0-9A-Za-z_-]{30,}\b"),
        ("slack_token", rb"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
        ("telegram_bot_token", rb"\b[0-9]{8,10}:AA[A-Za-z0-9_-]{30,}\b"),
        ("supabase_secret", rb"\b(?:sb_secret_[A-Za-z0-9_-]{16,}|sbp_[A-Za-z0-9]{20,})\b"),
        ("jwt_token", rb"\beyJ[A-Za-z0-9_-]{15,}\.eyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{10,}"),
        ("bearer_token", rb"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{20,}"),
        (
            "url_credentials",
            rb"(?i)\b(?:https?|ftps?|postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|amqp)://[^/\s:@\"']+:[^/\s@\"']+@[^\s/\"']+",
        ),
    )
)

CommandRunner = Callable[[list[str]], tuple[int, str, str]]


class AutosaveError(RuntimeError):
    """Operational error in ilson-autosave."""


class AutosaveBlockedError(AutosaveError):
    """Fail-closed block error (exit code 2)."""

    def __init__(self, message: str, payload: Optional[dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.payload = payload or {}


# ── Time Helpers ──────────────────────────────────────────────────────────────


def _coerce_utc(now: Optional[datetime] = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _iso_utc(dt: datetime) -> str:
    return _coerce_utc(dt).isoformat().replace("+00:00", "Z")


def _local_kst(now: Optional[datetime] = None) -> datetime:
    return _coerce_utc(now).astimezone(KST)


# ── Private Atomic File Store (0600, symlink/reparse safe) ────────────────────


def _state_dir(home: Path) -> Path:
    return Path(home) / "state"


def _repos_state_path(home: Path) -> Path:
    return _state_dir(home) / "autosave-repos.json"


def _is_sandbox(home: Path) -> bool:
    sandbox_marker = _state_dir(home) / "sandbox"
    return sandbox_marker.exists() or sandbox_marker.is_symlink()


def _is_link_or_reparse(path: Path) -> bool:
    if path.is_symlink():
        return True
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    if os.name == "nt" and (getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT):
        return True
    return False


def _assert_not_symlink(path: Path) -> None:
    parent = path.parent
    if os.name == "nt":
        home_parent = parent.parent
        if home_parent != parent and str(home_parent) not in ("/var", "/tmp", "/etc"):
            if _is_link_or_reparse(home_parent):
                raise AutosaveError(
                    f"보안 오류: 홈 디렉터리가 심볼릭 링크 또는 리파스 포인트입니다 ({home_parent})"
                )
    if _is_link_or_reparse(parent):
        raise AutosaveError(f"보안 오류: 상태 디렉터리가 심볼릭 링크 또는 리파스 포인트입니다 ({parent})")
    if _is_link_or_reparse(path):
        raise AutosaveError(f"보안 오류: 설정 파일이 심볼릭 링크 또는 리파스 포인트입니다 ({path})")


def _load_windows_acl() -> Optional[Callable[..., Any]]:
    lib_dir = str(Path(__file__).resolve().parent)
    if lib_dir not in sys.path:
        sys.path.insert(0, lib_dir)
    try:
        import license as _license_mod  # type: ignore[import-not-found]
    except ImportError:
        return None
    return getattr(_license_mod, "windows_acl", None)


def _windows_acl_claim_or_verify(path: Path, *, create: bool = False) -> None:
    if os.name != "nt":
        return
    acl_fn = _load_windows_acl()
    if acl_fn is None:
        return
    try:
        acl_fn(path, create=create)
    except Exception as exc:
        raise AutosaveError(
            f"보안 오류: 개인 설정 파일 권한 확인에 실패했습니다 ({path.name}): {exc}"
        ) from exc


def _ensure_private_state_dir(state_dir: Path) -> None:
    if os.name == "nt":
        home_parent = state_dir.parent
        if home_parent != state_dir and str(home_parent) not in ("/var", "/tmp", "/etc"):
            if _is_link_or_reparse(home_parent):
                raise AutosaveError(
                    f"보안 오류: 홈 디렉터리가 심볼릭 링크 또는 리파스 포인트입니다 ({home_parent})"
                )
    if _is_link_or_reparse(state_dir):
        raise AutosaveError(f"보안 오류: 상태 디렉터리가 심볼릭 링크 또는 리파스 포인트입니다 ({state_dir})")
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if _is_link_or_reparse(state_dir) or not state_dir.is_dir():
        raise AutosaveError(f"보안 오류: 상태 디렉터리가 올바르지 않습니다 ({state_dir})")


def _write_private_json(path: Path, data: Any) -> None:
    path = Path(path)
    _assert_not_symlink(path)
    _ensure_private_state_dir(path.parent)
    _assert_not_symlink(path)

    payload = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    tmp_name = f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    tmp_path = path.parent / tmp_name

    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_BINARY, 0o600)
    try:
        if os.name == "nt":
            _windows_acl_claim_or_verify(tmp_path, create=True)
        elif hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        view = memoryview(payload)
        written = 0
        while written < len(payload):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short write")
            written += n
        os.fsync(fd)
    except Exception:
        try:
            os.close(fd)
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise
    os.close(fd)

    try:
        _assert_not_symlink(path)
        os.replace(str(tmp_path), str(path))
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _read_private_json(path: Path, default: Any = None) -> Any:
    path = Path(path)
    _assert_not_symlink(path)
    if os.name == "nt":
        try:
            path.lstat()
        except FileNotFoundError:
            return default
        _assert_not_symlink(path)
        _windows_acl_claim_or_verify(path, create=False)
    try:
        fd = os.open(str(path), os.O_RDONLY | _O_NOFOLLOW | _O_BINARY)
    except FileNotFoundError:
        return default
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise AutosaveError(f"보안 오류: 설정 파일이 심볼릭 링크입니다 ({path})") from exc
        raise AutosaveError(f"상태 파일을 읽을 수 없습니다 ({path.name}): {exc}") from exc
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        raise AutosaveError(f"상태 파일을 읽을 수 없습니다 ({path.name}): {exc}") from exc


# ── Git Subprocess Helpers (NEVER runs git push) ──────────────────────────────


def _run_git(
    repo: Path,
    args: list[str],
    *,
    env: Optional[dict[str, str]] = None,
    input_bytes: Optional[bytes] = None,
    timeout: float = 120.0,
) -> tuple[int, bytes, bytes]:
    """Run git with shell=False and explicit list argv. Strictly forbids push."""
    # Belt-and-suspenders guard: refuse any push subcommand
    for token in args:
        if token == "--":
            break
        if token == "push":
            raise AutosaveError("보안 정책상 ilson autosave는 원격 푸시를 실행하지 않습니다.")
    run_env = os.environ.copy()
    run_env.setdefault("GIT_TERMINAL_PROMPT", "0")
    run_env["GIT_LITERAL_PATHSPECS"] = "1"
    if env:
        run_env.update(env)
        run_env["GIT_LITERAL_PATHSPECS"] = "1"
    cmd = ["git", *args]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(repo),
            env=run_env,
            input=input_bytes,
            capture_output=True,
            shell=False,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise AutosaveError("git 명령을 찾을 수 없습니다. Git이 설치되어 있는지 확인해 주세요.") from exc
    except subprocess.TimeoutExpired as exc:
        raise AutosaveError(f"git 명령 실행 시간이 초과되었습니다: git {' '.join(args[:2])}") from exc
    return proc.returncode, proc.stdout or b"", proc.stderr or b""


def _resolve_repo_context(repo_dir: Optional[str | Path]) -> tuple[Path, Path]:
    """Validate and return (repo_root, git_dir)."""
    start = Path(repo_dir).expanduser() if repo_dir else Path.cwd()
    if not start.exists():
        raise AutosaveError(f"폴더를 찾을 수 없습니다: {start}")
    if not start.is_dir():
        raise AutosaveError(f"디렉터리가 아닙니다: {start}")

    rc, out, err = _run_git(start, ["rev-parse", "--show-toplevel"])
    if rc != 0:
        msg = err.decode("utf-8", errors="replace").strip()
        raise AutosaveError(f"Git 저장소가 아닙니다: {start}" + (f" ({msg})" if msg else ""))
    toplevel = Path(out.decode("utf-8", errors="replace").strip()).resolve()

    rc2, out2, err2 = _run_git(toplevel, ["rev-parse", "--git-dir"])
    if rc2 != 0:
        msg2 = err2.decode("utf-8", errors="replace").strip()
        raise AutosaveError(f"Git 메타데이터를 확인할 수 없습니다: {toplevel}" + (f" ({msg2})" if msg2 else ""))
    raw_git_dir = Path(out2.decode("utf-8", errors="replace").strip())
    git_dir = raw_git_dir if raw_git_dir.is_absolute() else (toplevel / raw_git_dir)
    return toplevel, git_dir.resolve()


def _detect_in_progress_operation(git_dir: Path, entries: Optional[list[tuple[str, str]]] = None) -> Optional[str]:
    for marker in IN_PROGRESS_MARKERS:
        if (git_dir / marker).exists():
            return marker
    if entries:
        for xy, _ in entries:
            if "U" in xy or xy in ("AA", "DD"):
                return "UNMERGED_CONFLICT"
    return None


def _current_branch_name(repo_root: Path) -> str:
    rc, out, _ = _run_git(repo_root, ["symbolic-ref", "--quiet", "--short", "HEAD"])
    if rc == 0:
        name = out.decode("utf-8", errors="replace").strip()
        if name:
            return name
    rc2, out2, _ = _run_git(repo_root, ["rev-parse", "--short", "HEAD"])
    if rc2 == 0:
        sha = out2.decode("ascii", errors="replace").strip()
        return f"(detached:{sha})"
    return "(unborn)"


def _resolve_head(repo_root: Path) -> tuple[Optional[str], Optional[str]]:
    """Return (head_commit_oid, head_tree_oid) or (None, None) on unborn repo."""
    rc, out, _ = _run_git(repo_root, ["rev-parse", "--verify", "HEAD^{commit}"])
    if rc != 0:
        return None, None
    head_oid = out.decode("ascii", errors="replace").strip()
    rc_t, out_t, _ = _run_git(repo_root, ["rev-parse", "--verify", "HEAD^{tree}"])
    head_tree = out_t.decode("ascii", errors="replace").strip() if rc_t == 0 else None
    return head_oid, head_tree


def _parse_porcelain_z_detailed(raw: bytes) -> list[tuple[str, str, Optional[str]]]:
    """Parse ``git status --porcelain=v1 -z`` into [(xy, path, orig_path), ...]."""
    tokens = raw.split(b"\0")
    entries: list[tuple[str, str, Optional[str]]] = []
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        i += 1
        if not tok or len(tok) < 4:
            continue
        xy = tok[:2].decode("ascii", errors="replace")
        path = os.fsdecode(tok[3:])
        orig_path: Optional[str] = None
        if "R" in xy or "C" in xy:
            if i < n:
                orig_path = os.fsdecode(tokens[i])
                i += 1
        entries.append((xy, path, orig_path))
    return entries


def _parse_porcelain_z(raw: bytes) -> list[tuple[str, str]]:
    """Parse ``git status --porcelain=v1 -z`` into [(xy, path), ...]."""
    return [(xy, path) for xy, path, _ in _parse_porcelain_z_detailed(raw)]


def _git_status_entries_detailed(repo_root: Path) -> list[tuple[str, str, Optional[str]]]:
    rc, out, err = _run_git(
        repo_root,
        ["-c", "core.quotepath=false", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
    )
    if rc != 0:
        raise AutosaveError(f"git status 실행 실패: {err.decode('utf-8', errors='replace').strip()}")
    return _parse_porcelain_z_detailed(out)


def _git_status_entries(repo_root: Path) -> list[tuple[str, str]]:
    return [(xy, path) for xy, path, _ in _git_status_entries_detailed(repo_root)]


def _git_config_get(repo_root: Path, key: str) -> str:
    rc, out, _ = _run_git(repo_root, ["config", "--get", key])
    if rc != 0:
        return ""
    return out.decode("utf-8", errors="replace").strip()


def _fallback_author_c_args(repo_root: Path) -> list[str]:
    args: list[str] = []
    if not _git_config_get(repo_root, "user.name"):
        args.extend(["-c", f"user.name={DEFAULT_GIT_USER_NAME}"])
    if not _git_config_get(repo_root, "user.email"):
        args.extend(["-c", f"user.email={DEFAULT_GIT_USER_EMAIL}"])
    return args


def _fallback_author_env(repo_root: Path) -> dict[str, str]:
    name = _git_config_get(repo_root, "user.name") or DEFAULT_GIT_USER_NAME
    email = _git_config_get(repo_root, "user.email") or DEFAULT_GIT_USER_EMAIL
    return {
        "GIT_AUTHOR_NAME": name,
        "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": name,
        "GIT_COMMITTER_EMAIL": email,
    }


def sanitize_slug(name: str) -> str:
    """Build a git-ref-safe slug without non-ASCII collisions."""
    raw = str(name or "repo")
    has_non_ascii = any(ord(ch) > 127 for ch in raw)
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw)
    cleaned = re.sub(r"-{2,}", "-", cleaned)
    cleaned = re.sub(r"\.{2,}", ".", cleaned)
    cleaned = cleaned.strip(".-")
    if cleaned.endswith(".lock"):
        cleaned = cleaned[:-5].rstrip(".-")
    if has_non_ascii or not cleaned:
        short_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:6]
        base = cleaned or "repo"
        return f"{base}-{short_hash}"
    return cleaned


# ── Fail-Closed Secret & Safety Scanner ───────────────────────────────────────


def _normalize_rel_posix(relpath: str) -> str:
    norm = relpath.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def check_blocked_path(relpath: str) -> Optional[str]:
    """Return block rule name if relpath matches a blocked path/directory/extension, else None."""
    norm = _normalize_rel_posix(relpath)
    parts = [p for p in PurePosixPath(norm).parts if p not in ("", ".")]
    if not parts:
        return "blocked_path:empty"
    lower_parts = [p.lower() for p in parts]

    for seg in lower_parts[:-1]:
        if seg in BLOCKED_DIR_PARTS:
            return f"blocked_dir:{seg}"

    leaf = lower_parts[-1]
    if leaf in BLOCKED_DIR_PARTS:
        return f"blocked_dir:{leaf}"
    if leaf in (".env", ".envrc") or leaf.startswith((".env.", ".env-", ".env_")):
        return "blocked_path:dotenv"
    if leaf in BLOCKED_EXACT_NAMES:
        return f"blocked_path:{leaf}"
    for suffix in BLOCKED_SUFFIXES:
        if leaf.endswith(suffix):
            return f"blocked_ext:{suffix}"
    return None


def scan_bytes_for_secrets(data: bytes) -> list[str]:
    """Return sorted list of matched secret rule names. NEVER returns secret values."""
    if not data:
        return []
    view = data
    if data[:2] in UTF16_BOMS:
        view = data + b"\n" + data.decode("utf-16", errors="ignore").encode("utf-8", errors="ignore")
    matched: list[str] = []
    for rule_name, rx in SECRET_PATTERNS:
        if rx.search(view):
            matched.append(rule_name)
    return matched


def scan_file_for_secrets(path: Path) -> list[str]:
    """Stream-scan a file up to MAX_CONTENT_SCAN_BYTES with overlap. NEVER returns secret values."""
    matched: set[str] = set()
    with path.open("rb") as fh:
        head = fh.read(2)
        if not head:
            return []
        if head in UTF16_BOMS:
            rest = fh.read(MAX_CONTENT_SCAN_BYTES - len(head))
            return scan_bytes_for_secrets(head + rest)
        carry = head
        remaining = MAX_CONTENT_SCAN_BYTES - len(head)
        while True:
            chunk = fh.read(min(SCAN_CHUNK_BYTES, remaining)) if remaining > 0 else b""
            buf = carry + chunk
            for rule_name, rx in SECRET_PATTERNS:
                if rule_name not in matched and rx.search(buf):
                    matched.add(rule_name)
            remaining -= len(chunk)
            if not chunk or remaining <= 0:
                break
            carry = buf[-SCAN_OVERLAP_BYTES:]
    return [name for name, _ in SECRET_PATTERNS if name in matched]


def _is_within_root(target: Path, root: Path) -> bool:
    try:
        return target.is_relative_to(root)
    except AttributeError:  # pragma: no cover (Python < 3.9)
        try:
            target.relative_to(root)
            return True
        except ValueError:
            return False


def _check_symlink_escape_for_working_path(repo_root: Path, relpath: str) -> tuple[bool, Optional[Path]]:
    """Return (escaped, resolved_path) if relpath or any parent symlink resolves outside repo_root."""
    root_resolved = repo_root.resolve()
    full_path = repo_root / relpath
    try:
        # Check every parent component inside repo_root
        cur = repo_root
        for part in PurePosixPath(_normalize_rel_posix(relpath)).parts:
            cur = cur / part
            if cur.is_symlink():
                resolved_cur = cur.resolve(strict=False)
                if not _is_within_root(resolved_cur, root_resolved):
                    return True, resolved_cur
        resolved = full_path.resolve(strict=False)
        if not _is_within_root(resolved, root_resolved):
            return True, resolved
        return False, resolved
    except (OSError, RuntimeError):
        return True, None


def _resolve_symlink_target_path(repo_root: Path, relpath: str, link_target: str) -> Optional[Path]:
    """Resolve a symlink target relative to relpath's parent inside repo_root."""
    link_dir = (repo_root / relpath).parent
    raw = Path(link_target)
    try:
        return raw.resolve(strict=False) if raw.is_absolute() else (link_dir / raw).resolve(strict=False)
    except (OSError, RuntimeError):
        return None


def _check_symlink_target_within_repo(repo_root: Path, relpath: str, link_target: str) -> bool:
    """Return True if a symlink at relpath pointing to link_target stays inside repo_root."""
    candidate = _resolve_symlink_target_path(repo_root, relpath, link_target)
    if candidate is None:
        return False
    return _is_within_root(candidate, repo_root.resolve())


def _scan_working_file(repo_root: Path, relpath: str) -> Optional[dict[str, Any]]:
    """Scan a single working tree file. Returns blocking record dict or None if safe."""
    path_rule = check_blocked_path(relpath)
    if path_rule is not None:
        return {"path": relpath, "reason": "blocked_path", "rules": [path_rule]}

    escaped, resolved = _check_symlink_escape_for_working_path(repo_root, relpath)
    if escaped:
        return {"path": relpath, "reason": "symlink_escape", "rules": ["symlink_escape"]}

    full_path = repo_root / relpath
    try:
        st = full_path.lstat()
    except FileNotFoundError:
        return None  # Deleted file
    except OSError:
        return {"path": relpath, "reason": "unreadable", "rules": ["unreadable"]}

    if stat.S_ISLNK(st.st_mode):
        # Symlink inside repo: also block if it points to a blocked path inside the repo
        if resolved is not None:
            try:
                target_rel = resolved.relative_to(repo_root.resolve()).as_posix()
                target_rule = check_blocked_path(target_rel)
                if target_rule is not None:
                    return {"path": relpath, "reason": "blocked_path", "rules": [target_rule]}
            except ValueError:
                return {"path": relpath, "reason": "symlink_escape", "rules": ["symlink_escape"]}
        return None

    if not stat.S_ISREG(st.st_mode):
        return {"path": relpath, "reason": "non_regular_file", "rules": ["non_regular_file"]}

    if st.st_size > MAX_FILE_BYTES:
        return {"path": relpath, "reason": "size_limit", "rules": ["size_limit"], "bytes": st.st_size}

    try:
        secret_rules = scan_file_for_secrets(full_path)
    except OSError:
        return {"path": relpath, "reason": "unreadable", "rules": ["unreadable"]}
    if secret_rules:
        return {"path": relpath, "reason": "secret_content", "rules": secret_rules}

    return None


def _get_staged_entry_info(repo_root: Path, relpath: str) -> Optional[tuple[str, str]]:
    """Return (mode, oid) for stage 0 index entry, or None if not in index."""
    rc, out, _ = _run_git(repo_root, ["ls-files", "--stage", "-z", "--", relpath])
    if rc != 0 or not out:
        return None
    for row in out.split(b"\0"):
        if not row or b"\t" not in row:
            continue
        meta, _ = row.split(b"\t", 1)
        parts = meta.split()
        if len(parts) == 3 and parts[2] == b"0":
            return parts[0].decode("ascii", errors="replace"), parts[1].decode("ascii", errors="replace")
    return None


def _scan_staged_file(repo_root: Path, relpath: str, x_status: str) -> Optional[dict[str, Any]]:
    """Scan a manually staged entry (reads index blob rather than working tree)."""
    if x_status == "D":
        return None  # Deleting a tracked file cannot introduce secrets

    path_rule = check_blocked_path(relpath)
    if path_rule is not None:
        return {"path": relpath, "reason": "blocked_path", "rules": [path_rule]}

    info = _get_staged_entry_info(repo_root, relpath)
    if info is None:
        return _scan_working_file(repo_root, relpath)
    mode, oid = info

    if mode == "160000":
        return None  # Submodule gitlink

    if mode == "120000":
        rc_l, out_l, _ = _run_git(repo_root, ["cat-file", "-p", oid])
        if rc_l != 0:
            return {"path": relpath, "reason": "unreadable", "rules": ["unreadable"]}
        link_target = out_l.decode("utf-8", errors="replace")
        resolved_target = _resolve_symlink_target_path(repo_root, relpath, link_target)
        if resolved_target is None or not _is_within_root(resolved_target, repo_root.resolve()):
            return {"path": relpath, "reason": "symlink_escape", "rules": ["symlink_escape"]}
        try:
            target_rel = resolved_target.relative_to(repo_root.resolve()).as_posix()
        except ValueError:
            return {"path": relpath, "reason": "symlink_escape", "rules": ["symlink_escape"]}
        target_rule = check_blocked_path(target_rel)
        if target_rule is not None:
            return {"path": relpath, "reason": "blocked_path", "rules": [target_rule]}
        return None

    rc_s, out_s, _ = _run_git(repo_root, ["cat-file", "-s", oid])
    if rc_s != 0:
        return {"path": relpath, "reason": "unreadable", "rules": ["unreadable"]}
    try:
        blob_size = int(out_s.decode("ascii").strip())
    except ValueError:
        return {"path": relpath, "reason": "unreadable", "rules": ["unreadable"]}

    if blob_size > MAX_FILE_BYTES:
        return {"path": relpath, "reason": "size_limit", "rules": ["size_limit"], "bytes": blob_size}

    rc_b, data, _ = _run_git(repo_root, ["cat-file", "-p", oid])
    if rc_b != 0:
        return {"path": relpath, "reason": "unreadable", "rules": ["unreadable"]}
    secret_rules = scan_bytes_for_secrets(data)
    if secret_rules:
        return {"path": relpath, "reason": "secret_content", "rules": secret_rules}

    return None


def scan_repository(repo_root: Path, git_dir: Path) -> dict[str, Any]:
    """Perform read-only dry scan of all staged, modified, and untracked files."""
    entries = _git_status_entries(repo_root)
    in_progress = _detect_in_progress_operation(git_dir, entries)

    safe_files: list[dict[str, Any]] = []
    blocked_files: list[dict[str, Any]] = []
    blocking_issues: list[dict[str, Any]] = []

    staged_count = 0
    modified_count = 0
    untracked_count = 0

    for xy, relpath in entries:
        x_ch = xy[0]
        y_ch = xy[1]
        is_staged = x_ch not in (" ", "?", "!")
        is_untracked = xy == "??"
        is_unstaged = y_ch not in (" ", "?", "!")

        if is_staged:
            staged_count += 1
        if is_untracked:
            untracked_count += 1
        elif is_unstaged:
            modified_count += 1

        # Scan staged version first if staged, then working tree version if unstaged/untracked
        issue: Optional[dict[str, Any]] = None
        if is_staged:
            issue = _scan_staged_file(repo_root, relpath, x_ch)
            if issue is not None:
                rec = {**issue, "status": xy, "staged": True}
                blocked_files.append(rec)
                blocking_issues.append(rec)
                continue

        if is_untracked or is_unstaged:
            if y_ch == "D":
                w_issue = None
            else:
                w_issue = _scan_working_file(repo_root, relpath)
            if w_issue is not None:
                rec = {**w_issue, "status": xy, "staged": is_staged}
                blocked_files.append(rec)
                if w_issue["reason"] == "secret_content" or is_staged:
                    blocking_issues.append(rec)
                continue

        safe_files.append({"path": relpath, "status": xy, "staged": is_staged})

    return {
        "repo": str(repo_root),
        "branch": _current_branch_name(repo_root),
        "in_progress_operation": in_progress,
        "staged_count": staged_count,
        "modified_count": modified_count,
        "untracked_count": untracked_count,
        "dirty_count": len(entries),
        "safe": safe_files,
        "blocked": blocked_files,
        "blocking_issues": blocking_issues,
    }


# ── Snapshot Ref Helpers ──────────────────────────────────────────────────────


def _list_autosave_refs(repo_root: Path, slug: Optional[str] = None) -> list[dict[str, Any]]:
    rc, out, _ = _run_git(
        repo_root,
        [
            "for-each-ref",
            "--sort=-committerdate",
            "--format=%(refname)%00%(objectname)%00%(tree)%00%(committerdate:iso-strict)%00%(contents:subject)",
            AUTOSAVE_REF_PREFIX,
        ],
    )
    if rc != 0:
        return []
    suffix = f"-{slug}" if slug else None
    date_pattern = re.compile(r"^\d{8}-")
    refs: list[dict[str, Any]] = []
    for line in out.decode("utf-8", errors="replace").splitlines():
        if not line:
            continue
        fields = line.split("\x00")
        if len(fields) < 5:
            continue
        refname, oid, tree_oid, date_str, subject = fields[:5]
        if not refname.startswith(AUTOSAVE_REF_PREFIX):
            continue
        tail = refname[len(AUTOSAVE_REF_PREFIX):]
        if suffix is not None:
            if not (date_pattern.match(tail) and tail.endswith(suffix) and len(tail) == 8 + len(suffix)):
                continue
        refs.append({
            "ref": refname,
            "short_ref": refname[len("refs/heads/"):],
            "sha": oid,
            "short_sha": oid[:8],
            "tree": tree_oid,
            "date": date_str,
            "subject": subject,
        })
    return refs


def _checked_out_branch_refs(repo_root: Path) -> set[str]:
    rc, out, _ = _run_git(repo_root, ["worktree", "list", "--porcelain", "-z"])
    if rc != 0:
        return set()
    checked: set[str] = set()
    for token in out.split(b"\0"):
        if token.startswith(b"branch "):
            ref = os.fsdecode(token[7:]).strip()
            if ref:
                checked.add(ref)
    return checked


def list_snapshots(repo_dir: Optional[str | Path] = None, *, limit: int = 10) -> dict[str, Any]:
    repo_root, _ = _resolve_repo_context(repo_dir)
    if limit < 1:
        limit = 1
    refs = _list_autosave_refs(repo_root)
    snapshots: list[dict[str, Any]] = []
    seen_shas: set[str] = set()

    for ref_info in refs:
        refname = ref_info["ref"]
        short_ref = ref_info["short_ref"]
        rc, out, _ = _run_git(
            repo_root,
            [
                "log",
                "--first-parent",
                f"--max-count={max(limit, 20)}",
                "--format=%H%x00%cI%x00%s",
                refname,
            ],
        )
        if rc != 0:
            if ref_info["sha"] not in seen_shas:
                seen_shas.add(ref_info["sha"])
                snapshots.append({
                    "ref": refname,
                    "short_ref": short_ref,
                    "sha": ref_info["sha"],
                    "short_sha": ref_info["short_sha"],
                    "date": ref_info["date"],
                    "subject": ref_info["subject"],
                })
            continue
        for idx, line in enumerate(out.decode("utf-8", errors="replace").splitlines()):
            parts = line.split("\x00")
            if len(parts) < 3:
                continue
            sha, date_str, subject = parts[0], parts[1], parts[2]
            if idx > 0 and not subject.startswith(AUTOSAVE_SUBJECT_PREFIX):
                break
            if sha in seen_shas:
                continue
            seen_shas.add(sha)
            snapshots.append({
                "ref": refname,
                "short_ref": short_ref,
                "sha": sha,
                "short_sha": sha[:8],
                "date": date_str,
                "subject": subject,
            })

    snapshots.sort(key=lambda item: item.get("date", ""), reverse=True)
    return {
        "ok": True,
        "repo": str(repo_root),
        "branch": _current_branch_name(repo_root),
        "total_refs": len(refs),
        "refs": refs,
        "snapshots": snapshots[:limit],
    }


# ── Core Operations ───────────────────────────────────────────────────────────


def cmd_check(repo_dir: Optional[str | Path] = None) -> dict[str, Any]:
    repo_root, git_dir = _resolve_repo_context(repo_dir)
    scan = scan_repository(repo_root, git_dir)
    has_blocking = bool(scan["blocking_issues"]) or bool(scan["in_progress_operation"])
    return {
        "ok": not has_blocking,
        **scan,
    }


def cmd_commit(
    repo_dir: Optional[str | Path] = None,
    *,
    message: Optional[str] = None,
    stage_all: bool = False,
    dry_run: bool = False,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Create a safe local commit on current branch. NEVER runs git push."""
    repo_root, git_dir = _resolve_repo_context(repo_dir)
    detailed_entries = _git_status_entries_detailed(repo_root)
    entries = [(xy, rel) for xy, rel, _ in detailed_entries]
    in_progress = _detect_in_progress_operation(git_dir, entries)
    if in_progress:
        raise AutosaveBlockedError(
            f"진행 중인 Git 작업({in_progress})이 있어 커밋을 중단합니다. 충돌·리베이스를 먼저 마무리해 주세요.",
            {"ok": False, "repo": str(repo_root), "reason": "git_operation_in_progress", "operation": in_progress},
        )

    staged_entries = [(xy, p) for xy, p in entries if xy[0] not in (" ", "?", "!")]
    unstaged_entries = [(xy, p) for xy, p in entries if xy == "??" or xy[1] not in (" ", "?", "!")]

    mode = "staged" if (staged_entries and not stage_all) else "all"

    blocked_fatal: list[dict[str, Any]] = []
    excluded_auto: list[dict[str, Any]] = []
    safe_staged_paths: list[str] = []
    safe_to_stage_paths: list[str] = []
    safe_to_delete_paths: list[str] = []

    # 1. Always fail-closed on any manually staged file that fails ANY check
    for xy, relpath in staged_entries:
        issue = _scan_staged_file(repo_root, relpath, xy[0])
        if issue is not None:
            blocked_fatal.append({**issue, "status": xy, "staged": True})
        else:
            safe_staged_paths.append(relpath)

    # 2. If collecting unstaged/untracked files (--all or nothing staged)
    if mode == "all":
        for xy, relpath in unstaged_entries:
            if xy[1] == "D":
                safe_to_delete_paths.append(relpath)
                continue
            issue = _scan_working_file(repo_root, relpath)
            if issue is not None:
                if issue["reason"] == "secret_content":
                    blocked_fatal.append({**issue, "status": xy, "staged": False})
                else:
                    excluded_auto.append({**issue, "status": xy, "staged": False})
            else:
                safe_to_stage_paths.append(relpath)

    if blocked_fatal:
        summary_lines = [
            f"{item['path']} ({', '.join(item.get('rules') or [item['reason']])})"
            for item in blocked_fatal
        ]
        raise AutosaveBlockedError(
            "민감 정보 또는 차단 파일이 감지되어 커밋을 중단했습니다(변경 없음): " + "; ".join(summary_lines),
            {
                "ok": False,
                "committed": False,
                "repo": str(repo_root),
                "mode": mode,
                "reason": "blocked_by_safety_scan",
                "blocked": blocked_fatal,
                "excluded": excluded_auto,
            },
        )

    all_candidate_files = list(dict.fromkeys(safe_staged_paths + safe_to_stage_paths + safe_to_delete_paths))
    if not all_candidate_files:
        return {
            "ok": True,
            "committed": False,
            "dry_run": dry_run,
            "repo": str(repo_root),
            "branch": _current_branch_name(repo_root),
            "mode": mode,
            "reason": "nothing_to_commit",
            "files": [],
            "excluded": excluded_auto,
        }

    kst_now = _local_kst(now)
    commit_msg = (message or "").strip() or (
        f"chore(autosave): 변경 {len(all_candidate_files)}개 파일 저장 ({kst_now.strftime('%Y-%m-%d %H:%M')})"
    )

    if dry_run:
        return {
            "ok": True,
            "committed": False,
            "dry_run": True,
            "repo": str(repo_root),
            "branch": _current_branch_name(repo_root),
            "mode": mode,
            "message": commit_msg,
            "files": all_candidate_files,
            "excluded": excluded_auto,
        }

    # Stage safe unstaged/untracked files when in "all" mode
    if mode == "all":
        to_add = list(dict.fromkeys(safe_to_stage_paths + safe_to_delete_paths))
        chunk_size = 100
        for idx in range(0, len(to_add), chunk_size):
            chunk = to_add[idx : idx + chunk_size]
            rc_add, _, err_add = _run_git(repo_root, ["add", "--", *chunk])
            if rc_add != 0:
                raise AutosaveError(
                    f"파일 스테이징 실패: {err_add.decode('utf-8', errors='replace').strip()}"
                )

    # Guard against empty staged diff (e.g., AD: staged new file then deleted from working tree)
    head_oid, _ = _resolve_head(repo_root)
    if head_oid is not None:
        rc_diff, _, _ = _run_git(repo_root, ["diff", "--cached", "--quiet"])
        has_staged_changes = rc_diff != 0
    else:
        rc_ls, out_ls, _ = _run_git(repo_root, ["ls-files", "--cached", "-z"])
        has_staged_changes = rc_ls == 0 and bool(out_ls.strip(b"\0"))
    if not has_staged_changes:
        return {
            "ok": True,
            "committed": False,
            "dry_run": False,
            "repo": str(repo_root),
            "branch": _current_branch_name(repo_root),
            "mode": mode,
            "reason": "nothing_to_commit",
            "files": [],
            "excluded": excluded_auto,
        }

    author_args = _fallback_author_c_args(repo_root)
    rc_commit, out_commit, err_commit = _run_git(
        repo_root,
        [*author_args, "commit", "-m", commit_msg],
    )
    if rc_commit != 0:
        detail = (err_commit or out_commit).decode("utf-8", errors="replace").strip()
        raise AutosaveError(f"로컬 커밋 실패: {detail}")

    rc_sha, out_sha, _ = _run_git(repo_root, ["rev-parse", "HEAD"])
    sha = out_sha.decode("ascii", errors="replace").strip() if rc_sha == 0 else ""

    return {
        "ok": True,
        "committed": True,
        "dry_run": False,
        "repo": str(repo_root),
        "branch": _current_branch_name(repo_root),
        "mode": mode,
        "sha": sha,
        "short_sha": sha[:8],
        "message": commit_msg,
        "files": all_candidate_files,
        "excluded": excluded_auto,
    }


def _mode_for_working_file(path: Path, st: os.stat_result) -> str:
    if stat.S_ISLNK(st.st_mode):
        return "120000"
    if os.name != "nt" and (st.st_mode & 0o111):
        return "100755"
    return "100644"


def _prune_old_snapshot_refs(repo_root: Path, slug: str, max_refs: int) -> list[str]:
    if max_refs < 1:
        max_refs = 1
    refs = _list_autosave_refs(repo_root, slug=slug)
    # Sort lexicographically by refname (YYYYMMDD-slug ascending -> oldest first)
    ordered = sorted(refs, key=lambda r: r["ref"])
    if len(ordered) <= max_refs:
        return []
    checked_out = _checked_out_branch_refs(repo_root)
    expired = ordered[:-max_refs]
    pruned: list[str] = []
    for item in expired:
        old_ref = item["ref"]
        if not old_ref.startswith(AUTOSAVE_REF_PREFIX) or old_ref in checked_out:
            continue
        rc, _, _ = _run_git(repo_root, ["update-ref", "--no-deref", "-d", old_ref, item["sha"]])
        if rc == 0:
            pruned.append(old_ref)
    return pruned


def cmd_snapshot(
    repo_dir: Optional[str | Path] = None,
    *,
    if_changed: bool = False,
    max_refs: int = DEFAULT_MAX_REFS,
    dry_run: bool = False,
    label: str = "shadow snapshot",
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Create a 100% non-intrusive shadow snapshot using a temporary GIT_INDEX_FILE.

    NEVER modifies the user's real .git/index, working tree, or checked-out HEAD.
    NEVER runs git push.
    """
    repo_root, git_dir = _resolve_repo_context(repo_dir)
    detailed_entries = _git_status_entries_detailed(repo_root)
    entries = [(xy, rel) for xy, rel, _ in detailed_entries]
    in_progress = _detect_in_progress_operation(git_dir, entries)
    if in_progress:
        raise AutosaveBlockedError(
            f"진행 중인 Git 작업({in_progress})이 있어 스냅샷을 건너뜁니다.",
            {
                "ok": False,
                "created": False,
                "skipped": True,
                "repo": str(repo_root),
                "reason": "git_operation_in_progress",
                "operation": in_progress,
            },
        )

    head_oid, head_tree = _resolve_head(repo_root)
    slug = sanitize_slug(repo_root.name)
    kst_now = _local_kst(now)
    today_ymd = kst_now.strftime("%Y%m%d")
    target_ref = f"{AUTOSAVE_REF_PREFIX}{today_ymd}-{slug}"

    # Verify ref format
    rc_fmt, _, _ = _run_git(repo_root, ["check-ref-format", target_ref])
    if rc_fmt != 0:
        raise AutosaveError(f"스냅샷 ref 이름이 올바르지 않습니다: {target_ref}")

    # Never update a ref that is currently checked out
    if target_ref in _checked_out_branch_refs(repo_root):
        raise AutosaveBlockedError(
            f"스냅샷 브랜치({target_ref})가 현재 체크아웃되어 있어 스냅샷을 건너뜁니다.",
            {
                "ok": False,
                "created": False,
                "skipped": True,
                "repo": str(repo_root),
                "reason": "autosave_ref_checked_out",
                "ref": target_ref,
            },
        )

    # Identify submodules in HEAD so we never try to hash directories as blobs
    submodules: set[str] = set()
    if head_oid:
        rc_ls, out_ls, _ = _run_git(repo_root, ["ls-tree", "-r", "-z", head_oid])
        if rc_ls == 0:
            for row in out_ls.split(b"\0"):
                if not row or b"\t" not in row:
                    continue
                meta, raw_p = row.split(b"\t", 1)
                if meta.startswith(b"160000 "):
                    submodules.add(os.fsdecode(raw_p))

    # Classify working tree deltas (including staged rename sources so old paths are removed)
    included_paths: list[str] = []
    deleted_paths: list[str] = []
    skipped_files: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    deleted_seen: set[str] = set()

    for xy, relpath, orig_path in detailed_entries:
        if "R" in xy and orig_path and orig_path not in submodules:
            orig_full = repo_root / orig_path
            if not orig_full.exists() and not orig_full.is_symlink() and orig_path not in deleted_seen:
                deleted_paths.append(orig_path)
                deleted_seen.add(orig_path)

        if relpath in seen_paths or relpath in submodules:
            continue
        seen_paths.add(relpath)

        full_path = repo_root / relpath
        if not full_path.exists() and not full_path.is_symlink():
            if relpath not in deleted_seen:
                deleted_paths.append(relpath)
                deleted_seen.add(relpath)
            continue

        issue = _scan_working_file(repo_root, relpath)
        if issue is not None:
            skipped_files.append({**issue, "status": xy})
            continue

        included_paths.append(relpath)

    existing_refs = _list_autosave_refs(repo_root, slug=slug)
    latest_ref_info = max(existing_refs, key=lambda r: r["ref"]) if existing_refs else None

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "created": False,
            "skipped_unchanged": False,
            "repo": str(repo_root),
            "branch": _current_branch_name(repo_root),
            "ref": target_ref,
            "included": included_paths,
            "deleted": deleted_paths,
            "skipped": skipped_files,
        }

    with tempfile.TemporaryDirectory(prefix="ilson-autosave-idx-") as tmp:
        tmp_index = str(Path(tmp) / "index")
        idx_env = {
            "GIT_INDEX_FILE": tmp_index,
            "GIT_LITERAL_PATHSPECS": "1",
            **_fallback_author_env(repo_root),
        }

        # 1. Seed temporary index from HEAD (or empty on unborn repo)
        read_arg = head_oid if head_oid else "--empty"
        rc_rt, _, err_rt = _run_git(repo_root, ["read-tree", read_arg], env=idx_env)
        if rc_rt != 0:
            raise AutosaveError(f"임시 인덱스 초기화 실패: {err_rt.decode('utf-8', errors='replace').strip()}")

        # 2. Remove deleted tracked files from temp index
        if deleted_paths:
            rm_input = b"".join(os.fsencode(p) + b"\0" for p in deleted_paths)
            rc_rm, _, err_rm = _run_git(
                repo_root,
                ["update-index", "--force-remove", "-z", "--stdin"],
                env=idx_env,
                input_bytes=rm_input,
            )
            if rc_rm != 0:
                raise AutosaveError(
                    f"임시 인덱스 삭제 반영 실패: {err_rm.decode('utf-8', errors='replace').strip()}"
                )

        # 3. Hash and add ONLY safe working tree files into temp index (without touching live .git/index)
        index_records: list[bytes] = []
        for relpath in included_paths:
            full_path = repo_root / relpath
            try:
                st = full_path.lstat()
            except OSError:
                continue
            mode = _mode_for_working_file(full_path, st)
            if mode == "120000":
                link_data = os.fsencode(os.readlink(full_path))
                rc_ho, out_ho, err_ho = _run_git(
                    repo_root,
                    ["hash-object", "-w", "--stdin"],
                    env=idx_env,
                    input_bytes=link_data,
                )
            else:
                rc_ho, out_ho, err_ho = _run_git(
                    repo_root,
                    ["hash-object", "-w", "--no-filters", "--", relpath],
                    env=idx_env,
                )
            if rc_ho != 0:
                raise AutosaveError(
                    f"스냅샷 오브젝트 저장 실패 ({relpath}): {err_ho.decode('utf-8', errors='replace').strip()}"
                )
            blob_oid = out_ho.decode("ascii", errors="replace").strip()
            index_records.append(f"{mode} {blob_oid}\t".encode("ascii") + os.fsencode(relpath) + b"\0")

        if index_records:
            rc_ui, _, err_ui = _run_git(
                repo_root,
                ["update-index", "-z", "--index-info"],
                env=idx_env,
                input_bytes=b"".join(index_records),
            )
            if rc_ui != 0:
                raise AutosaveError(
                    f"임시 인덱스 갱신 실패: {err_ui.decode('utf-8', errors='replace').strip()}"
                )

        # 4. Write tree from temp index
        rc_wt, out_wt, err_wt = _run_git(repo_root, ["write-tree"], env=idx_env)
        if rc_wt != 0:
            raise AutosaveError(f"스냅샷 트리 생성 실패: {err_wt.decode('utf-8', errors='replace').strip()}")
        tree_oid = out_wt.decode("ascii", errors="replace").strip()

        # Check empty unborn tree
        if head_oid is None:
            rc_ls_idx, out_ls_idx, _ = _run_git(repo_root, ["ls-files", "-z"], env=idx_env)
            if rc_ls_idx == 0 and not out_ls_idx.strip(b"\0"):
                return {
                    "ok": True,
                    "created": False,
                    "skipped_unchanged": True,
                    "reason": "no_eligible_files",
                    "repo": str(repo_root),
                    "branch": _current_branch_name(repo_root),
                    "tree": tree_oid,
                    "included": [],
                    "deleted": deleted_paths,
                    "skipped": skipped_files,
                }

        # 5. Deduplicate when --if-changed is requested
        if if_changed:
            if latest_ref_info is not None and latest_ref_info["tree"] == tree_oid:
                return {
                    "ok": True,
                    "created": False,
                    "skipped_unchanged": True,
                    "reason": "unchanged_since_last_snapshot",
                    "repo": str(repo_root),
                    "branch": _current_branch_name(repo_root),
                    "ref": latest_ref_info["ref"],
                    "sha": latest_ref_info["sha"],
                    "tree": tree_oid,
                    "included": included_paths,
                    "deleted": deleted_paths,
                    "skipped": skipped_files,
                }
            if latest_ref_info is None and head_tree is not None and tree_oid == head_tree:
                return {
                    "ok": True,
                    "created": False,
                    "skipped_unchanged": True,
                    "reason": "unchanged_from_head",
                    "repo": str(repo_root),
                    "branch": _current_branch_name(repo_root),
                    "tree": tree_oid,
                    "included": included_paths,
                    "deleted": deleted_paths,
                    "skipped": skipped_files,
                }

        # 6. Determine parent commit (previous autosave ref if present, else HEAD)
        parent: Optional[str] = head_oid
        if latest_ref_info is not None:
            prev_sha = latest_ref_info["sha"]
            if head_oid is None:
                parent = prev_sha
            else:
                rc_anc, _, _ = _run_git(repo_root, ["merge-base", "--is-ancestor", head_oid, prev_sha])
                if rc_anc == 0:
                    parent = prev_sha
                elif latest_ref_info["ref"] == target_ref:
                    parent = prev_sha

        commit_msg = (
            f"{AUTOSAVE_SUBJECT_PREFIX} {label} "
            f"({len(included_paths)}개 포함, {len(skipped_files)}개 제외, {kst_now.strftime('%Y-%m-%d %H:%M')})"
        )
        ct_args = ["commit-tree", tree_oid]
        if parent:
            ct_args.extend(["-p", parent])
        ct_args.extend(["-m", commit_msg])
        rc_ct, out_ct, err_ct = _run_git(repo_root, ct_args, env=idx_env)
        if rc_ct != 0:
            raise AutosaveError(f"스냅샷 커밋 생성 실패: {err_ct.decode('utf-8', errors='replace').strip()}")
        commit_oid = out_ct.decode("ascii", errors="replace").strip()

        # 7. Update ONLY refs/heads/wip/auto-save/<YYYYMMDD>-<slug>
        rc_ur, _, err_ur = _run_git(repo_root, ["update-ref", "--no-deref", target_ref, commit_oid])
        if rc_ur != 0:
            raise AutosaveError(f"스냅샷 ref 갱신 실패: {err_ur.decode('utf-8', errors='replace').strip()}")

        # 8. Prune oldest refs beyond max_refs
        pruned = _prune_old_snapshot_refs(repo_root, slug, max_refs)

    return {
        "ok": True,
        "dry_run": False,
        "created": True,
        "skipped_unchanged": False,
        "repo": str(repo_root),
        "branch": _current_branch_name(repo_root),
        "ref": target_ref,
        "short_ref": target_ref[len("refs/heads/"):],
        "sha": commit_oid,
        "short_sha": commit_oid[:8],
        "tree": tree_oid,
        "parent": parent,
        "message": commit_msg,
        "included": included_paths,
        "deleted": deleted_paths,
        "skipped": skipped_files,
        "pruned": pruned,
    }


def _validate_restore_relpath(
    repo_root: Path,
    relpath: str,
    *,
    git_dir: Optional[Path] = None,
) -> str:
    """Validate restore path: reject empty, absolute, traversal, .git, and ANY parent/target symlink."""
    if not isinstance(relpath, str) or not relpath.strip() or "\x00" in relpath:
        raise AutosaveBlockedError("복구할 파일 경로가 비어 있거나 올바르지 않습니다.")
    raw = relpath.strip()
    if raw.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", raw):
        raise AutosaveBlockedError(f"절대 경로는 복구 대상으로 허용하지 않습니다: {relpath}")
    norm = raw.replace("\\", "/")
    parts = norm.split("/")
    if any(part in ("..", "") for part in parts):
        raise AutosaveBlockedError(f"상위 경로 이동(..)은 허용하지 않습니다: {relpath}")
    if any(part.lower() == ".git" for part in parts):
        raise AutosaveBlockedError(f".git 메타데이터 경로는 복구 대상으로 허용하지 않습니다: {relpath}")

    # Reject ANY symlink/reparse point in parent directories OR target file (even if pointing inside repo!)
    cur = repo_root
    for part in parts[:-1]:
        cur = cur / part
        if _is_link_or_reparse(cur):
            raise AutosaveBlockedError(f"심볼릭 링크 디렉터리 아래로는 복구할 수 없습니다: {relpath}")
    dest = cur / parts[-1]
    if _is_link_or_reparse(dest):
        raise AutosaveBlockedError(f"심볼릭 링크 파일은 복구 대상으로 덮어쓸 수 없습니다: {relpath}")

    root_resolved = repo_root.resolve()
    try:
        dest_resolved = dest.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise AutosaveBlockedError(f"복구 경로를 확인할 수 없습니다: {relpath}") from exc
    if not _is_within_root(dest_resolved, root_resolved):
        raise AutosaveBlockedError(f"저장소 바깥 경로는 복구할 수 없습니다: {relpath}")
    if git_dir is not None:
        git_resolved = git_dir.resolve()
        if dest_resolved == git_resolved or _is_within_root(dest_resolved, git_resolved):
            raise AutosaveBlockedError(f".git 메타데이터 경로는 복구할 수 없습니다: {relpath}")
    return norm


def _tree_entries(repo_root: Path, commit_oid: str, file_filter: Optional[str] = None) -> list[tuple[str, str, str]]:
    """Return list of (mode, blob_oid, relpath) from commit tree."""
    args = ["ls-tree", "-r", "--full-tree", "-z", commit_oid]
    if file_filter is not None:
        args.extend(["--", file_filter])
    rc, out, err = _run_git(repo_root, args)
    if rc != 0:
        raise AutosaveError(f"스냅샷 트리 조회 실패: {err.decode('utf-8', errors='replace').strip()}")
    rows: list[tuple[str, str, str]] = []
    for row in out.split(b"\0"):
        if not row or b"\t" not in row:
            continue
        meta, raw_path = row.split(b"\t", 1)
        parts = meta.split()
        if len(parts) != 3:
            continue
        mode, kind, oid = parts[0].decode("ascii"), parts[1].decode("ascii"), parts[2].decode("ascii")
        if kind != "blob":
            continue
        rows.append((mode, oid, os.fsdecode(raw_path)))
    return rows


def _atomic_write_bytes(dest: Path, data: bytes, *, executable: bool = False) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = f".{dest.name}.{os.getpid()}.{secrets.token_hex(6)}.restore.tmp"
    tmp_path = dest.parent / tmp_name
    mode = 0o755 if executable else 0o644
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_BINARY, mode)
    try:
        if os.name != "nt" and hasattr(os, "fchmod"):
            os.fchmod(fd, mode)
        view = memoryview(data)
        written = 0
        while written < len(data):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short write")
            written += n
        os.fsync(fd)
    except Exception:
        try:
            os.close(fd)
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise
    os.close(fd)
    try:
        os.replace(str(tmp_path), str(dest))
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def cmd_restore(
    ref_or_sha: str,
    *,
    repo_dir: Optional[str | Path] = None,
    file_path: Optional[str] = None,
    apply_restore: bool = False,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Preview (default dry-run) or apply safe working-tree restore from a snapshot ref/SHA."""
    repo_root, git_dir = _resolve_repo_context(repo_dir)
    if not ref_or_sha or ref_or_sha.startswith("-"):
        raise AutosaveBlockedError(f"올바르지 않은 스냅샷 참조입니다: {ref_or_sha}")

    entries = _git_status_entries(repo_root)
    in_progress = _detect_in_progress_operation(git_dir, entries)
    if in_progress:
        raise AutosaveBlockedError(
            f"진행 중인 Git 작업({in_progress})이 있어 복구를 중단합니다.",
            {"ok": False, "repo": str(repo_root), "reason": "git_operation_in_progress", "operation": in_progress},
        )

    rc_v, out_v, err_v = _run_git(repo_root, ["rev-parse", "--verify", f"{ref_or_sha}^{{commit}}"])
    if rc_v != 0:
        raise AutosaveError(
            f"스냅샷 커밋을 찾을 수 없습니다: {ref_or_sha} ({err_v.decode('utf-8', errors='replace').strip()})"
        )
    commit_oid = out_v.decode("ascii", errors="replace").strip()

    validated_file: Optional[str] = None
    if file_path is not None:
        validated_file = _validate_restore_relpath(repo_root, file_path, git_dir=git_dir)

    tree_files = _tree_entries(repo_root, commit_oid, file_filter=validated_file)
    if validated_file is not None and not tree_files:
        raise AutosaveError(f"스냅샷({ref_or_sha})에 해당 파일이 없습니다: {validated_file}")

    # Validate every destination path & compute change preview
    changes: list[dict[str, Any]] = []
    diffs: dict[str, str] = {}
    restore_plan: list[tuple[str, str, str, bytes]] = []

    for mode, blob_oid, relpath in tree_files:
        safe_rel = _validate_restore_relpath(repo_root, relpath, git_dir=git_dir)
        rc_b, target_bytes, err_b = _run_git(repo_root, ["cat-file", "-p", blob_oid])
        if rc_b != 0:
            raise AutosaveError(
                f"스냅샷 파일 읽기 실패 ({safe_rel}): {err_b.decode('utf-8', errors='replace').strip()}"
            )
        if mode == "120000":
            link_target = target_bytes.decode("utf-8", errors="replace")
            if not _check_symlink_target_within_repo(repo_root, safe_rel, link_target):
                raise AutosaveBlockedError(f"저장소 바깥을 가리키는 심볼릭 링크는 복구할 수 없습니다: {safe_rel}")

        dest = repo_root / safe_rel
        if dest.is_symlink():
            try:
                current_bytes: Optional[bytes] = os.fsencode(os.readlink(dest))
            except OSError:
                current_bytes = None
        elif dest.is_file():
            try:
                current_bytes = dest.read_bytes()
            except OSError:
                current_bytes = None
        else:
            current_bytes = None

        if current_bytes is None:
            action = "create"
        elif current_bytes == target_bytes:
            action = "unchanged"
        else:
            action = "modify"

        changes.append({"path": safe_rel, "action": action, "mode": mode})
        if action != "unchanged":
            restore_plan.append((mode, blob_oid, safe_rel, target_bytes))
            if (
                validated_file is not None
                and mode != "120000"
                and len(target_bytes) <= MAX_DIFF_BYTES
                and (current_bytes is None or len(current_bytes) <= MAX_DIFF_BYTES)
                and b"\x00" not in target_bytes
                and (current_bytes is None or b"\x00" not in current_bytes)
            ):
                cur_lines = (current_bytes or b"").decode("utf-8", errors="replace").splitlines(keepends=True)
                tgt_lines = target_bytes.decode("utf-8", errors="replace").splitlines(keepends=True)
                diff_text = "".join(
                    difflib.unified_diff(
                        cur_lines,
                        tgt_lines,
                        fromfile=f"working/{safe_rel}",
                        tofile=f"snapshot/{safe_rel}",
                    )
                )
                diffs[safe_rel] = diff_text

    if not apply_restore:
        return {
            "ok": True,
            "applied": False,
            "dry_run": True,
            "repo": str(repo_root),
            "target": ref_or_sha,
            "commit": commit_oid,
            "short_sha": commit_oid[:8],
            "file": validated_file,
            "files": changes,
            "would_change_count": len(restore_plan),
            "diffs": diffs,
        }

    # --apply: ALWAYS create a pre-restore safety snapshot first!
    pre_snap = cmd_snapshot(
        repo_root,
        if_changed=False,
        dry_run=False,
        label="pre-restore safety snapshot",
        now=now,
    )

    restored_paths: list[str] = []
    for mode, _, safe_rel, target_bytes in restore_plan:
        _validate_restore_relpath(repo_root, safe_rel, git_dir=git_dir)
        dest = repo_root / safe_rel
        if dest.is_dir() and not dest.is_symlink():
            raise AutosaveError(f"복구 대상 경로가 이미 디렉터리여서 덮어쓸 수 없습니다: {safe_rel}")
        # Ensure no parent component is an existing regular file
        cur_parent = repo_root
        for seg in safe_rel.split("/")[:-1]:
            cur_parent = cur_parent / seg
            if cur_parent.exists() and not cur_parent.is_dir():
                raise AutosaveError(f"복구 상위 경로가 디렉터리가 아닙니다: {safe_rel}")
        try:
            if mode == "120000":
                dest.parent.mkdir(parents=True, exist_ok=True)
                if dest.exists() or dest.is_symlink():
                    raise AutosaveBlockedError(f"심볼릭 링크 경로 충돌로 복구를 중단합니다: {safe_rel}")
                os.symlink(target_bytes.decode("utf-8", errors="surrogateescape"), dest)
            else:
                _atomic_write_bytes(dest, target_bytes, executable=(mode == "100755"))
        except AutosaveError:
            raise
        except OSError as exc:
            raise AutosaveError(f"파일 복구 중 오류가 발생했습니다 ({safe_rel}): {exc}") from exc
        restored_paths.append(safe_rel)

    return {
        "ok": True,
        "applied": True,
        "dry_run": False,
        "repo": str(repo_root),
        "target": ref_or_sha,
        "commit": commit_oid,
        "short_sha": commit_oid[:8],
        "file": validated_file,
        "files": changes,
        "restored": restored_paths,
        "pre_restore_snapshot": {
            "ref": pre_snap.get("ref"),
            "sha": pre_snap.get("sha"),
            "created": pre_snap.get("created", False),
        },
    }


# ── Cross-Platform OS Scheduler (launchd + Windows Task Scheduler) ────────────


def _parse_every_minutes(raw: Any) -> int:
    try:
        mins = int(raw)
    except (TypeError, ValueError) as exc:
        raise AutosaveError(f"자동 백업 주기(--every)는 숫자(분)여야 합니다: {raw}") from exc
    if not (MIN_EVERY_MINUTES <= mins <= MAX_EVERY_MINUTES):
        raise AutosaveError(
            f"자동 백업 주기는 {MIN_EVERY_MINUTES}분~{MAX_EVERY_MINUTES}분 사이여야 합니다 (입력: {mins}분)."
        )
    return mins


def _resolve_platform(platform_name: Optional[str]) -> str:
    if platform_name:
        return str(platform_name).strip().lower()
    if os.name == "nt":
        return "windows"
    if sys.platform == "darwin":
        return "darwin"
    return sys.platform


def _default_command_runner(cmd: list[str]) -> tuple[int, str, str]:
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        check=False,
    )
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _build_windows_task_ps(*, task_name: str, exe: str, arguments: str, every_minutes: int) -> str:
    def _ps_quote(s: str) -> str:
        return "'" + s.replace("'", "''") + "'"

    return (
        "$ErrorActionPreference = 'Stop'; "
        f"$a = New-ScheduledTaskAction -Execute {_ps_quote(exe)} -Argument {_ps_quote(arguments)}; "
        "$t = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) "
        f"-RepetitionInterval (New-TimeSpan -Minutes {int(every_minutes)}); "
        "$s = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries; "
        f"Register-ScheduledTask -TaskName {_ps_quote(task_name)} -Action $a -Trigger $t -Settings $s -Force | Out-Null"
    )


def _install_os_scheduler(
    home_path: Path,
    *,
    every_minutes: int,
    plat: str,
    launch_agents_dir: Optional[Path | str] = None,
    python_exe: Optional[str] = None,
    script_path: Optional[Path | str] = None,
    command_runner: Optional[CommandRunner] = None,
) -> str:
    runner = command_runner or _default_command_runner
    script = str(Path(script_path).resolve() if script_path else Path(__file__).resolve())

    if plat == "darwin":
        agents_dir = (
            Path(launch_agents_dir).expanduser()
            if launch_agents_dir is not None
            else Path(os.environ.get("ILSON_LAUNCH_AGENTS_DIR") or (Path.home() / "Library" / "LaunchAgents"))
        )
        plist_path = agents_dir / f"{MAC_SCHEDULE_LABEL}.plist"
        uid = str(os.getuid()) if hasattr(os, "getuid") else "501"
        domain = f"gui/{uid}"
        exe = str(python_exe or sys.executable)

        log_dir = home_path / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        if _is_link_or_reparse(agents_dir):
            raise AutosaveError(f"보안 오류: LaunchAgents 경로가 심볼릭 링크입니다 ({agents_dir})")
        agents_dir.mkdir(parents=True, exist_ok=True)
        if _is_link_or_reparse(plist_path):
            raise AutosaveError(f"보안 오류: 예약 plist 파일이 심볼릭 링크입니다 ({plist_path})")
        log_file = str(log_dir / "autosave.log")

        plist_obj: dict[str, Any] = {
            "Label": MAC_SCHEDULE_LABEL,
            "ProgramArguments": [
                exe,
                "-X",
                "utf8",
                script,
                "--home",
                str(home_path),
                "run-scheduled",
            ],
            "StartInterval": int(every_minutes) * 60,
            "RunAtLoad": False,
            "LowPriorityIO": True,
            "Nice": 15,
            "StandardOutPath": log_file,
            "StandardErrorPath": log_file,
        }
        plist_bytes = plistlib.dumps(plist_obj, fmt=plistlib.FMT_XML, sort_keys=True)
        if _is_link_or_reparse(plist_path):
            raise AutosaveError(f"보안 오류: 예약 plist 파일이 심볼릭 링크입니다 ({plist_path})")
        _atomic_write_bytes(plist_path, plist_bytes, executable=False)

        runner(["launchctl", "bootout", f"{domain}/{MAC_SCHEDULE_LABEL}"])
        rc, _, err = runner(["launchctl", "bootstrap", domain, str(plist_path)])
        if rc != 0:
            rc2, _, err2 = runner(["launchctl", "load", "-w", str(plist_path)])
            if rc2 != 0:
                raise AutosaveError(
                    f"macOS launchd 예약 등록에 실패했습니다: {(err or err2).strip()[:160]}"
                )
        return str(plist_path)

    if plat == "windows":
        exe = str(python_exe or sys.executable)
        if not python_exe:
            pyw = Path(exe).with_name("pythonw.exe")
            if pyw.is_file():
                exe = str(pyw)
        arg_str = f'-X utf8 "{script}" --home "{home_path}" run-scheduled'
        ps_code = _build_windows_task_ps(
            task_name=WIN_SCHEDULE_TASK,
            exe=exe,
            arguments=arg_str,
            every_minutes=every_minutes,
        )
        encoded = base64.b64encode(ps_code.encode("utf-16-le")).decode("ascii")
        rc, _, err = runner([
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-EncodedCommand",
            encoded,
        ])
        if rc != 0:
            tr_cmd = f'"{exe}" {arg_str}'
            if int(every_minutes) == 1440:
                fb_cmd = [
                    "schtasks",
                    "/Create",
                    "/F",
                    "/SC",
                    "DAILY",
                    "/MO",
                    "1",
                    "/TN",
                    WIN_SCHEDULE_TASK,
                    "/TR",
                    tr_cmd,
                ]
            else:
                fb_cmd = [
                    "schtasks",
                    "/Create",
                    "/F",
                    "/SC",
                    "MINUTE",
                    "/MO",
                    str(int(every_minutes)),
                    "/TN",
                    WIN_SCHEDULE_TASK,
                    "/TR",
                    tr_cmd,
                ]
            rc2, _, err2 = runner(fb_cmd)
            if rc2 != 0:
                raise AutosaveError(
                    f"Windows 작업 스케줄러 등록에 실패했습니다: {(err or err2).strip()[:160]}"
                )
        return WIN_SCHEDULE_TASK

    raise AutosaveError(f"자동 백업 예약은 macOS와 Windows만 지원합니다 (현재: {plat}).")


def _remove_os_scheduler(
    *,
    plat: str,
    launch_agents_dir: Optional[Path | str] = None,
    command_runner: Optional[CommandRunner] = None,
) -> str:
    runner = command_runner or _default_command_runner

    if plat == "darwin":
        agents_dir = (
            Path(launch_agents_dir).expanduser()
            if launch_agents_dir is not None
            else Path(os.environ.get("ILSON_LAUNCH_AGENTS_DIR") or (Path.home() / "Library" / "LaunchAgents"))
        )
        plist_path = agents_dir / f"{MAC_SCHEDULE_LABEL}.plist"
        uid = str(os.getuid()) if hasattr(os, "getuid") else "501"
        domain = f"gui/{uid}"
        runner(["launchctl", "bootout", f"{domain}/{MAC_SCHEDULE_LABEL}"])
        try:
            if plist_path.exists():
                plist_path.unlink()
        except OSError as exc:
            raise AutosaveError(f"예약 파일 삭제 실패: {exc}") from exc
        return str(plist_path)

    if plat == "windows":
        runner(["schtasks", "/Delete", "/TN", WIN_SCHEDULE_TASK, "/F"])
        return WIN_SCHEDULE_TASK

    return ""


def _inspect_scheduler_state(
    home_path: Path,
    *,
    platform_name: Optional[str] = None,
    launch_agents_dir: Optional[Path | str] = None,
    command_runner: Optional[CommandRunner] = None,
) -> dict[str, Any]:
    plat = _resolve_platform(platform_name)
    state_path = _repos_state_path(home_path)
    saved = _read_private_json(state_path, default={})
    if not isinstance(saved, dict):
        saved = {}
    repos = [str(r) for r in saved.get("repos", []) if isinstance(r, str) and r.strip()]
    every_minutes = saved.get("every_minutes")

    if plat == "darwin":
        agents_dir = (
            Path(launch_agents_dir).expanduser()
            if launch_agents_dir is not None
            else Path(os.environ.get("ILSON_LAUNCH_AGENTS_DIR") or (Path.home() / "Library" / "LaunchAgents"))
        )
        plist_path = agents_dir / f"{MAC_SCHEDULE_LABEL}.plist"
        enabled = plist_path.is_file() and bool(repos)
        target = str(plist_path)
    elif plat == "windows":
        runner = command_runner or _default_command_runner
        rc, _, _ = runner(["schtasks", "/Query", "/TN", WIN_SCHEDULE_TASK])
        enabled = (rc == 0) and bool(repos)
        target = WIN_SCHEDULE_TASK
    else:
        enabled = False
        target = ""

    return {
        "enabled": enabled,
        "platform": plat,
        "every_minutes": int(every_minutes) if enabled and every_minutes else None,
        "target": target,
        "repos": repos,
    }


def cmd_on(
    home: Path | str,
    *,
    repo_dir: Optional[str | Path] = None,
    every_minutes: int = DEFAULT_EVERY_MINUTES,
    platform_name: Optional[str] = None,
    launch_agents_dir: Optional[Path | str] = None,
    python_exe: Optional[str] = None,
    script_path: Optional[Path | str] = None,
    command_runner: Optional[CommandRunner] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    home_path = Path(home).expanduser().resolve()
    if _is_sandbox(home_path):
        raise AutosaveError("샌드박스 환경에서는 백그라운드 자동 백업 예약을 등록할 수 없습니다.")

    mins = _parse_every_minutes(every_minutes)
    repo_root, _ = _resolve_repo_context(repo_dir)
    plat = _resolve_platform(platform_name)

    state_path = _repos_state_path(home_path)
    saved = _read_private_json(state_path, default={})
    if not isinstance(saved, dict):
        saved = {}
    repos = [str(r) for r in saved.get("repos", []) if isinstance(r, str) and r.strip()]
    repo_str = str(repo_root)
    if repo_str not in repos:
        repos.append(repo_str)

    target = _install_os_scheduler(
        home_path,
        every_minutes=mins,
        plat=plat,
        launch_agents_dir=launch_agents_dir,
        python_exe=python_exe,
        script_path=script_path,
        command_runner=command_runner,
    )

    state_obj = {
        "schema": 1,
        "enabled": True,
        "every_minutes": mins,
        "platform": plat,
        "target": target,
        "repos": repos,
        "updated_at": _iso_utc(_coerce_utc(now)),
    }
    _write_private_json(state_path, state_obj)
    return {
        "ok": True,
        "action": "on",
        "repo": repo_str,
        **state_obj,
    }


def cmd_off(
    home: Path | str,
    *,
    repo_dir: Optional[str | Path] = None,
    remove_all: bool = False,
    platform_name: Optional[str] = None,
    launch_agents_dir: Optional[Path | str] = None,
    command_runner: Optional[CommandRunner] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    home_path = Path(home).expanduser().resolve()
    plat = _resolve_platform(platform_name)
    state_path = _repos_state_path(home_path)
    saved = _read_private_json(state_path, default={})
    if not isinstance(saved, dict):
        saved = {}
    repos = [str(r) for r in saved.get("repos", []) if isinstance(r, str) and r.strip()]

    removed: list[str] = []
    if remove_all:
        removed = list(repos)
        repos = []
    else:
        try:
            target_repo = str(_resolve_repo_context(repo_dir)[0])
        except AutosaveError:
            target_repo = str((Path(repo_dir).expanduser() if repo_dir else Path.cwd()).resolve())
        if target_repo in repos:
            repos = [r for r in repos if r != target_repo]
            removed = [target_repo]

    if not repos:
        target = _remove_os_scheduler(
            plat=plat,
            launch_agents_dir=launch_agents_dir,
            command_runner=command_runner,
        )
        try:
            if state_path.exists():
                state_path.unlink()
        except OSError:
            pass
        return {
            "ok": True,
            "action": "off",
            "enabled": False,
            "platform": plat,
            "target": target,
            "removed": removed,
            "repos": [],
        }

    state_obj = {
        "schema": 1,
        "enabled": True,
        "every_minutes": int(saved.get("every_minutes") or DEFAULT_EVERY_MINUTES),
        "platform": plat,
        "target": saved.get("target") or "",
        "repos": repos,
        "updated_at": _iso_utc(_coerce_utc(now)),
    }
    _write_private_json(state_path, state_obj)
    return {
        "ok": True,
        "action": "off",
        "removed": removed,
        **state_obj,
    }


def cmd_run_scheduled(
    home: Path | str,
    *,
    max_refs: int = DEFAULT_MAX_REFS,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    home_path = Path(home).expanduser().resolve()
    state_path = _repos_state_path(home_path)
    saved = _read_private_json(state_path, default={})
    if not isinstance(saved, dict):
        saved = {}
    repos = [str(r) for r in saved.get("repos", []) if isinstance(r, str) and r.strip()]

    results: list[dict[str, Any]] = []
    for repo_str in repos:
        try:
            res = cmd_snapshot(repo_str, if_changed=True, max_refs=max_refs, now=now)
            results.append(res)
        except AutosaveBlockedError as exc:
            results.append({
                "ok": False,
                "skipped": True,
                "repo": repo_str,
                "reason": exc.payload.get("reason", "blocked"),
                "error": str(exc),
            })
        except AutosaveError as exc:
            results.append({
                "ok": False,
                "skipped": True,
                "repo": repo_str,
                "reason": "repo_error",
                "error": str(exc),
            })
        except Exception as exc:  # noqa: BLE001
            results.append({
                "ok": False,
                "skipped": True,
                "repo": repo_str,
                "reason": "unexpected_error",
                "error": type(exc).__name__,
            })

    return {
        "ok": True,
        "total": len(repos),
        "results": results,
    }


def cmd_status(
    home: Path | str,
    *,
    repo_dir: Optional[str | Path] = None,
    platform_name: Optional[str] = None,
    launch_agents_dir: Optional[Path | str] = None,
    command_runner: Optional[CommandRunner] = None,
) -> dict[str, Any]:
    home_path = Path(home).expanduser().resolve()
    scheduler = _inspect_scheduler_state(
        home_path,
        platform_name=platform_name,
        launch_agents_dir=launch_agents_dir,
        command_runner=command_runner,
    )

    try:
        repo_root, git_dir = _resolve_repo_context(repo_dir)
    except AutosaveError:
        if repo_dir is not None:
            raise
        return {
            "ok": True,
            "is_git_repo": False,
            "repo": None,
            "branch": None,
            "in_progress_operation": None,
            "staged_count": 0,
            "modified_count": 0,
            "untracked_count": 0,
            "dirty_count": 0,
            "warnings": [],
            "secret_warning_count": 0,
            "size_warning_count": 0,
            "snapshot_count": 0,
            "latest_snapshot": None,
            "scheduler": scheduler,
        }

    scan = scan_repository(repo_root, git_dir)
    snaps = list_snapshots(repo_root, limit=1)
    warnings = scan["blocked"]
    secret_warn = sum(1 for w in warnings if w.get("reason") == "secret_content")
    size_warn = sum(1 for w in warnings if w.get("reason") == "size_limit")

    return {
        "ok": True,
        "is_git_repo": True,
        "repo": str(repo_root),
        "branch": scan["branch"],
        "in_progress_operation": scan["in_progress_operation"],
        "staged_count": scan["staged_count"],
        "modified_count": scan["modified_count"],
        "untracked_count": scan["untracked_count"],
        "dirty_count": scan["dirty_count"],
        "warnings": warnings,
        "secret_warning_count": secret_warn,
        "size_warning_count": size_warn,
        "snapshot_count": snaps["total_refs"],
        "latest_snapshot": snaps["snapshots"][0] if snaps["snapshots"] else None,
        "scheduler": scheduler,
    }


def _find_bundled_skill_md() -> Optional[Path]:
    here = Path(__file__).resolve()
    candidates = (
        here.parent / "skills" / "ilson-autosave" / "SKILL.md",
        here.parents[1] / ".claude" / "skills" / "ilson-autosave" / "SKILL.md",
        here.parents[1] / "claude" / "skills" / "ilson-autosave" / "SKILL.md",
    )
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def cmd_install_skill(
    home: Path | str,
    *,
    target_dir: Optional[str | Path] = None,
) -> dict[str, Any]:
    """Copy bundled ilson-autosave SKILL.md into <target>/.claude/skills/ilson-autosave/SKILL.md."""
    src = _find_bundled_skill_md()
    if src is None:
        raise AutosaveError("내장 ilson-autosave SKILL.md를 찾을 수 없습니다. ilson update 후 다시 시도해 주세요.")

    if target_dir is not None:
        base = Path(target_dir).expanduser().resolve()
    elif os.environ.get("ILSON_PROFILE") == "course":
        base = Path(
            os.environ.get("ILSON_COURSE_VAULT") or (Path.home() / "Documents" / "일손강의-1기")
        ).expanduser().resolve()
    else:
        base = Path(home).expanduser().resolve()

    dest = base / ".claude" / "skills" / "ilson-autosave" / "SKILL.md"
    for parent in (base / ".claude", base / ".claude" / "skills", dest.parent):
        if _is_link_or_reparse(parent):
            raise AutosaveError(f"보안 오류: 스킬 설치 경로에 심볼릭 링크가 있습니다 ({parent})")
        if parent.exists() and not parent.is_dir():
            raise AutosaveError(f"스킬 설치 상위 경로가 디렉터리가 아닙니다 ({parent})")
    if _is_link_or_reparse(dest):
        raise AutosaveError(f"보안 오류: 스킬 설치 대상이 심볼릭 링크입니다 ({dest})")
    if dest.exists() and dest.is_dir():
        raise AutosaveError(f"스킬 설치 대상이 이미 디렉터리입니다 ({dest})")

    data = src.read_bytes()
    try:
        _atomic_write_bytes(dest, data, executable=False)
    except OSError as exc:
        raise AutosaveError(f"스킬 파일 설치 중 오류가 발생했습니다 ({dest}): {exc}") from exc
    return {
        "ok": True,
        "source": str(src),
        "installed": str(dest),
        "bytes": len(data),
    }


# ── Human-Readable Output Formatters ──────────────────────────────────────────


def _format_human(cmd: str, result: dict[str, Any]) -> str:
    lines: list[str] = []
    if cmd == "status":
        if not result.get("is_git_repo"):
            lines.append("현재 폴더는 Git 저장소가 아닙니다.")
        else:
            lines.append(f"저장소: {result['repo']} (브랜치: {result['branch']})")
            lines.append(
                f"변경 상태: 스테이징 {result['staged_count']}개 · 수정 {result['modified_count']}개 · 새 파일 {result['untracked_count']}개"
            )
            if result.get("in_progress_operation"):
                lines.append(f"주의: 진행 중인 Git 작업 감지 ({result['in_progress_operation']})")
            if result.get("warnings"):
                lines.append(
                    f"보안/크기 경고: {len(result['warnings'])}건 "
                    f"(비밀정보 {result['secret_warning_count']} · 크기초과 {result['size_warning_count']})"
                )
            snap = result.get("latest_snapshot")
            if snap:
                lines.append(f"백업 스냅샷: {result['snapshot_count']}개 (최신: {snap['short_sha']} · {snap['date']})")
            else:
                lines.append("백업 스냅샷: 없음")
        sched = result.get("scheduler") or {}
        if sched.get("enabled"):
            lines.append(
                f"자동 백업 예약: 켜짐 (매 {sched.get('every_minutes')}분 · 등록 저장소 {len(sched.get('repos') or [])}개)"
            )
        else:
            lines.append("자동 백업 예약: 꺼짐")
        return "\n".join(lines)

    if cmd == "check":
        lines.append(f"안전 검사 ({result['repo']} · 브랜치 {result['branch']})")
        lines.append(f"통과 파일: {len(result['safe'])}개 · 제외/차단 파일: {len(result['blocked'])}개")
        for item in result["blocked"]:
            rules = ", ".join(item.get("rules") or [item.get("reason", "")])
            tag = "차단" if item in result["blocking_issues"] else "제외"
            lines.append(f"  [{tag}] {item['path']} — {rules}")
        if result["ok"]:
            lines.append("결과: 안전하게 커밋할 수 있습니다.")
        else:
            lines.append("결과: 차단 항목을 정리하기 전까지 커밋이 중단됩니다.")
        return "\n".join(lines)

    if cmd == "commit":
        if result.get("reason") == "nothing_to_commit":
            return "커밋할 안전한 변경 파일이 없습니다."
        if result.get("dry_run"):
            lines.append(f"[미리보기] 로컬 커밋 예정 ({len(result['files'])}개 파일, 원격 푸시 안 함)")
            lines.append(f"메시지: {result['message']}")
            for f in result["files"]:
                lines.append(f"  + {f}")
            for ex in result.get("excluded") or []:
                lines.append(f"  - [자동 제외] {ex['path']} ({ex['reason']})")
            return "\n".join(lines)
        lines.append(f"로컬 커밋 완료: {result['short_sha']} ({result['branch']})")
        lines.append(f"메시지: {result['message']}")
        lines.append(f"포함 파일: {len(result['files'])}개 (원격 git push는 실행하지 않았습니다)")
        return "\n".join(lines)

    if cmd == "snapshot":
        if result.get("dry_run"):
            lines.append(f"[미리보기] 그림자 스냅샷 대상: {result['ref']}")
            lines.append(f"포함 {len(result['included'])}개 · 삭제 {len(result['deleted'])}개 · 제외 {len(result['skipped'])}개")
            return "\n".join(lines)
        if result.get("skipped_unchanged"):
            return f"변경 사항이 없어 스냅샷을 건너뛰었습니다 ({result.get('reason')})."
        lines.append(f"그림자 스냅샷 저장 완료: {result['short_ref']} ({result['short_sha']})")
        lines.append(f"포함 {len(result['included'])}개 · 제외 {len(result['skipped'])}개 (현재 브랜치·스테이징 유지)")
        return "\n".join(lines)

    if cmd == "list":
        snaps = result.get("snapshots") or []
        if not snaps:
            return "저장된 자동 백업 스냅샷이 없습니다."
        lines.append(f"자동 백업 스냅샷 목록 ({len(snaps)}건):")
        for s in snaps:
            lines.append(f"  {s['short_sha']}  {s['date']}  {s['short_ref']}  {s['subject']}")
        return "\n".join(lines)

    if cmd == "restore":
        if result.get("dry_run"):
            lines.append(f"[미리보기] 복구 대상 스냅샷: {result['short_sha']} (변경 예정 {result['would_change_count']}개)")
            for item in result["files"]:
                if item["action"] != "unchanged":
                    lines.append(f"  [{item['action']}] {item['path']}")
            for diff_text in (result.get("diffs") or {}).values():
                if diff_text:
                    lines.append(diff_text.rstrip("\n"))
            lines.append("실제 적용하려면 --apply 옵션을 붙여 다시 실행하세요.")
            return "\n".join(lines)
        pre = result.get("pre_restore_snapshot") or {}
        lines.append(f"복구 완료: {len(result.get('restored') or [])}개 파일 ({result['short_sha']})")
        if pre.get("sha"):
            lines.append(f"복구 직전 안전 백업: {pre['sha'][:8]} ({pre.get('ref')})")
        return "\n".join(lines)

    if cmd == "on":
        return (
            f"자동 백업 예약을 켰습니다: {result['repo']} "
            f"(매 {result['every_minutes']}분 · 등록 저장소 {len(result['repos'])}개)"
        )

    if cmd == "off":
        if not result.get("enabled"):
            return "자동 백업 예약을 모두 껐습니다."
        return f"저장소 등록을 해제했습니다 (남은 저장소 {len(result['repos'])}개)."

    if cmd == "run-scheduled":
        return f"예약 스냅샷 실행 완료 (대상 저장소 {result['total']}개)."

    if cmd == "install-skill":
        return f"ilson-autosave 스킬 설치 완료: {result['installed']}"

    return json.dumps(result, ensure_ascii=False, indent=2)


# ── CLI Entrypoint ────────────────────────────────────────────────────────────


def _extract_leading_home(argv: list[str]) -> tuple[Optional[str], list[str]]:
    """Parse leading global --home / --home=... ONLY before the subcommand token."""
    home_val: Optional[str] = None
    rest: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            rest.extend(argv[i:])
            break
        if not tok.startswith("-"):
            # Reached subcommand: stop parsing leading options so subcommand args like -m "--home=x" stay intact
            rest.extend(argv[i:])
            break
        if tok == "--home" and i + 1 < len(argv):
            home_val = argv[i + 1]
            i += 2
            continue
        if tok.startswith("--home="):
            home_val = tok.split("=", 1)[1]
            i += 1
            continue
        rest.append(tok)
        i += 1
    return home_val, rest


def _build_parser() -> argparse.ArgumentParser:
    common_home = argparse.ArgumentParser(add_help=False)
    common_home.add_argument("--home", default=None, help="ilson 상태 홈 경로")

    parser = argparse.ArgumentParser(
        prog="ilson autosave",
        description="안전 로컬 Git 커밋 및 백그라운드 그림자 스냅샷 도구 (원격 git push는 실행하지 않음)",
    )
    parser.add_argument("--home", default=None, help="ilson 상태 홈 경로")
    sub = parser.add_subparsers(dest="command")

    p_status = sub.add_parser("status", parents=[common_home], help="현재 저장소 상태·경고·스냅샷·예약 현황 조회")
    p_status.add_argument("--repo", default=None, help="대상 Git 저장소 경로")
    p_status.add_argument("--json", action="store_true", dest="as_json", help="JSON 형식으로 출력")

    p_check = sub.add_parser("check", parents=[common_home], help="비밀정보·차단 경로·크기 읽기 전용 사전 검사")
    p_check.add_argument("--repo", default=None, help="대상 Git 저장소 경로")
    p_check.add_argument("--json", action="store_true", dest="as_json", help="JSON 형식으로 출력")

    p_commit = sub.add_parser("commit", parents=[common_home], help="현재 브랜치에 안전한 로컬 커밋 생성 (git push 안 함)")
    p_commit.add_argument("--repo", default=None, help="대상 Git 저장소 경로")
    p_commit.add_argument("-m", "--message", default=None, help="커밋 메시지")
    p_commit.add_argument("--all", action="store_true", dest="stage_all", help="안전한 수정·새 파일 전체 포함")
    p_commit.add_argument("--dry-run", action="store_true", help="실제 커밋 없이 대상 파일과 메시지만 미리보기")
    p_commit.add_argument("--json", action="store_true", dest="as_json", help="JSON 형식으로 출력")

    p_snap = sub.add_parser("snapshot", parents=[common_home], help="비침습 그림자 스냅샷 생성 (wip/auto-save/*)")
    p_snap.add_argument("--repo", default=None, help="대상 Git 저장소 경로")
    p_snap.add_argument("--if-changed", action="store_true", help="변경 사항이 없으면 새 스냅샷 생략")
    p_snap.add_argument("--max-refs", type=int, default=DEFAULT_MAX_REFS, help="유지할 최대 스냅샷 ref 수 (기본 7)")
    p_snap.add_argument("--dry-run", action="store_true", help="실제 저장 없이 대상 파일만 미리보기")
    p_snap.add_argument("--json", action="store_true", dest="as_json", help="JSON 형식으로 출력")

    p_list = sub.add_parser("list", parents=[common_home], help="최근 wip/auto-save/* 스냅샷 목록 조회")
    p_list.add_argument("--repo", default=None, help="대상 Git 저장소 경로")
    p_list.add_argument("--limit", type=int, default=10, help="최대 표시 건수 (기본 10)")
    p_list.add_argument("--json", action="store_true", dest="as_json", help="JSON 형식으로 출력")

    p_restore = sub.add_parser("restore", parents=[common_home], help="스냅샷 미리보기 또는 작업 폴더 복구 (기본 dry-run)")
    p_restore.add_argument("ref_or_sha", help="복구할 스냅샷 ref 또는 커밋 SHA")
    p_restore.add_argument("--file", default=None, dest="file_path", help="복구할 단일 상대 파일 경로")
    p_restore.add_argument("--repo", default=None, help="대상 Git 저장소 경로")
    p_restore.add_argument("--apply", action="store_true", help="실제 파일 복구 적용 (직전 안전 스냅샷 자동 생성)")
    p_restore.add_argument("--json", action="store_true", dest="as_json", help="JSON 형식으로 출력")

    p_on = sub.add_parser("on", parents=[common_home], help="백그라운드 정기 그림자 스냅샷 예약 켜기")
    p_on.add_argument("--repo", default=None, help="등록할 Git 저장소 경로")
    p_on.add_argument("--every", type=int, default=DEFAULT_EVERY_MINUTES, help="실행 주기(분, 5~1440, 기본 60)")
    p_on.add_argument("--json", action="store_true", dest="as_json", help="JSON 형식으로 출력")

    p_off = sub.add_parser("off", parents=[common_home], help="백그라운드 정기 그림자 스냅샷 예약 끄기")
    p_off.add_argument("--repo", default=None, help="해제할 Git 저장소 경로")
    p_off.add_argument("--all", action="store_true", dest="remove_all", help="등록된 모든 저장소 해제 및 예약 삭제")
    p_off.add_argument("--json", action="store_true", dest="as_json", help="JSON 형식으로 출력")

    p_run = sub.add_parser("run-scheduled", parents=[common_home], help="등록된 모든 저장소에 대해 정기 스냅샷 1회 실행")
    p_run.add_argument("--max-refs", type=int, default=DEFAULT_MAX_REFS, help="유지할 최대 스냅샷 ref 수")
    p_run.add_argument("--json", action="store_true", dest="as_json", help="JSON 형식으로 출력")

    p_skill = sub.add_parser("install-skill", parents=[common_home], help="ilson-autosave SKILL.md를 대상 볼트/폴더에 설치")
    p_skill.add_argument("--target", default=None, help="설치 대상 루트 폴더 (기본: 볼트 또는 ilson 홈)")
    p_skill.add_argument("--json", action="store_true", dest="as_json", help="JSON 형식으로 출력")

    return parser


def main(
    argv: Optional[list[str]] = None,
    *,
    platform_name: Optional[str] = None,
    launch_agents_dir: Optional[Path | str] = None,
    python_exe: Optional[str] = None,
    script_path: Optional[Path | str] = None,
    command_runner: Optional[CommandRunner] = None,
    now: Optional[datetime] = None,
) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    extracted_home, cleaned_argv = _extract_leading_home(raw_argv)
    parser = _build_parser()
    args = parser.parse_args(cleaned_argv)

    if not args.command:
        parser.print_help()
        return 2

    home_str = (
        args.home
        or extracted_home
        or os.environ.get("ILSON_HOME")
        or str(Path.home() / "ilson")
    )
    home_path = Path(home_str).expanduser().resolve()
    as_json = bool(getattr(args, "as_json", False))

    try:
        if args.command == "status":
            result = cmd_status(
                home_path,
                repo_dir=args.repo,
                platform_name=platform_name,
                launch_agents_dir=launch_agents_dir,
                command_runner=command_runner,
            )
            exit_code = 0
        elif args.command == "check":
            result = cmd_check(repo_dir=args.repo)
            exit_code = 0 if result["ok"] else 2
        elif args.command == "commit":
            result = cmd_commit(
                repo_dir=args.repo,
                message=args.message,
                stage_all=args.stage_all,
                dry_run=args.dry_run,
                now=now,
            )
            exit_code = 0
        elif args.command == "snapshot":
            result = cmd_snapshot(
                repo_dir=args.repo,
                if_changed=args.if_changed,
                max_refs=args.max_refs,
                dry_run=args.dry_run,
                now=now,
            )
            exit_code = 0
        elif args.command == "list":
            result = list_snapshots(repo_dir=args.repo, limit=args.limit)
            exit_code = 0
        elif args.command == "restore":
            result = cmd_restore(
                args.ref_or_sha,
                repo_dir=args.repo,
                file_path=args.file_path,
                apply_restore=args.apply,
                now=now,
            )
            exit_code = 0
        elif args.command == "on":
            result = cmd_on(
                home_path,
                repo_dir=args.repo,
                every_minutes=args.every,
                platform_name=platform_name,
                launch_agents_dir=launch_agents_dir,
                python_exe=python_exe,
                script_path=script_path,
                command_runner=command_runner,
                now=now,
            )
            exit_code = 0
        elif args.command == "off":
            result = cmd_off(
                home_path,
                repo_dir=args.repo,
                remove_all=args.remove_all,
                platform_name=platform_name,
                launch_agents_dir=launch_agents_dir,
                command_runner=command_runner,
                now=now,
            )
            exit_code = 0
        elif args.command == "run-scheduled":
            result = cmd_run_scheduled(home_path, max_refs=args.max_refs, now=now)
            exit_code = 0
        elif args.command == "install-skill":
            result = cmd_install_skill(home_path, target_dir=args.target)
            exit_code = 0
        else:
            parser.print_help()
            return 2

        if as_json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(_format_human(args.command, result))
        return exit_code

    except AutosaveBlockedError as exc:
        if as_json:
            payload = dict(exc.payload)
            payload.setdefault("ok", False)
            payload["error"] = str(exc)
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"차단: {exc}", file=sys.stderr)
        return 2
    except AutosaveError as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        else:
            print(f"오류: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

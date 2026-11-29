"""Shared secret/PII redaction, path safety, atomic file I/O, and project resolution.

Python 3.9+ standard library only. Fail-closed redaction for secrets and PII.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple, Union
import unicodedata

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - POSIX fallback
    msvcrt = None  # type: ignore[assignment]


REDACTED = "[REDACTED]"
KST = timezone(timedelta(hours=9))

_HEX_CHARS = frozenset("0123456789abcdefABCDEF")
_HEX_HASH_LENGTHS = frozenset((32, 40, 64, 128))

# PEM private key patterns kept as module constants for fast-path `"PRIVATE KEY-----" in out` guard (O(N)).
_PEM_COMPLETE_PAT = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
# Linear O(N) unterminated/single-line PEM fallback covering optional RFC 1421 headers
# (Proc-Type / DEK-Info + optional blank line), >=16-char Base64 body lines, and optional short tail line.
_PEM_UNTERMINATED_PAT = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[^\r\n]*"
    r"(?:(?:\r?\n[ \t]*(?i:(?:Proc-Type|DEK-Info)):[^\r\n]*)+(?:\r?\n[ \t]*)?)?"
    r"(?:(?:\r?\n[ \t]*[A-Za-z0-9+/=]{16,}[ \t]*(?=\r?\n|$))+(?:\r?\n[ \t]*[A-Za-z0-9+/]{1,64}={0,2}[ \t]*(?=\r?\n|$))?)?"
)

# URL credentials pattern kept as module constant for fast-path `"://" in out` guard (O(N), ReDoS-safe).
_URL_CRED_RULE_PAT = re.compile(
    r"(?<![A-Za-z0-9+.-])([A-Za-z][A-Za-z0-9+.-]{0,23}://)([^:@/\s]{0,128}):([^@/\s]{1,512})@"
)

# Compiled redaction rules ordered from most specific / multi-line to general.
_TEXT_REDACT_RULES: Tuple[Tuple[re.Pattern[str], str], ...] = (
    # PEM private key blocks (multiline with closing tag)
    (
        _PEM_COMPLETE_PAT,
        REDACTED,
    ),
    # Fallback for single-line or unterminated PEM private key blocks (incl. RFC 1421 headers & short tail line)
    (
        _PEM_UNTERMINATED_PAT,
        REDACTED,
    ),
    # URLs with embedded credentials across all schemes (including empty username, localhost, IPs)
    (
        _URL_CRED_RULE_PAT,
        r"\1" + REDACTED + "@",
    ),
    # Telegram bot tokens (e.g. bot123456789:AAH... or 123456789:AAH...)
    (
        re.compile(r"(?<![A-Za-z0-9_])(?:bot)?\d{6,12}:[A-Za-z0-9_-]{30,}(?![A-Za-z0-9_-])"),
        REDACTED,
    ),
    # Authorization headers (Basic / Token / Digest / Bearer / ApiKey)
    (
        re.compile(
            r"(?i)\b(Authorization\s*:\s*)(?:Basic|Token|Digest|Bearer|ApiKey)\s+(?!\[REDACTED\])[A-Za-z0-9._~+/=-]{4,}"
        ),
        r"\1" + REDACTED,
    ),
    # Authorization headers with custom/non-standard raw credential values
    (
        re.compile(
            r"(?i)\b(Authorization\s*:\s*)(?!\[REDACTED\]|(?:Basic|Token|Digest|Bearer|ApiKey)\b)[A-Za-z0-9._~+/=-]{8,}"
        ),
        r"\1" + REDACTED,
    ),
    # Standalone Bearer tokens
    (
        re.compile(r"(?i)\bBearer\s+(?!\[REDACTED\])[A-Za-z0-9._~+/=-]{4,}"),
        REDACTED,
    ),
    # OpenAI / Anthropic / Stripe-style sk- / sk_ keys
    (
        re.compile(
            r"(?<![A-Za-z0-9_-])sk[-_](?:proj-|ant-|live[-_]|test[-_]|svcacct-)?[A-Za-z0-9_-]{8,}(?![A-Za-z0-9_-])"
        ),
        REDACTED,
    ),
    # GitHub personal / OAuth / fine-grained tokens
    (
        re.compile(r"(?<![A-Za-z0-9_])(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{10,}(?![A-Za-z0-9_])"),
        REDACTED,
    ),
    (
        re.compile(r"(?<![A-Za-z0-9_])github_pat_[A-Za-z0-9_]{10,}(?![A-Za-z0-9_])"),
        REDACTED,
    ),
    # Google API keys (AIza...)
    (
        re.compile(r"(?<![A-Za-z0-9_-])AIza[0-9A-Za-z_-]{10,}(?![A-Za-z0-9_-])"),
        REDACTED,
    ),
    # Slack tokens (xoxb-, xoxp-, xoxa-, xoxr-, xoxs-)
    (
        re.compile(r"(?<![A-Za-z0-9_-])xox[baprs]-[0-9A-Za-z-]{8,}(?![A-Za-z0-9_-])"),
        REDACTED,
    ),
    # AWS access key IDs
    (
        re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9])"),
        REDACTED,
    ),
    # JWT tokens (header.payload.signature)
    (
        re.compile(
            r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}(?![A-Za-z0-9_-])"
        ),
        REDACTED,
    ),
    # Generic English key=value or "key": "value" secrets/passwords/tokens (no length cap; single negated classes are O(N))
    (
        re.compile(
            r"""(?i)(["']?(?:api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|secret[_-]?key|client[_-]?secret|private[_-]?key|password|passwd|pwd|secret|token)["']?\s*[:=]\s*)(?!\[REDACTED\]|["']\[REDACTED\]["'])(?:"[^"\r\n]+"|'[^'\r\n]+'|[^\s,;'"\)\}\]]+)"""
        ),
        r"\1" + REDACTED,
    ),
    # Korean password/secret key=value patterns (no length cap; single negated classes are O(N))
    (
        re.compile(
            r"""((?:비밀번호|패스워드|암호|시크릿|토큰)\s*[:=]\s*)(?!\[REDACTED\]|["']\[REDACTED\]["'])(?:"[^"\r\n]+"|'[^'\r\n]+'|[^\s,;'"\)\}\]]+)"""
        ),
        r"\1" + REDACTED,
    ),
    # Email addresses (Hangul-boundary safe)
    (
        re.compile(
            r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9.-])"
        ),
        REDACTED,
    ),
    # Korean mobile phone numbers with two separators (e.g. 01x-xxxx-xxxx, +82-1x-xxxx-xxxx)
    (
        re.compile(
            r"(?<!\d)(?:\+82[-.\s]?1[016789]|01[016789])[-.\s]\d{3,4}[-.\s]\d{4}(?!\d)"
        ),
        REDACTED,
    ),
    # Korean mobile phone numbers with +82 and no separators (e.g. +821x-xxxxxxxx)
    (
        re.compile(r"(?<!\d)\+82[-.\s]?1[016789]\d{7,8}(?!\d)"),
        REDACTED,
    ),
    # Korean mobile phone numbers with a single hyphen/separator (e.g. 01x-xxxxxxxx)
    (
        re.compile(r"(?<!\d)01[016789][-.\s]\d{7,8}(?!\d)"),
        REDACTED,
    ),
)

_UNSEPARATED_KR_PHONE_RE = re.compile(r"(?<!\d)01[016789]\d{7,8}(?!\d)")

_SENSITIVE_KEY_RE = re.compile(
    r"^(?:(?:.*[_-])?(?:password|passwd|pwd|secret|api[_-]?key|private[_-]?key|"
    r"access[_-]?token|refresh[_-]?token|auth[_-]?token|bearer[_-]?token|id[_-]?token|"
    r"session[_-]?token|bot[_-]?token|github[_-]?token|slack[_-]?token|authorization|cookie)|token)$",
    re.IGNORECASE,
)


def _redact_unseparated_kr_phones(text: str) -> str:
    """Redact unseparated Korean mobile numbers while preserving 32/40/64/128-char hex digests."""
    def _repl(match: re.Match[str]) -> str:
        s, e = match.start(), match.end()
        left = s
        while left > 0 and text[left - 1] in _HEX_CHARS:
            left -= 1
        right = e
        n = len(text)
        while right < n and text[right] in _HEX_CHARS:
            right += 1

        run_len = right - left
        # If embedded inside a standalone 32/40/64/128-char pure hex hash (MD5/SHA-1/SHA-256/SHA-512), preserve it.
        left_is_nonhex_alnum = left > 0 and text[left - 1].isascii() and text[left - 1].isalpha()
        right_is_nonhex_alnum = right < n and text[right].isascii() and text[right].isalpha()
        if run_len in _HEX_HASH_LENGTHS and not left_is_nonhex_alnum and not right_is_nonhex_alnum:
            return match.group(0)
        return REDACTED

    return _UNSEPARATED_KR_PHONE_RE.sub(_repl, text)


def now_kst() -> datetime:
    """Return current timezone-aware datetime in KST (+09:00)."""
    return datetime.now(KST)


def iso_kst(dt_obj: Optional[datetime] = None) -> str:
    """Return ISO-8601 timestamp string in KST."""
    val = dt_obj if dt_obj is not None else now_kst()
    return val.astimezone(KST).isoformat(timespec="seconds")


def redact_text(text: Any) -> str:
    """Redact API keys, tokens, URL credentials, passwords, emails, and Korean mobile numbers."""
    if text is None:
        return ""
    if isinstance(text, bytes):
        out = text.decode("utf-8", errors="replace")
    elif isinstance(text, str):
        out = text
    else:
        out = str(text)
    if not out:
        return out
    for pattern, replacement in _TEXT_REDACT_RULES:
        if pattern in (_PEM_COMPLETE_PAT, _PEM_UNTERMINATED_PAT) and "PRIVATE KEY-----" not in out:
            continue
        if pattern is _URL_CRED_RULE_PAT and "://" not in out:
            continue
        out = pattern.sub(replacement, out)
    out = _redact_unseparated_kr_phones(out)
    return out


def redact_obj(obj: Any, _depth: int = 0) -> Any:
    """Recursively redact strings and sensitive-key values inside arbitrary data."""
    if _depth > 32:
        return REDACTED
    if obj is None or isinstance(obj, (bool, int, float)):
        return obj
    if isinstance(obj, (str, bytes)):
        return redact_text(obj)
    if isinstance(obj, list):
        return [redact_obj(item, _depth + 1) for item in obj]
    if isinstance(obj, tuple):
        return [redact_obj(item, _depth + 1) for item in obj]
    if isinstance(obj, dict):
        result: Dict[str, Any] = {}
        for k, v in obj.items():
            key_str = redact_text(k) if isinstance(k, (str, bytes)) else str(k)
            if isinstance(k, str) and _SENSITIVE_KEY_RE.match(k):
                if v is None or isinstance(v, bool):
                    result[key_str] = v
                elif isinstance(v, (dict, list)):
                    result[key_str] = redact_obj(v, _depth + 1)
                else:
                    result[key_str] = REDACTED
            else:
                result[key_str] = redact_obj(v, _depth + 1)
        return result
    return redact_text(str(obj))


def _os_root_symlink_prefixes() -> Tuple[Tuple[str, str], ...]:
    """Detect standard macOS root OS symlinks (/var -> /private/var, /tmp -> /private/tmp, /etc -> /private/etc)."""
    pairs = []
    for link_name, real_target in (("/var", "/private/var"), ("/tmp", "/private/tmp"), ("/etc", "/private/etc")):
        if os.path.islink(link_name) and os.path.realpath(link_name) == real_target:
            pairs.append((link_name, real_target))
    return tuple(pairs)


def normalize_os_prefix(path: Path) -> Path:
    """Normalize only standard OS root symlinks (/var, /tmp, /etc -> /private/...) without resolving user symlinks."""
    s = str(path)
    for link_prefix, real_prefix in _os_root_symlink_prefixes():
        if s == link_prefix:
            return Path(real_prefix)
        if s.startswith(link_prefix + os.sep):
            return Path(real_prefix + s[len(link_prefix) :])
    return path


def check_no_non_os_symlinks(path: Union[str, Path]) -> Path:
    """Walk every component of path (after normalizing macOS OS root prefixes) and reject any symlink."""
    raw = Path(path).expanduser()
    if raw.is_symlink():
        raise ValueError(f"Refusing symlink target: {raw}")
    if not raw.is_absolute():
        raw = Path(os.getcwd()) / raw
    norm = normalize_os_prefix(raw)
    if ".." in norm.parts:
        raise ValueError(f"Path traversal component rejected: {path}")

    cur = Path(norm.anchor) if norm.anchor else Path(".")
    for part in norm.parts[1:] if norm.anchor else norm.parts:
        if part in ("", "."):
            continue
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"Refusing symlink ancestor or target in path: {cur}")
    return norm


def _check_no_symlinks_under(base_resolved: Path, target_candidate: Path) -> None:
    """Refuse if target_candidate or any relative component inside base_resolved is a symlink."""
    if target_candidate.is_symlink():
        raise ValueError(f"Refusing symlink target: {target_candidate}")
    try:
        rel = target_candidate.relative_to(base_resolved)
    except ValueError as exc:
        raise ValueError(f"Path escapes base directory: {target_candidate}") from exc

    cur = base_resolved
    for part in rel.parts:
        if part in ("", "."):
            continue
        if part == "..":
            raise ValueError(f"Path traversal component rejected: {target_candidate}")
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"Refusing symlink component in path: {cur}")


def ensure_safe_path(base_dir: Union[str, Path], target: Union[str, Path]) -> Path:
    """Validate that target stays within base_dir and contains no symlink components.

    Handles macOS /var <-> /private/var symmetry cleanly while rejecting direct symlink
    base_dir and any user symlink component beneath base_dir.
    """
    base_raw = Path(base_dir).expanduser()
    if base_raw.is_symlink():
        raise ValueError(f"Refusing symlink base directory: {base_raw}")
    base_resolved = base_raw.resolve()

    target_raw = Path(target).expanduser()
    if target_raw.is_symlink():
        raise ValueError(f"Refusing symlink target: {target_raw}")

    if target_raw.is_absolute():
        target_os_norm = normalize_os_prefix(target_raw)
        candidate: Optional[Path] = None
        for anchor_base, probe in (
            (base_raw, target_raw),
            (base_resolved, target_raw),
            (base_resolved, target_os_norm),
            (normalize_os_prefix(base_raw), target_os_norm),
        ):
            try:
                rel = probe.relative_to(anchor_base)
                candidate = base_resolved / rel
                break
            except ValueError:
                continue
        if candidate is None:
            candidate = target_os_norm
    else:
        candidate = base_resolved / target_raw

    resolved_target = candidate.resolve(strict=False)
    try:
        common = os.path.commonpath([str(base_resolved), str(resolved_target)])
    except ValueError as exc:
        raise ValueError(f"Path escapes base directory: {target}") from exc
    if common != str(base_resolved):
        raise ValueError(f"Path traversal detected: {target} outside {base_resolved}")

    if ".." in candidate.parts:
        rel_clean = resolved_target.relative_to(base_resolved)
        _check_no_symlinks_under(base_resolved, base_resolved / rel_clean)
        return resolved_target

    _check_no_symlinks_under(base_resolved, candidate)
    return resolved_target


def _norm_cmp_path(path: Path) -> str:
    """Normalize path string for lexical comparison (case-folded on macOS/Windows)."""
    s = unicodedata.normalize("NFC", os.path.normpath(str(path)))
    if sys.platform in ("darwin", "win32"):
        return s.casefold()
    return s


def refuse_protected_claude_path(
    target: Union[str, Path],
    *,
    check_settings: bool = True,
    label: str = "output",
) -> Path:
    """Block symlinks, non-OS ancestor symlinks, and protected Claude config/skills paths.

    Defends against case-insensitive filesystem bypasses on macOS (APFS) / Windows via
    casefold comparison and secondary `os.path.samefile` checks on existing paths/ancestors.
    Returns the validated OS-prefix-normalized target path.
    """
    raw = Path(target).expanduser()
    if raw.is_symlink():
        raise ValueError(f"Refusing to write {label} to symlink: {target}")
    norm = check_no_non_os_symlinks(raw)
    resolved = norm.resolve(strict=False)
    resolved_cmp = _norm_cmp_path(resolved)

    claude_dir = (Path.home() / ".claude").resolve(strict=False)
    skills_dir = (claude_dir / "skills").resolve(strict=False)
    skills_cmp = _norm_cmp_path(skills_dir)

    try:
        common = os.path.commonpath([skills_cmp, resolved_cmp])
    except ValueError:
        common = ""
    if common == skills_cmp:
        raise ValueError(f"Refusing to write {label} inside ~/.claude/skills/")

    if skills_dir.exists():
        for cand in (resolved, *resolved.parents):
            try:
                if cand.exists() and os.path.samefile(str(cand), str(skills_dir)):
                    raise ValueError(f"Refusing to write {label} inside ~/.claude/skills/")
            except OSError:
                continue

    if check_settings:
        protected_names = ("settings.json", "settings.local.json")
        for fname in protected_names:
            protected = (claude_dir / fname).resolve(strict=False)
            if resolved_cmp == _norm_cmp_path(protected):
                raise ValueError(f"Refusing to overwrite Claude settings file: {target}")
            try:
                if protected.exists() and resolved.exists() and os.path.samefile(str(resolved), str(protected)):
                    raise ValueError(f"Refusing to overwrite Claude settings file: {target}")
            except OSError:
                pass

        if claude_dir.exists():
            try:
                if resolved.parent.exists() and os.path.samefile(str(resolved.parent), str(claude_dir)):
                    leaf = unicodedata.normalize("NFC", resolved.name)
                    if sys.platform in ("darwin", "win32"):
                        leaf = leaf.casefold()
                    if leaf in protected_names:
                        raise ValueError(f"Refusing to overwrite Claude settings file: {target}")
            except OSError:
                pass

    return ensure_safe_path(norm.parent, norm)


def _refuse_direct_symlink(path: Path) -> None:
    """Refuse direct symlink file or immediate symlink parent."""
    if path.is_symlink():
        raise ValueError(f"Refusing to write to symlink: {path}")
    if path.parent.is_symlink():
        raise ValueError(f"Refusing to write inside symlink directory: {path.parent}")


@contextmanager
def file_lock(lock_path: Path) -> Iterator[None]:
    """Acquire an exclusive OS file lock (fcntl on POSIX, msvcrt on Windows) without following symlinks."""
    _refuse_direct_symlink(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    _refuse_direct_symlink(lock_path)
    flags = os.O_CREAT | os.O_RDWR
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(str(lock_path), flags, 0o600)
    try:
        lock_mode: Optional[str] = None
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
            lock_mode = "fcntl"
        elif msvcrt is not None:
            if os.fstat(fd).st_size < 1:
                os.write(fd, b"0")
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            lock_mode = "msvcrt"
        try:
            yield
        finally:
            if lock_mode == "fcntl" and fcntl is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            elif lock_mode == "msvcrt" and msvcrt is not None:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
    finally:
        os.close(fd)


def _atomic_write_unlocked(path: Path, content: str, encoding: str = "utf-8") -> Path:
    """Write content to a same-directory temp file and os.replace onto path."""
    _refuse_direct_symlink(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    _refuse_direct_symlink(path)

    tmp_fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(tmp_fd, "w", encoding=encoding) as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        if path.is_symlink():
            raise ValueError(f"Refusing to replace symlink target: {path}")
        os.replace(str(tmp_path), str(path))
    except Exception:
        try:
            if tmp_path.exists():
                os.unlink(str(tmp_path))
        except OSError:
            pass
        raise
    return path


def _backup_corrupt_file_unlocked(target: Path, raw_text: str) -> Optional[Path]:
    """Preserve a corrupt JSON file alongside target before resetting to default."""
    try:
        stamp = now_kst().strftime("%Y%m%d-%H%M%S")
        candidate = target.parent / f"{target.name}.corrupt-{stamp}.bak"
        counter = 2
        while candidate.exists() or candidate.is_symlink():
            candidate = target.parent / f"{target.name}.corrupt-{stamp}-{counter}.bak"
            counter += 1
        return _atomic_write_unlocked(candidate, raw_text)
    except Exception:
        return None


def atomic_write_text(
    path: Union[str, Path],
    content: str,
    base_dir: Optional[Union[str, Path]] = None,
    lock_path: Optional[Union[str, Path]] = None,
    encoding: str = "utf-8",
) -> Path:
    """Safely write text using flock + same-directory temp file + os.replace."""
    target = ensure_safe_path(base_dir, path) if base_dir is not None else Path(path).expanduser()
    _refuse_direct_symlink(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    lp = (
        ensure_safe_path(base_dir, lock_path)
        if (lock_path is not None and base_dir is not None)
        else (Path(lock_path).expanduser() if lock_path is not None else target.parent / f".{target.name}.lock")
    )
    with file_lock(lp):
        return _atomic_write_unlocked(target, content, encoding=encoding)


def atomic_write_json(
    path: Union[str, Path],
    data: Any,
    base_dir: Optional[Union[str, Path]] = None,
    redact: bool = False,
    indent: int = 2,
) -> Path:
    """Atomically write JSON with optional recursive redaction."""
    payload = redact_obj(data) if redact else data
    rendered = json.dumps(payload, ensure_ascii=False, indent=indent) + "\n"
    return atomic_write_text(path, rendered, base_dir=base_dir)


def locked_update_json(
    path: Union[str, Path],
    updater: Callable[[Any], Any],
    default_factory: Callable[[], Any],
    base_dir: Optional[Union[str, Path]] = None,
    redact: bool = False,
    indent: int = 2,
) -> Any:
    """Perform an exclusive locked read-modify-write cycle on a JSON file.

    If an existing JSON file is corrupt, preserves a `.corrupt-<YYYYMMDD-HHMMSS>.bak`
    backup in the same directory before resetting to `default_factory()`.
    """
    target = ensure_safe_path(base_dir, path) if base_dir is not None else Path(path).expanduser()
    _refuse_direct_symlink(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    lp = target.parent / f".{target.name}.lock"
    with file_lock(lp):
        _refuse_direct_symlink(target)
        current: Any
        if target.exists():
            try:
                raw_text = target.read_text(encoding="utf-8", errors="replace")
            except OSError:
                current = default_factory()
            else:
                try:
                    current = json.loads(raw_text)
                except ValueError:
                    _backup_corrupt_file_unlocked(target, raw_text)
                    current = default_factory()
        else:
            current = default_factory()
        updated = updater(current)
        payload = redact_obj(updated) if redact else updated
        rendered = json.dumps(payload, ensure_ascii=False, indent=indent) + "\n"
        _atomic_write_unlocked(target, rendered)
        return payload


def append_jsonl_unlocked(
    target: Path,
    record: Dict[str, Any],
    redact: bool = True,
) -> Path:
    """Append a single JSONL line to target without acquiring lock (caller holds lock)."""
    _refuse_direct_symlink(target)
    payload = redact_obj(record) if redact else record
    line = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    flags = os.O_CREAT | os.O_WRONLY | os.O_APPEND
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(str(target), flags, 0o600)
    try:
        os.write(fd, line)
        os.fsync(fd)
    finally:
        os.close(fd)
    return target


def locked_append_jsonl(
    path: Union[str, Path],
    record: Dict[str, Any],
    base_dir: Optional[Union[str, Path]] = None,
    redact: bool = True,
) -> Path:
    """Append a single JSONL record under flock while refusing symlinks."""
    target = ensure_safe_path(base_dir, path) if base_dir is not None else Path(path).expanduser()
    _refuse_direct_symlink(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    lp = target.parent / f".{target.name}.lock"
    with file_lock(lp):
        return append_jsonl_unlocked(target, record, redact=redact)


def safe_slug(text: str, fallback: str = "item", max_len: int = 40) -> str:
    """Convert text into a filesystem-safe ASCII slug."""
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", (text or "").strip().lower()).strip("-_")
    if not cleaned:
        return fallback
    return cleaned[:max_len].rstrip("-_") or fallback


def resolve_project(cwd: Optional[Union[str, Path]] = None) -> Dict[str, str]:
    """Resolve canonical project identity from git toplevel or cwd realpath."""
    raw = str(cwd) if cwd else os.getcwd()
    real_cwd = os.path.realpath(os.path.expanduser(raw))
    root = real_cwd
    if os.path.isdir(real_cwd):
        try:
            proc = subprocess.run(
                ["git", "-C", real_cwd, "rev-parse", "--show-toplevel"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                root = os.path.realpath(proc.stdout.strip())
        except (OSError, subprocess.SubprocessError):
            root = real_cwd

    project_id = hashlib.sha256(root.encode("utf-8")).hexdigest()[:12]
    project_name = os.path.basename(root.rstrip(os.sep)) or "root"
    return {
        "project_id": project_id,
        "project_name": project_name,
        "root": root,
    }


def strip_ecc_marker_argv(argv: Optional[Sequence[str]]) -> List[str]:
    """Strip trailing '# ecc-harness:<id>' marker tokens passed literally by non-POSIX shells (e.g. cmd.exe)."""
    args = list(sys.argv[1:] if argv is None else argv)
    for idx, tok in enumerate(args):
        if tok == "#" and idx + 1 < len(args) and args[idx + 1].startswith("ecc-harness:"):
            return args[:idx]
        if tok.startswith("#ecc-harness:"):
            return args[:idx]
    return args

#!/usr/bin/env python3
"""ECC Eval Harness — pass@k / pass^k automated evaluator & regression comparator.

Python 3.9+ standard library only. Zero external packages, zero paid/network API calls.

Security & safety invariants:
- `shell=True` is strictly prohibited (`runner.type == "argv"`, list[str] argv only).
- Every trial executes inside an isolated `tempfile.TemporaryDirectory` (`{workdir}`)
  with a minimal safe environment (no parent secret inheritance, env values never logged).
- Pre-redaction before truncation: all trial `stdout`/`stderr` excerpts, grader reasons,
  errors, and serialized `text`/`json`/`markdown` reports pass through fail-closed
  `redact.redact_text()` / `redact.redact_obj()` (plus unterminated PEM defense).
- `artifact_file` and `setup_files` enforce `redact.ensure_safe_path()` and
  `redact.check_no_non_os_symlinks()` plus `O_NOFOLLOW` reads to block path escapes/symlinks.
- `--out` enforces `check_no_non_os_symlinks()` + atomic writes and blocks
  `~/.claude/skills/`, `~/.claude/settings.json`, and `~/.claude/settings.local.json`.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import math
import os
from pathlib import Path
import re
import signal
import stat
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

try:
    from . import redact as _redact
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import redact as _redact


SCHEMA_VERSION = 1

DEFAULT_TRIALS = 3
MIN_TRIALS = 1
MAX_TRIALS = 50

DEFAULT_TIMEOUT_SEC = 15.0
MIN_TIMEOUT_SEC = 0.1
MAX_TIMEOUT_SEC = 120.0

DEFAULT_COMMAND_GRADER_TIMEOUT_SEC = 10.0
MAX_COMMAND_GRADER_TIMEOUT_SEC = 60.0

MIN_WORKERS = 1
MAX_WORKERS = 16

MAX_CAPTURE_BYTES = 256 * 1024  # 256KB per stream
MAX_ARTIFACT_READ_BYTES = 512 * 1024  # 512KB artifact read cap
MAX_SUITE_FILE_BYTES = 2 * 1024 * 1024  # 2MB suite JSON cap
MAX_REPORT_FILE_BYTES = 16 * 1024 * 1024  # 16MB report JSON cap
MAX_EXCERPT_CHARS = 240
MAX_REASON_CHARS = 240
MAX_REGEX_PATTERN_LEN = 512
MAX_REGEX_REPEAT_BOUND = 1000

VALID_KINDS: Tuple[str, ...] = ("regression", "capability")
VALID_THRESHOLD_KEYS: Tuple[str, ...] = (
    "min_pass_at_k",
    "min_pass_pow_k",
    "min_regression_pass_pow_k",
)
VALID_JSON_TYPES: Tuple[str, ...] = ("str", "int", "float", "bool", "list", "dict", "null")
VALID_JSON_CHECK_OPS: Tuple[str, ...] = (
    "exists",
    "equals",
    "not_equals",
    "in",
    "contains",
    "type",
    "gte",
    "lte",
    "len_gte",
    "len_lte",
)
VALID_GRADER_TYPES: Tuple[str, ...] = (
    "exit_code",
    "stdout_contains",
    "stdout_not_contains",
    "stderr_contains",
    "stderr_not_contains",
    "stdout_regex",
    "stdout_not_regex",
    "stderr_regex",
    "stderr_not_regex",
    "stdout_json",
    "artifact_file",
    "latency_ms",
    "command_grader",
)

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_TEMPLATE_RE = re.compile(r"\{(python|harness_dir|suite_dir|workdir|trial_index)\}")
_DIGITS_RE = re.compile(r"^\d+$")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")

# Defense-in-depth PEM redaction (shared with redact.py: complete, single-line, RFC 1421 encrypted, and short-tail unterminated PEM).
_PEM_COMPLETE_RE = _redact._PEM_COMPLETE_PAT
_PEM_UNTERMINATED_RE = _redact._PEM_UNTERMINATED_PAT
_ORPHAN_PIPE_GRACE_SEC = 0.25

# Minimal safe baseline environment variable allowlist inherited by trial subprocesses.
_SAFE_BASE_ENV_KEYS: Tuple[str, ...] = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
    "TMPDIR",
    "SYSTEMROOT",
    "PATHEXT",
    "WINDIR",
    "COMSPEC",
    "USERPROFILE",
    "TEMP",
    "TMP",
)


# ---------------------------------------------------------------------------
# Fail-closed redaction helpers (Pre-redact, Post-truncate)
# ---------------------------------------------------------------------------

def safe_redact_text(text: Any) -> str:
    """Fail-closed text redaction including complete & unterminated multiline PEM blocks."""
    if text is None:
        return ""
    if isinstance(text, bytes):
        out = text.decode("utf-8", errors="replace")
    elif isinstance(text, str):
        out = text
    else:
        out = str(text)
    if not out:
        return ""
    if "PRIVATE KEY-----" in out:
        out = _PEM_COMPLETE_RE.sub(_redact.REDACTED, out)
        out = _PEM_UNTERMINATED_RE.sub(_redact.REDACTED, out)
    return _redact.redact_text(out)


def safe_redact_obj(obj: Any, _depth: int = 0) -> Any:
    """Recursively redact arbitrary objects using both PEM defense and redact.redact_obj()."""
    if _depth > 32:
        return _redact.REDACTED
    if obj is None or isinstance(obj, (bool, int, float)):
        return obj
    if isinstance(obj, (str, bytes)):
        return safe_redact_text(obj)
    if isinstance(obj, list):
        out_list = [safe_redact_obj(item, _depth + 1) for item in obj]
        return _redact.redact_obj(out_list) if _depth == 0 else out_list
    if isinstance(obj, tuple):
        out_tup = [safe_redact_obj(item, _depth + 1) for item in obj]
        return _redact.redact_obj(out_tup) if _depth == 0 else out_tup
    if isinstance(obj, dict):
        pre: Dict[str, Any] = {}
        for k, v in obj.items():
            key_str = safe_redact_text(k) if isinstance(k, (str, bytes)) else str(k)
            if isinstance(k, str) and _redact._SENSITIVE_KEY_RE.match(k):
                if v is None or isinstance(v, bool):
                    pre[key_str] = v
                elif isinstance(v, (dict, list)):
                    pre[key_str] = safe_redact_obj(v, _depth + 1)
                else:
                    pre[key_str] = _redact.REDACTED
            else:
                pre[key_str] = safe_redact_obj(v, _depth + 1)
        return _redact.redact_obj(pre) if _depth == 0 else pre
    return safe_redact_text(str(obj))


def safe_tail_excerpt(raw_text: Any, max_chars: int = MAX_EXCERPT_CHARS) -> str:
    """Redact full text FIRST, then extract a short tail excerpt."""
    redacted = safe_redact_text(raw_text).rstrip("\r\n")
    if len(redacted) <= max_chars:
        return redacted
    keep = max(0, max_chars - 3)
    return "..." + redacted[-keep:] if keep > 0 else "..."


def safe_head_excerpt(raw_text: Any, max_chars: int = MAX_REASON_CHARS) -> str:
    """Redact full text FIRST, flatten newlines, then truncate head to <= max_chars."""
    redacted = safe_redact_text(raw_text)
    compact = " ".join(redacted.splitlines()).strip()
    if len(compact) <= max_chars:
        return compact
    keep = max(0, max_chars - 3)
    return compact[:keep].rstrip() + "..." if keep > 0 else "..."


# ---------------------------------------------------------------------------
# Core pass@k / pass^k mathematics & latency statistics
# ---------------------------------------------------------------------------

def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_finite_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def compute_pass_at_k(n: int, c: int, k: int) -> float:
    """Unbiased pass@k estimator: probability of >= 1 pass in k samples without replacement."""
    if not (_is_strict_int(n) and _is_strict_int(c) and _is_strict_int(k)):
        raise ValueError("n, c, and k must be integers")
    if n < 1:
        raise ValueError(f"n must be >= 1, got {n}")
    if c < 0 or c > n:
        raise ValueError(f"c must be in [0, {n}], got {c}")
    if k < 1 or k > n:
        raise ValueError(f"k must be in [1, {n}], got {k}")
    if c == 0:
        return 0.0
    if n - c < k:
        return 1.0
    return 1.0 - (math.comb(n - c, k) / math.comb(n, k))


def compute_pass_pow_k(n: int, c: int, k: int) -> float:
    """Consistency pass^k metric: probability of k consecutive passes = (c / n) ** k."""
    if not (_is_strict_int(n) and _is_strict_int(c) and _is_strict_int(k)):
        raise ValueError("n, c, and k must be integers")
    if n < 1:
        raise ValueError(f"n must be >= 1, got {n}")
    if c < 0 or c > n:
        raise ValueError(f"c must be in [0, {n}], got {c}")
    if k < 1 or k > n:
        raise ValueError(f"k must be in [1, {n}], got {k}")
    if c == 0:
        return 0.0
    if c == n:
        return 1.0
    return (c / n) ** k


def compute_latency_stats(durations_ms: Sequence[float]) -> Dict[str, float]:
    """Compute min_ms, p50_ms (median), and max_ms rounded to 2 decimal places."""
    if not durations_ms:
        return {"min_ms": 0.0, "p50_ms": 0.0, "max_ms": 0.0}
    vals = [float(x) for x in durations_ms]
    return {
        "min_ms": round(min(vals), 2),
        "p50_ms": round(float(statistics.median(vals)), 2),
        "max_ms": round(max(vals), 2),
    }


# ---------------------------------------------------------------------------
# Linear / safe regex validator
# ---------------------------------------------------------------------------

def _parse_brace_quantifier(pattern: str, idx: int) -> Optional[Tuple[int, int, Optional[int]]]:
    """If pattern[idx:] starts with {m} or {m,} or {m,n}, return (end_idx, m, n_or_None)."""
    if idx >= len(pattern) or pattern[idx] != "{":
        return None
    m = re.match(r"\{(\d+)(?:,(\d*))?\}", pattern[idx:])
    if not m:
        return None
    low = int(m.group(1))
    if m.group(2) is None:
        high: Optional[int] = low
    elif m.group(2) == "":
        high = None
    else:
        high = int(m.group(2))
    return idx + m.end(), low, high


def validate_safe_regex(pattern: Any, ignore_case: bool = False) -> re.Pattern[str]:
    """Validate regex length, reject backreferences & nested quantifiers, and compile safely."""
    if not isinstance(pattern, str) or not pattern:
        raise ValueError("regex pattern must be a non-empty string")
    if len(pattern) > MAX_REGEX_PATTERN_LEN:
        raise ValueError(f"regex pattern exceeds max length {MAX_REGEX_PATTERN_LEN}")
    if not isinstance(ignore_case, bool):
        raise ValueError("ignore_case must be a boolean")

    # Reject named backreferences (?P=name)
    if "(?P=" in pattern:
        raise ValueError("regex backreferences ((?P=...)) are not permitted")

    in_char_class = False
    # Stack of [has_variable_repeat, has_alternation] per enclosing group
    group_stack: List[List[bool]] = []
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            if i + 1 < n:
                nxt = pattern[i + 1]
                if not in_char_class and nxt.isdigit() and nxt != "0":
                    raise ValueError(f"regex backreference \\{nxt} is not permitted")
                i += 2
                continue
            i += 1
            continue

        if in_char_class:
            if ch == "]":
                in_char_class = False
            i += 1
            continue

        if ch == "[":
            in_char_class = True
            # Handle leading ] or ^] inside character class
            if i + 1 < n and pattern[i + 1] == "^":
                i += 2
            else:
                i += 1
            if i < n and pattern[i] == "]":
                i += 1
            continue

        if ch == "(":
            group_stack.append([False, False])
            i += 1
            continue

        if ch == "|":
            if group_stack:
                group_stack[-1][1] = True
            i += 1
            continue

        if ch == ")":
            if group_stack:
                inner_had_repeat, inner_had_alt = group_stack.pop()
            else:
                inner_had_repeat, inner_had_alt = False, False
            i += 1
            # Inspect quantifier immediately following ')'
            outer_is_repeat = False
            if i < n and pattern[i] in ("+", "*"):
                outer_is_repeat = True
            elif i < n and pattern[i] == "{":
                parsed = _parse_brace_quantifier(pattern, i)
                if parsed is not None:
                    _, low, high = parsed
                    if low > MAX_REGEX_REPEAT_BOUND or (high is not None and high > MAX_REGEX_REPEAT_BOUND):
                        raise ValueError(f"regex quantifier bound exceeds {MAX_REGEX_REPEAT_BOUND}")
                    if high is None or high > 3 or low > 3:
                        outer_is_repeat = True
            if inner_had_repeat and outer_is_repeat:
                raise ValueError("nested quantifiers in regex pattern are rejected (ReDoS guard)")
            if inner_had_alt and outer_is_repeat:
                raise ValueError("repeated alternation group in regex pattern is rejected (ReDoS guard)")
            if group_stack:
                if inner_had_repeat or outer_is_repeat:
                    group_stack[-1][0] = True
                if inner_had_alt:
                    group_stack[-1][1] = True
            continue

        if ch in ("+", "*"):
            if group_stack:
                group_stack[-1][0] = True
            i += 1
            continue

        if ch == "{":
            parsed = _parse_brace_quantifier(pattern, i)
            if parsed is not None:
                end_idx, low, high = parsed
                if low > MAX_REGEX_REPEAT_BOUND or (high is not None and high > MAX_REGEX_REPEAT_BOUND):
                    raise ValueError(f"regex quantifier bound exceeds {MAX_REGEX_REPEAT_BOUND}")
                # Only variable-length repetition (unbounded or high > low) creates inner backtracking
                if group_stack and (high is None or high > low):
                    group_stack[-1][0] = True
                i = end_idx
                continue

        i += 1

    flags = re.IGNORECASE if ignore_case else 0
    try:
        return re.compile(pattern, flags=flags)
    except re.error as exc:
        raise ValueError(f"invalid regex pattern: {exc}") from exc


# ---------------------------------------------------------------------------
# Path & output safety helpers
# ---------------------------------------------------------------------------

def _validate_relative_subpath(rel_path: Any, field_name: str) -> str:
    """Validate that rel_path is a clean relative subpath without traversal or absolute prefixes."""
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise ValueError(f"{field_name} must be a non-empty relative path string")
    if "\x00" in rel_path:
        raise ValueError(f"{field_name} contains NUL byte")
    if rel_path.startswith(("/", "\\", "~")) or _WIN_DRIVE_RE.match(rel_path):
        raise ValueError(f"{field_name} must be a relative path inside workdir: {rel_path!r}")
    norm = rel_path.replace("\\", "/")
    parts = [p for p in norm.split("/") if p != ""]
    if not parts or all(p == "." for p in parts):
        raise ValueError(f"{field_name} must point to a file inside workdir: {rel_path!r}")
    if any(p == ".." for p in parts):
        raise ValueError(f"{field_name} must not contain '..' traversal: {rel_path!r}")
    return norm


def validate_safe_out_path(out_path: Union[str, Path]) -> Path:
    """Refuse symlinks, non-OS ancestor symlinks, ~/.claude/skills/, and ~/.claude/settings*.json (case-insensitive safe)."""
    return _redact.refuse_protected_claude_path(out_path, check_settings=True, label="eval report")


def validate_safe_input_file(path: Union[str, Path], max_bytes: int) -> Path:
    """Validate an input JSON file path: no symlinks/ancestor symlinks, regular file, size capped."""
    raw = Path(path).expanduser()
    if raw.is_symlink():
        raise ValueError(f"Refusing symlink input file: {path}")
    norm = _redact.check_no_non_os_symlinks(raw)
    if not norm.exists():
        raise ValueError(f"Input file not found: {path}")
    if not norm.is_file():
        raise ValueError(f"Input path is not a regular file: {path}")
    try:
        size = norm.stat().st_size
    except OSError as exc:
        raise ValueError(f"Unable to stat input file {path}: {exc}") from exc
    if size > max_bytes:
        raise ValueError(f"Input file exceeds size cap ({max_bytes} bytes): {path}")
    return norm


def _resolve_safe_runner_cwd(
    cwd_str: Optional[str],
    workdir: Path,
    harness_dir: Path,
    suite_dir: Path,
) -> Path:
    """Resolve and validate runner cwd against {workdir}, {harness_dir}, or {suite_dir}."""
    if not cwd_str or not cwd_str.strip():
        return workdir
    if "\x00" in cwd_str:
        raise ValueError("runner.cwd contains NUL byte")
    raw = Path(cwd_str).expanduser()
    if not raw.is_absolute():
        safe = _redact.ensure_safe_path(workdir, raw)
        _redact.check_no_non_os_symlinks(safe)
        if not safe.is_dir():
            raise ValueError(f"runner.cwd directory does not exist: {cwd_str}")
        return safe

    norm = _redact.check_no_non_os_symlinks(raw)
    for allowed_root in (workdir, harness_dir, suite_dir):
        try:
            safe = _redact.ensure_safe_path(allowed_root, norm)
            if safe.is_dir():
                return safe
        except ValueError:
            continue
    raise ValueError(
        "runner.cwd must resolve inside {workdir}, {harness_dir}, or {suite_dir} and exist"
    )


# ---------------------------------------------------------------------------
# Template substitution & minimal safe environment
# ---------------------------------------------------------------------------

def substitute_templates(text: str, ctx: Dict[str, str]) -> str:
    """Single-pass exact placeholder substitution leaving JSON braces intact."""
    return _TEMPLATE_RE.sub(lambda m: ctx[m.group(1)], text)


def build_minimal_safe_env(
    extra_env: Optional[Dict[str, str]],
    ctx: Dict[str, str],
) -> Dict[str, str]:
    """Construct minimal safe environment without inheriting parent secrets or ECC overrides."""
    env: Dict[str, str] = {}
    for key in _SAFE_BASE_ENV_KEYS:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    env.setdefault("PATH", os.defpath)
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra_env:
        for k, v in extra_env.items():
            env[k] = substitute_templates(v, ctx)
    return env


# ---------------------------------------------------------------------------
# JSON dot-path & checks
# ---------------------------------------------------------------------------

def _json_equals(a: Any, b: Any) -> bool:
    """JSON equality that strictly distinguishes bool from int/float."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a is b
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    if type(a) is not type(b):
        return False
    if isinstance(a, list):
        return len(a) == len(b) and all(_json_equals(x, y) for x, y in zip(a, b))
    if isinstance(a, dict):
        if a.keys() != b.keys():
            return False
        return all(_json_equals(a[k], b[k]) for k in a)
    return bool(a == b)


def _json_type_name(val: Any) -> str:
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "bool"
    if isinstance(val, int):
        return "int"
    if isinstance(val, float):
        return "float"
    if isinstance(val, str):
        return "str"
    if isinstance(val, list):
        return "list"
    if isinstance(val, dict):
        return "dict"
    return type(val).__name__


def resolve_dot_path(obj: Any, path: str) -> Tuple[bool, Any]:
    """Resolve dot-separated JSON path supporting dict keys and list indices (e.g. a.b.0.c)."""
    if path in ("", "$"):
        return True, obj
    cur = obj
    for seg in path.split("."):
        if isinstance(cur, dict):
            if seg in cur:
                cur = cur[seg]
            else:
                return False, None
        elif isinstance(cur, list):
            if _DIGITS_RE.fullmatch(seg):
                idx = int(seg)
                if 0 <= idx < len(cur):
                    cur = cur[idx]
                else:
                    return False, None
            else:
                return False, None
        else:
            return False, None
    return True, cur


def validate_json_checks_schema(checks: Any, prefix: str) -> List[str]:
    """Statically validate a `stdout_json.checks` or `artifact_file.json_checks` list."""
    errors: List[str] = []
    if not isinstance(checks, list):
        return [f"{prefix} must be a list of check objects"]
    if not checks:
        return [f"{prefix} must contain at least one check"]

    allowed_keys = set(VALID_JSON_CHECK_OPS) | {"path"}
    for idx, chk in enumerate(checks):
        cpre = f"{prefix}[{idx}]"
        if not isinstance(chk, dict):
            errors.append(f"{cpre} must be an object")
            continue
        unknown = sorted(set(chk.keys()) - allowed_keys)
        if unknown:
            errors.append(f"{cpre} has unknown keys: {', '.join(unknown)}")
        if "path" not in chk or not isinstance(chk["path"], str):
            errors.append(f"{cpre}.path must be a string")
        ops_present = [op for op in VALID_JSON_CHECK_OPS if op in chk]
        if not ops_present:
            errors.append(f"{cpre} must specify at least one check operator ({', '.join(VALID_JSON_CHECK_OPS)})")
            continue

        if "exists" in chk and not isinstance(chk["exists"], bool):
            errors.append(f"{cpre}.exists must be a boolean")
        if "in" in chk and not isinstance(chk["in"], list):
            errors.append(f"{cpre}.in must be a list")
        if "type" in chk and (not isinstance(chk["type"], str) or chk["type"] not in VALID_JSON_TYPES):
            errors.append(f"{cpre}.type must be one of {', '.join(VALID_JSON_TYPES)}")
        for num_op in ("gte", "lte"):
            if num_op in chk and not _is_finite_number(chk[num_op]):
                errors.append(f"{cpre}.{num_op} must be a finite number")
        for len_op in ("len_gte", "len_lte"):
            if len_op in chk and (not _is_strict_int(chk[len_op]) or chk[len_op] < 0):
                errors.append(f"{cpre}.{len_op} must be a non-negative integer")
        if "equals" in chk and isinstance(chk["equals"], float) and not math.isfinite(chk["equals"]):
            errors.append(f"{cpre}.equals must be finite")
        if "not_equals" in chk and isinstance(chk["not_equals"], float) and not math.isfinite(chk["not_equals"]):
            errors.append(f"{cpre}.not_equals must be finite")
    return errors


def evaluate_json_checks(obj: Any, checks: Sequence[Dict[str, Any]]) -> Tuple[bool, str]:
    """Evaluate a list of JSON dot-path checks against parsed JSON object `obj`."""
    failures: List[str] = []
    for idx, chk in enumerate(checks):
        path = str(chk.get("path", ""))
        found, val = resolve_dot_path(obj, path)

        if "exists" in chk:
            want_exists = bool(chk["exists"])
            if found != want_exists:
                failures.append(f"check[{idx}] path={path!r} exists={found} expected {want_exists}")
                continue
            if not want_exists:
                continue

        need_present_ops = [op for op in VALID_JSON_CHECK_OPS if op != "exists" and op in chk]
        if need_present_ops and not found:
            failures.append(f"check[{idx}] path={path!r} not found")
            continue

        if "type" in chk:
            actual_t = _json_type_name(val)
            want_t = str(chk["type"])
            if actual_t != want_t:
                failures.append(f"check[{idx}] path={path!r} type={actual_t} expected {want_t}")

        if "equals" in chk:
            if not _json_equals(val, chk["equals"]):
                failures.append(
                    f"check[{idx}] path={path!r} value={safe_head_excerpt(repr(val), 60)} "
                    f"!= {safe_head_excerpt(repr(chk['equals']), 60)}"
                )

        if "not_equals" in chk:
            if _json_equals(val, chk["not_equals"]):
                failures.append(
                    f"check[{idx}] path={path!r} unexpectedly equaled {safe_head_excerpt(repr(chk['not_equals']), 60)}"
                )

        if "in" in chk:
            allowed = chk["in"]
            if not any(_json_equals(val, item) for item in allowed):
                failures.append(
                    f"check[{idx}] path={path!r} value={safe_head_excerpt(repr(val), 60)} not in allowed list"
                )

        if "contains" in chk:
            needle = chk["contains"]
            matched = False
            if isinstance(val, str) and isinstance(needle, str):
                matched = needle in val
            elif isinstance(val, list):
                matched = any(_json_equals(elem, needle) for elem in val)
            elif isinstance(val, dict) and isinstance(needle, str):
                matched = needle in val
            if not matched:
                failures.append(
                    f"check[{idx}] path={path!r} does not contain {safe_head_excerpt(repr(needle), 60)}"
                )

        if "gte" in chk:
            if not _is_finite_number(val) or val < chk["gte"]:
                failures.append(
                    f"check[{idx}] path={path!r} value={safe_head_excerpt(repr(val), 60)} < gte {chk['gte']}"
                )

        if "lte" in chk:
            if not _is_finite_number(val) or val > chk["lte"]:
                failures.append(
                    f"check[{idx}] path={path!r} value={safe_head_excerpt(repr(val), 60)} > lte {chk['lte']}"
                )

        if "len_gte" in chk:
            if not isinstance(val, (str, list, dict)) or len(val) < chk["len_gte"]:
                actual_len = len(val) if isinstance(val, (str, list, dict)) else "N/A"
                failures.append(f"check[{idx}] path={path!r} len={actual_len} < len_gte {chk['len_gte']}")

        if "len_lte" in chk:
            if not isinstance(val, (str, list, dict)) or len(val) > chk["len_lte"]:
                actual_len = len(val) if isinstance(val, (str, list, dict)) else "N/A"
                failures.append(f"check[{idx}] path={path!r} len={actual_len} > len_lte {chk['len_lte']}")

    if failures:
        return False, safe_head_excerpt("; ".join(failures))
    return True, f"all {len(checks)} JSON check(s) passed"


# ---------------------------------------------------------------------------
# Suite schema validation
# ---------------------------------------------------------------------------

def _validate_grader_schema(grader: Any, prefix: str) -> List[str]:
    errors: List[str] = []
    if not isinstance(grader, dict):
        return [f"{prefix} must be an object"]

    gtype = grader.get("type")
    if not isinstance(gtype, str) or gtype not in VALID_GRADER_TYPES:
        return [f"{prefix}.type must be one of {', '.join(VALID_GRADER_TYPES)}"]

    if "shell" in grader:
        errors.append(f"{prefix}.shell is forbidden (shell=True is never permitted)")

    if gtype == "exit_code":
        exp = grader.get("expected")
        if _is_strict_int(exp):
            pass
        elif isinstance(exp, list) and exp and all(_is_strict_int(x) for x in exp):
            pass
        else:
            errors.append(f"{prefix}.expected must be an int or non-empty list of ints")

    elif gtype in ("stdout_contains", "stdout_not_contains", "stderr_contains", "stderr_not_contains"):
        val = grader.get("value")
        if not isinstance(val, str) or not val:
            errors.append(f"{prefix}.value must be a non-empty string")
        if "ignore_case" in grader and not isinstance(grader["ignore_case"], bool):
            errors.append(f"{prefix}.ignore_case must be a boolean")

    elif gtype in ("stdout_regex", "stdout_not_regex", "stderr_regex", "stderr_not_regex"):
        pat = grader.get("pattern")
        ic = grader.get("ignore_case", False)
        if not isinstance(ic, bool):
            errors.append(f"{prefix}.ignore_case must be a boolean")
        else:
            try:
                validate_safe_regex(pat, ignore_case=ic)
            except ValueError as exc:
                errors.append(f"{prefix}.pattern invalid: {exc}")

    elif gtype == "stdout_json":
        errors.extend(validate_json_checks_schema(grader.get("checks"), f"{prefix}.checks"))

    elif gtype == "artifact_file":
        try:
            _validate_relative_subpath(grader.get("path"), f"{prefix}.path")
        except ValueError as exc:
            errors.append(str(exc))
        exists_val = grader.get("exists", True)
        if not isinstance(exists_val, bool):
            errors.append(f"{prefix}.exists must be a boolean")
        for list_field in ("contains", "not_contains"):
            if list_field in grader:
                items = grader[list_field]
                if not isinstance(items, list) or not all(isinstance(s, str) and s for s in items):
                    errors.append(f"{prefix}.{list_field} must be a list of non-empty strings")
        if "json_checks" in grader:
            errors.extend(validate_json_checks_schema(grader["json_checks"], f"{prefix}.json_checks"))
        if exists_val is False and any(k in grader for k in ("contains", "not_contains", "json_checks")):
            errors.append(f"{prefix} cannot combine exists=false with content checks")

    elif gtype == "latency_ms":
        max_ms = grader.get("max_ms")
        if not _is_finite_number(max_ms) or max_ms <= 0:
            errors.append(f"{prefix}.max_ms must be a positive finite number")

    elif gtype == "command_grader":
        argv = grader.get("argv")
        if (
            not isinstance(argv, list)
            or not argv
            or not all(isinstance(tok, str) for tok in argv)
            or not argv[0].strip()
        ):
            errors.append(f"{prefix}.argv must be a non-empty list of strings (shell=False)")
        elif any("\x00" in tok for tok in argv):
            errors.append(f"{prefix}.argv must not contain NUL bytes")
        if "timeout_sec" in grader and grader["timeout_sec"] is not None:
            tsec = grader["timeout_sec"]
            if not _is_finite_number(tsec) or not (MIN_TIMEOUT_SEC <= float(tsec) <= MAX_COMMAND_GRADER_TIMEOUT_SEC):
                errors.append(
                    f"{prefix}.timeout_sec must be a finite number in [{MIN_TIMEOUT_SEC}, {MAX_COMMAND_GRADER_TIMEOUT_SEC}]"
                )

    return errors


def validate_suite_dict(data: Any) -> Tuple[bool, List[str], Optional[Dict[str, Any]]]:
    """Validate a parsed eval suite dictionary and return (valid, errors, normalized_suite)."""
    errors: List[str] = []
    if not isinstance(data, dict):
        return False, ["suite root must be a JSON object"], None

    suite_id = data.get("suite_id")
    if not isinstance(suite_id, str) or not _SAFE_ID_RE.fullmatch(suite_id):
        errors.append(
            "suite_id is required and must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"
        )

    if "description" in data and data["description"] is not None and not isinstance(data["description"], str):
        errors.append("description must be a string")

    default_trials = data.get("default_trials", DEFAULT_TRIALS)
    if not _is_strict_int(default_trials) or not (MIN_TRIALS <= default_trials <= MAX_TRIALS):
        errors.append(f"default_trials must be an integer in [{MIN_TRIALS}, {MAX_TRIALS}]")

    default_timeout = data.get("default_timeout_sec", DEFAULT_TIMEOUT_SEC)
    if not _is_finite_number(default_timeout) or not (MIN_TIMEOUT_SEC <= float(default_timeout) <= MAX_TIMEOUT_SEC):
        errors.append(f"default_timeout_sec must be a finite number in [{MIN_TIMEOUT_SEC}, {MAX_TIMEOUT_SEC}]")

    thresholds = data.get("thresholds", {})
    if thresholds is None:
        thresholds = {}
    if not isinstance(thresholds, dict):
        errors.append("thresholds must be an object")
    else:
        unknown_th = sorted(set(thresholds.keys()) - set(VALID_THRESHOLD_KEYS))
        if unknown_th:
            errors.append(f"thresholds contains unknown key(s): {', '.join(unknown_th)}")
        for th_key in VALID_THRESHOLD_KEYS:
            if th_key in thresholds:
                v = thresholds[th_key]
                if not _is_finite_number(v) or not (0.0 <= float(v) <= 1.0):
                    errors.append(f"thresholds.{th_key} must be a finite number in [0.0, 1.0]")

    cases = data.get("cases")
    if not isinstance(cases, list) or not cases:
        errors.append("cases is required and must be a non-empty list")
    else:
        seen_ids: Set[str] = set()
        for idx, case in enumerate(cases):
            cpre = f"cases[{idx}]"
            if not isinstance(case, dict):
                errors.append(f"{cpre} must be an object")
                continue

            cid = case.get("id")
            if not isinstance(cid, str) or not _SAFE_ID_RE.fullmatch(cid):
                errors.append(f"{cpre}.id is required and must match ^[A-Za-z0-9][A-Za-z0-9._-]{{0,127}}$")
            elif cid in seen_ids:
                errors.append(f"{cpre}.id duplicates existing case id {cid!r}")
            else:
                seen_ids.add(cid)

            kind = case.get("kind", "regression")
            if not isinstance(kind, str) or kind not in VALID_KINDS:
                errors.append(f"{cpre}.kind must be one of {', '.join(VALID_KINDS)}")

            if "description" in case and case["description"] is not None and not isinstance(case["description"], str):
                errors.append(f"{cpre}.description must be a string")

            if "trials" in case and case["trials"] is not None:
                ct = case["trials"]
                if not _is_strict_int(ct) or not (MIN_TRIALS <= ct <= MAX_TRIALS):
                    errors.append(f"{cpre}.trials must be an integer in [{MIN_TRIALS}, {MAX_TRIALS}]")

            runner = case.get("runner")
            if not isinstance(runner, dict):
                errors.append(f"{cpre}.runner is required and must be an object")
            else:
                if "shell" in runner:
                    errors.append(f"{cpre}.runner.shell is forbidden (shell=True is never permitted)")
                rtype = runner.get("type")
                if rtype != "argv":
                    errors.append(f"{cpre}.runner.type must be 'argv' (got {rtype!r})")
                argv = runner.get("argv")
                if (
                    not isinstance(argv, list)
                    or not argv
                    or not all(isinstance(tok, str) for tok in argv)
                    or not argv[0].strip()
                ):
                    errors.append(f"{cpre}.runner.argv must be a non-empty list of strings")
                elif any("\x00" in tok for tok in argv):
                    errors.append(f"{cpre}.runner.argv must not contain NUL bytes")
                if "stdin" in runner and runner["stdin"] is not None and not isinstance(runner["stdin"], str):
                    errors.append(f"{cpre}.runner.stdin must be a string")
                if "env" in runner and runner["env"] is not None:
                    renv = runner["env"]
                    if not isinstance(renv, dict):
                        errors.append(f"{cpre}.runner.env must be an object of string key/values")
                    else:
                        for ek, ev in renv.items():
                            if not isinstance(ek, str) or not ek or "=" in ek or "\x00" in ek:
                                errors.append(f"{cpre}.runner.env has invalid key {ek!r}")
                            if not isinstance(ev, str) or "\x00" in ev:
                                errors.append(f"{cpre}.runner.env[{ek!r}] must be a string without NUL bytes")
                if "cwd" in runner and runner["cwd"] is not None:
                    rcwd = runner["cwd"]
                    if not isinstance(rcwd, str) or not rcwd.strip() or "\x00" in rcwd:
                        errors.append(f"{cpre}.runner.cwd must be a non-empty string without NUL bytes")
                    elif ".." in Path(rcwd.replace("\\", "/")).parts:
                        errors.append(f"{cpre}.runner.cwd must not contain '..' traversal")
                if "timeout_sec" in runner and runner["timeout_sec"] is not None:
                    rt = runner["timeout_sec"]
                    if not _is_finite_number(rt) or not (MIN_TIMEOUT_SEC <= float(rt) <= MAX_TIMEOUT_SEC):
                        errors.append(
                            f"{cpre}.runner.timeout_sec must be a finite number in [{MIN_TIMEOUT_SEC}, {MAX_TIMEOUT_SEC}]"
                        )
                if "setup_files" in runner and runner["setup_files"] is not None:
                    sf = runner["setup_files"]
                    if not isinstance(sf, dict):
                        errors.append(f"{cpre}.runner.setup_files must be an object mapping relative path -> content")
                    else:
                        for sf_path, sf_content in sf.items():
                            try:
                                _validate_relative_subpath(sf_path, f"{cpre}.runner.setup_files key")
                            except ValueError as exc:
                                errors.append(str(exc))
                            if not isinstance(sf_content, str):
                                errors.append(f"{cpre}.runner.setup_files[{sf_path!r}] content must be a string")

            graders = case.get("graders")
            if not isinstance(graders, list) or not graders:
                errors.append(f"{cpre}.graders is required and must be a non-empty list")
            else:
                for gidx, g in enumerate(graders):
                    errors.extend(_validate_grader_schema(g, f"{cpre}.graders[{gidx}]"))

    if errors:
        return False, errors, None

    normalized = {
        "suite_id": str(suite_id),
        "description": str(data.get("description") or ""),
        "default_trials": int(default_trials),
        "default_timeout_sec": float(default_timeout),
        "thresholds": {k: float(thresholds[k]) for k in VALID_THRESHOLD_KEYS if k in thresholds},
        "cases": list(cases),
    }
    return True, [], normalized


def validate_suite_file(suite_path: Union[str, Path]) -> Dict[str, Any]:
    """Read and statically validate a suite JSON file."""
    path_str = str(suite_path)
    try:
        safe_path = validate_safe_input_file(suite_path, MAX_SUITE_FILE_BYTES)
    except ValueError as exc:
        return {
            "schema_version": SCHEMA_VERSION,
            "suite_path": safe_redact_text(path_str),
            "valid": False,
            "suite_id": None,
            "case_count": 0,
            "errors": [safe_redact_text(str(exc))],
        }

    try:
        raw_text = safe_path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return {
            "schema_version": SCHEMA_VERSION,
            "suite_path": safe_redact_text(str(safe_path)),
            "valid": False,
            "suite_id": None,
            "case_count": 0,
            "errors": [safe_redact_text(f"Failed to parse suite JSON: {exc}")],
        }

    valid, errors, normalized = validate_suite_dict(data)
    return {
        "schema_version": SCHEMA_VERSION,
        "suite_path": safe_redact_text(str(safe_path)),
        "valid": valid,
        "suite_id": normalized["suite_id"] if normalized else None,
        "case_count": len(normalized["cases"]) if normalized else 0,
        "default_trials": normalized["default_trials"] if normalized else None,
        "default_timeout_sec": normalized["default_timeout_sec"] if normalized else None,
        "errors": [safe_redact_text(e) for e in errors],
        "_normalized": normalized,
        "_resolved_path": safe_path,
    }


def _public_validate_result(res: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in res.items() if not k.startswith("_")}


# ---------------------------------------------------------------------------
# Subprocess execution with byte cap & timeout isolation (shell=False ONLY)
# ---------------------------------------------------------------------------

def _read_stream_capped(stream: Any, limit: int, out_box: Dict[str, Any]) -> None:
    """Drain a pipe stream concurrently while storing at most `limit` bytes."""
    buf = bytearray()
    truncated = False
    try:
        while True:
            chunk = stream.read(8192)
            if not chunk:
                break
            rem = limit - len(buf)
            if rem > 0:
                buf.extend(chunk[:rem])
                if len(chunk) > rem:
                    truncated = True
            else:
                truncated = True
    except (OSError, ValueError):
        pass
    finally:
        out_box["bytes"] = bytes(buf)
        out_box["truncated"] = truncated


def _write_stdin_safe(stream: Any, data: bytes) -> None:
    try:
        if data:
            stream.write(data)
            stream.flush()
    except (BrokenPipeError, OSError, ValueError):
        pass
    finally:
        try:
            stream.close()
        except (OSError, ValueError):
            pass


def _build_popen_kwargs() -> Dict[str, Any]:
    """Return platform-appropriate process-group isolation kwargs for subprocess.Popen."""
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        return {"creationflags": flags} if flags else {}
    return {"start_new_session": (os.name == "posix")}


def _kill_process_tree(proc: subprocess.Popen[bytes], pgid: Optional[int] = None) -> None:
    """Terminate process and its POSIX process group (or Windows process) safely."""
    target_pgid = pgid if pgid is not None else proc.pid
    try:
        if os.name == "posix" and hasattr(os, "killpg"):
            os.killpg(target_pgid, signal.SIGKILL)
        else:
            proc.kill()
            try:
                proc.wait(timeout=5.0)
            except (subprocess.TimeoutExpired, OSError):
                pass
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
            if os.name == "nt":
                try:
                    proc.wait(timeout=5.0)
                except (subprocess.TimeoutExpired, OSError):
                    pass
        except OSError:
            pass


def _join_threads_until(threads: Sequence[threading.Thread], budget_sec: float) -> None:
    """Join threads up to a shared monotonic deadline budget."""
    deadline = time.monotonic() + max(0.0, budget_sec)
    for th in threads:
        if not th.is_alive():
            continue
        rem = deadline - time.monotonic()
        th.join(timeout=max(0.0, rem))


def _run_subprocess_capped(
    argv: List[str],
    *,
    cwd: Path,
    env: Dict[str, str],
    stdin_text: Optional[str],
    timeout_sec: float,
    max_bytes: int = MAX_CAPTURE_BYTES,
) -> Dict[str, Any]:
    """Execute argv with shell=False, capped stdout/stderr, and safe timeout/orphan cleanup."""
    if not isinstance(argv, list) or not argv or not all(isinstance(x, str) for x in argv):
        raise ValueError("argv must be a non-empty list of strings")

    t0 = time.monotonic()
    stdin_mode = subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL
    try:
        proc = subprocess.Popen(
            argv,
            stdin=stdin_mode,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(cwd),
            env=env,
            shell=False,
            **_build_popen_kwargs(),
        )
    except (OSError, ValueError) as exc:
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
        return {
            "exit_code": None,
            "timed_out": False,
            "launch_error": safe_head_excerpt(f"Process launch failed: {exc}"),
            "stdout": "",
            "stderr": "",
            "stdout_truncated": False,
            "stderr_truncated": False,
            "duration_ms": elapsed_ms,
        }

    pgid = proc.pid
    stdout_box: Dict[str, Any] = {"bytes": b"", "truncated": False}
    stderr_box: Dict[str, Any] = {"bytes": b"", "truncated": False}
    pipe_threads: List[Tuple[Any, threading.Thread]] = []
    reader_threads: List[threading.Thread] = []
    writer_thread: Optional[threading.Thread] = None

    if proc.stdout is not None:
        t_out = threading.Thread(
            target=_read_stream_capped,
            args=(proc.stdout, max_bytes, stdout_box),
            daemon=True,
        )
        t_out.start()
        reader_threads.append(t_out)
        pipe_threads.append((proc.stdout, t_out))

    if proc.stderr is not None:
        t_err = threading.Thread(
            target=_read_stream_capped,
            args=(proc.stderr, max_bytes, stderr_box),
            daemon=True,
        )
        t_err.start()
        reader_threads.append(t_err)
        pipe_threads.append((proc.stderr, t_err))

    if stdin_text is not None and proc.stdin is not None:
        stdin_bytes = stdin_text.encode("utf-8", errors="replace")
        writer_thread = threading.Thread(
            target=_write_stdin_safe,
            args=(proc.stdin, stdin_bytes),
            daemon=True,
        )
        writer_thread.start()
        pipe_threads.append((proc.stdin, writer_thread))

    timed_out = False
    exit_code: Optional[int] = None
    try:
        exit_code = proc.wait(timeout=timeout_sec)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_process_tree(proc, pgid)
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            pass
    finally:
        all_io_threads = list(reader_threads) + ([writer_thread] if writer_thread is not None else [])
        _join_threads_until(all_io_threads, _ORPHAN_PIPE_GRACE_SEC)
        # If any reader/writer thread is still blocked after parent exit, an orphan child in the
        # trial's process group still holds pipe FDs open -> kill the process group immediately.
        if any(th.is_alive() for th in all_io_threads):
            _kill_process_tree(proc, pgid)
            _join_threads_until(all_io_threads, 2.0)

        # Only close each pipe once its owning I/O thread has exited (avoids CPython buffer close race).
        for pipe, th in pipe_threads:
            if pipe is not None and not th.is_alive():
                try:
                    pipe.close()
                except (OSError, ValueError):
                    pass
        if proc.stdin is not None and writer_thread is None:
            try:
                proc.stdin.close()
            except (OSError, ValueError):
                pass

    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
    stdout_str = stdout_box["bytes"].decode("utf-8", errors="replace")
    stderr_str = stderr_box["bytes"].decode("utf-8", errors="replace")
    return {
        "exit_code": exit_code,
        "timed_out": timed_out,
        "launch_error": None,
        "stdout": stdout_str,
        "stderr": stderr_str,
        "stdout_truncated": bool(stdout_box["truncated"]),
        "stderr_truncated": bool(stderr_box["truncated"]),
        "duration_ms": elapsed_ms,
    }


# ---------------------------------------------------------------------------
# Grader execution (all 7 deterministic families)
# ---------------------------------------------------------------------------

def _read_artifact_file_safe(workdir: Path, rel_path: str) -> Tuple[Optional[str], Optional[str], bool]:
    """Safely validate and read an artifact file inside workdir.

    Uses pre-open `os.lstat` + `O_NONBLOCK | O_NOFOLLOW` + post-open `os.fstat` to prevent
    symlink escapes and permanent deadlocks on FIFOs / special files.
    Returns (text_or_None, security_or_io_error_or_None, file_exists_bool).
    """
    try:
        norm_rel = _validate_relative_subpath(rel_path, "artifact_file.path")
        target = _redact.ensure_safe_path(workdir, norm_rel)
        _redact.check_no_non_os_symlinks(target)
    except ValueError as exc:
        return None, safe_head_excerpt(f"artifact_file security block: {exc}"), False

    try:
        lst = os.lstat(str(target))
    except FileNotFoundError:
        return None, None, False
    except OSError as exc:
        return None, safe_head_excerpt(f"artifact_file stat failed: {exc}"), False

    if stat.S_ISLNK(lst.st_mode):
        return None, safe_head_excerpt(f"artifact_file refused symlink: {norm_rel}"), False
    if not stat.S_ISREG(lst.st_mode):
        return None, safe_head_excerpt(f"artifact_file is not a regular file: {norm_rel}"), False

    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    try:
        fd = os.open(str(target), flags)
    except OSError as exc:
        return None, safe_head_excerpt(f"artifact_file open refused: {exc}"), False

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            return None, safe_head_excerpt(f"artifact_file is not a regular file: {norm_rel}"), False
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read(MAX_ARTIFACT_READ_BYTES)
    except OSError as exc:
        return None, safe_head_excerpt(f"artifact_file read failed: {exc}"), True

    return raw.decode("utf-8", errors="replace"), None, True


def _evaluate_single_grader(
    grader: Dict[str, Any],
    *,
    case_id: str,
    trial_index: int,
    run_res: Dict[str, Any],
    workdir: Path,
    ctx: Dict[str, str],
) -> Dict[str, Any]:
    gtype = str(grader["type"])
    exit_code = run_res["exit_code"]
    timed_out = bool(run_res["timed_out"])
    launch_error = run_res["launch_error"]
    stdout = str(run_res["stdout"])
    stderr = str(run_res["stderr"])
    duration_ms = float(run_res["duration_ms"])

    if launch_error:
        return {"type": gtype, "passed": False, "reason": safe_head_excerpt(launch_error)}

    if gtype == "exit_code":
        exp = grader["expected"]
        expected_list = [exp] if _is_strict_int(exp) else list(exp)
        if timed_out:
            return {"type": gtype, "passed": False, "reason": "trial timed out before exiting"}
        ok = exit_code in expected_list
        reason = (
            f"exit_code={exit_code} matched {expected_list}"
            if ok
            else f"exit_code={exit_code} not in expected {expected_list}"
        )
        return {"type": gtype, "passed": ok, "reason": safe_head_excerpt(reason)}

    if gtype in ("stdout_contains", "stdout_not_contains", "stderr_contains", "stderr_not_contains"):
        needle = str(grader["value"])
        ignore_case = bool(grader.get("ignore_case", False))
        stream_name = "stdout" if gtype.startswith("stdout_") else "stderr"
        haystack = stdout if stream_name == "stdout" else stderr
        found = (needle.lower() in haystack.lower()) if ignore_case else (needle in haystack)
        want_present = gtype.endswith("_contains") and not gtype.endswith("_not_contains")
        ok = found if want_present else (not found)
        masked_needle = safe_head_excerpt(needle, 80)
        if want_present:
            reason = (
                f"{stream_name} contains {masked_needle!r}"
                if ok
                else f"{stream_name} missing expected substring {masked_needle!r}"
            )
        else:
            reason = (
                f"{stream_name} does not contain {masked_needle!r}"
                if ok
                else f"{stream_name} unexpectedly contained {masked_needle!r}"
            )
        return {"type": gtype, "passed": ok, "reason": safe_head_excerpt(reason)}

    if gtype in ("stdout_regex", "stdout_not_regex", "stderr_regex", "stderr_not_regex"):
        pat_str = str(grader["pattern"])
        ignore_case = bool(grader.get("ignore_case", False))
        try:
            compiled = validate_safe_regex(pat_str, ignore_case=ignore_case)
        except ValueError as exc:
            return {"type": gtype, "passed": False, "reason": safe_head_excerpt(f"regex invalid: {exc}")}
        stream_name = "stdout" if gtype.startswith("stdout_") else "stderr"
        haystack = stdout if stream_name == "stdout" else stderr
        matched = compiled.search(haystack) is not None
        want_match = not gtype.endswith("_not_regex")
        ok = matched if want_match else (not matched)
        masked_pat = safe_head_excerpt(pat_str, 80)
        if want_match:
            reason = (
                f"{stream_name} matched /{masked_pat}/"
                if ok
                else f"{stream_name} did not match /{masked_pat}/"
            )
        else:
            reason = (
                f"{stream_name} did not match forbidden /{masked_pat}/"
                if ok
                else f"{stream_name} unexpectedly matched forbidden /{masked_pat}/"
            )
        return {"type": gtype, "passed": ok, "reason": safe_head_excerpt(reason)}

    if gtype == "stdout_json":
        if timed_out:
            return {"type": gtype, "passed": False, "reason": "trial timed out; cannot parse stdout_json"}
        try:
            parsed = json.loads(stdout.strip())
        except ValueError as exc:
            return {"type": gtype, "passed": False, "reason": safe_head_excerpt(f"stdout is not valid JSON: {exc}")}
        ok, reason = evaluate_json_checks(parsed, grader["checks"])
        return {"type": gtype, "passed": ok, "reason": safe_head_excerpt(reason)}

    if gtype == "artifact_file":
        rel_path = str(grader["path"])
        raw_want_exists = grader.get("exists")
        want_exists = True if raw_want_exists is None else bool(raw_want_exists)
        content, err, exists = _read_artifact_file_safe(workdir, rel_path)
        if err is not None:
            return {"type": gtype, "passed": False, "reason": safe_head_excerpt(err)}
        if not want_exists:
            ok = not exists
            reason = (
                f"artifact_file {rel_path!r} absent as expected"
                if ok
                else f"artifact_file {rel_path!r} unexpectedly exists"
            )
            return {"type": gtype, "passed": ok, "reason": safe_head_excerpt(reason)}

        if not exists or content is None:
            return {
                "type": gtype,
                "passed": False,
                "reason": safe_head_excerpt(f"artifact_file {rel_path!r} does not exist"),
            }

        failures: List[str] = []
        for needle in grader.get("contains") or []:
            if needle not in content:
                failures.append(f"missing {safe_head_excerpt(needle, 60)!r}")
        for needle in grader.get("not_contains") or []:
            if needle in content:
                failures.append(f"unexpectedly contained {safe_head_excerpt(needle, 60)!r}")
        if grader.get("json_checks") is not None:
            try:
                parsed_art = json.loads(content.strip())
            except ValueError as exc:
                failures.append(f"invalid JSON: {exc}")
            else:
                j_ok, j_reason = evaluate_json_checks(parsed_art, grader["json_checks"])
                if not j_ok:
                    failures.append(j_reason)

        if failures:
            return {
                "type": gtype,
                "passed": False,
                "reason": safe_head_excerpt(f"artifact_file {rel_path!r}: {'; '.join(failures)}"),
            }
        return {
            "type": gtype,
            "passed": True,
            "reason": safe_head_excerpt(f"artifact_file {rel_path!r} verified"),
        }

    if gtype == "latency_ms":
        max_ms = float(grader["max_ms"])
        if timed_out:
            return {
                "type": gtype,
                "passed": False,
                "reason": f"trial timed out ({duration_ms:.2f}ms > max_ms={max_ms})",
            }
        ok = duration_ms <= max_ms
        op = "<=" if ok else ">"
        return {
            "type": gtype,
            "passed": ok,
            "reason": f"duration_ms={duration_ms:.2f} {op} max_ms={max_ms}",
        }

    if gtype == "command_grader":
        raw_argv = list(grader["argv"])
        cmd_argv = [substitute_templates(tok, ctx) for tok in raw_argv]
        raw_cmd_timeout = grader.get("timeout_sec")
        cmd_timeout = float(DEFAULT_COMMAND_GRADER_TIMEOUT_SEC if raw_cmd_timeout is None else raw_cmd_timeout)
        cmd_env = build_minimal_safe_env(None, ctx)
        summary_payload = {
            "case_id": case_id,
            "trial": trial_index,
            "exit_code": exit_code,
            "stdout": stdout,
            "stderr": stderr,
            "duration_ms": duration_ms,
            "workdir": str(workdir),
        }
        stdin_json = json.dumps(summary_payload, ensure_ascii=False)
        gres = _run_subprocess_capped(
            cmd_argv,
            cwd=workdir,
            env=cmd_env,
            stdin_text=stdin_json,
            timeout_sec=cmd_timeout,
        )
        if gres["launch_error"]:
            return {"type": gtype, "passed": False, "reason": safe_head_excerpt(gres["launch_error"])}
        if gres["timed_out"]:
            return {
                "type": gtype,
                "passed": False,
                "reason": f"command_grader timed out after {cmd_timeout}s",
            }
        g_rc = gres["exit_code"]
        g_stdout = str(gres["stdout"]).strip()
        g_stderr = str(gres["stderr"]).strip()
        if g_stdout:
            try:
                parsed_verdict = json.loads(g_stdout)
            except ValueError:
                parsed_verdict = None
            if isinstance(parsed_verdict, dict) and isinstance(parsed_verdict.get("passed"), bool):
                verdict_pass = parsed_verdict["passed"]
                raw_reason = parsed_verdict.get("reason")
                if raw_reason is not None and str(raw_reason).strip():
                    reason = safe_head_excerpt(str(raw_reason))
                else:
                    reason = f"command_grader JSON verdict passed={verdict_pass} (exit_code={g_rc})"
                return {"type": gtype, "passed": verdict_pass, "reason": reason}

        ok = g_rc == 0
        detail = safe_head_excerpt(g_stdout or g_stderr, 160)
        reason = f"command_grader exit_code={g_rc}" + (f": {detail}" if detail else "")
        return {"type": gtype, "passed": ok, "reason": safe_head_excerpt(reason)}

    return {"type": gtype, "passed": False, "reason": f"unsupported grader type: {gtype}"}


# ---------------------------------------------------------------------------
# Isolated trial & suite execution
# ---------------------------------------------------------------------------

def _write_setup_files(workdir: Path, setup_files: Dict[str, str], ctx: Dict[str, str]) -> None:
    """Safely populate trial setup_files inside workdir without stray lock files."""
    for rel_path, raw_content in setup_files.items():
        norm_rel = _validate_relative_subpath(rel_path, "runner.setup_files")
        target = _redact.ensure_safe_path(workdir, norm_rel)
        _redact.check_no_non_os_symlinks(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        target = _redact.ensure_safe_path(workdir, norm_rel)
        _redact.check_no_non_os_symlinks(target)
        rendered = substitute_templates(raw_content, ctx)
        flags = os.O_CREAT | os.O_WRONLY | os.O_TRUNC
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(str(target), flags, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(rendered)


def _run_single_trial(
    case_def: Dict[str, Any],
    *,
    trial_index: int,
    default_timeout_sec: float,
    harness_dir: Path,
    suite_dir: Path,
    python_exe: str,
) -> Dict[str, Any]:
    case_id = str(case_def["id"])
    runner = case_def["runner"]
    graders = case_def["graders"]
    raw_timeout = runner.get("timeout_sec")
    timeout_sec = float(default_timeout_sec if raw_timeout is None else raw_timeout)

    with tempfile.TemporaryDirectory(prefix="ecc_eval_") as tmp_dir:
        workdir = Path(tmp_dir).resolve()
        ctx = {
            "python": python_exe,
            "harness_dir": str(harness_dir),
            "suite_dir": str(suite_dir),
            "workdir": str(workdir),
            "trial_index": str(trial_index),
        }

        setup_files = runner.get("setup_files")
        if setup_files:
            try:
                _write_setup_files(workdir, setup_files, ctx)
            except Exception as exc:
                err_msg = safe_head_excerpt(f"setup_files error: {exc}")
                return {
                    "trial": trial_index,
                    "passed": False,
                    "exit_code": None,
                    "timed_out": False,
                    "duration_ms": 0.0,
                    "stdout_excerpt": "",
                    "stderr_excerpt": err_msg,
                    "grader_results": [{"type": "setup_files", "passed": False, "reason": err_msg}],
                }

        raw_cwd = runner.get("cwd")
        sub_cwd = substitute_templates(raw_cwd, ctx) if isinstance(raw_cwd, str) else None
        try:
            resolved_cwd = _resolve_safe_runner_cwd(sub_cwd, workdir, harness_dir, suite_dir)
        except ValueError as exc:
            err_msg = safe_head_excerpt(f"cwd security error: {exc}")
            return {
                "trial": trial_index,
                "passed": False,
                "exit_code": None,
                "timed_out": False,
                "duration_ms": 0.0,
                "stdout_excerpt": "",
                "stderr_excerpt": err_msg,
                "grader_results": [{"type": "runner_cwd", "passed": False, "reason": err_msg}],
            }

        argv = [substitute_templates(tok, ctx) for tok in runner["argv"]]
        raw_stdin = runner.get("stdin")
        stdin_text = substitute_templates(raw_stdin, ctx) if isinstance(raw_stdin, str) else None
        env = build_minimal_safe_env(runner.get("env"), ctx)

        run_res = _run_subprocess_capped(
            argv,
            cwd=resolved_cwd,
            env=env,
            stdin_text=stdin_text,
            timeout_sec=timeout_sec,
        )

        grader_results = [
            _evaluate_single_grader(
                g,
                case_id=case_id,
                trial_index=trial_index,
                run_res=run_res,
                workdir=workdir,
                ctx=ctx,
            )
            for g in graders
        ]
        trial_passed = (
            not run_res["timed_out"]
            and run_res["launch_error"] is None
            and all(bool(gr["passed"]) for gr in grader_results)
        )

        return {
            "trial": trial_index,
            "passed": trial_passed,
            "exit_code": run_res["exit_code"],
            "timed_out": bool(run_res["timed_out"]),
            "duration_ms": float(run_res["duration_ms"]),
            "stdout_excerpt": safe_tail_excerpt(run_res["stdout"]),
            "stderr_excerpt": safe_tail_excerpt(run_res["stderr"]),
            "grader_results": grader_results,
        }


def _summarize_kind_group(case_results: Sequence[Dict[str, Any]], kind: str, target_k: int) -> Dict[str, Any]:
    group = [c for c in case_results if c["kind"] == kind]
    if not group:
        return {
            "case_count": 0,
            "total_trials": 0,
            "passed_trials": 0,
            "mean_pass_at_1": None,
            "mean_pass_at_k": None,
            "mean_pass_pow_1": None,
            "mean_pass_pow_k": None,
        }
    k_str = str(target_k)
    return {
        "case_count": len(group),
        "total_trials": sum(int(c["n"]) for c in group),
        "passed_trials": sum(int(c["c"]) for c in group),
        "mean_pass_at_1": sum(float(c["pass_at_k"]["1"]) for c in group) / len(group),
        "mean_pass_at_k": sum(float(c["pass_at_k"][k_str]) for c in group) / len(group),
        "mean_pass_pow_1": sum(float(c["pass_pow_k"]["1"]) for c in group) / len(group),
        "mean_pass_pow_k": sum(float(c["pass_pow_k"][k_str]) for c in group) / len(group),
    }


def _evaluate_thresholds(
    thresholds: Dict[str, float],
    *,
    mean_pass_at_k: float,
    mean_pass_pow_k: float,
    regression_summary: Dict[str, Any],
) -> Tuple[bool, List[Dict[str, Any]]]:
    checks: List[Dict[str, Any]] = []
    all_ok = True

    if "min_pass_at_k" in thresholds:
        req = float(thresholds["min_pass_at_k"])
        ok = mean_pass_at_k >= req - 1e-12
        all_ok = all_ok and ok
        checks.append(
            {
                "metric": "mean_pass_at_k",
                "threshold": req,
                "actual": mean_pass_at_k,
                "passed": ok,
                "applicable": True,
            }
        )

    if "min_pass_pow_k" in thresholds:
        req = float(thresholds["min_pass_pow_k"])
        ok = mean_pass_pow_k >= req - 1e-12
        all_ok = all_ok and ok
        checks.append(
            {
                "metric": "mean_pass_pow_k",
                "threshold": req,
                "actual": mean_pass_pow_k,
                "passed": ok,
                "applicable": True,
            }
        )

    if "min_regression_pass_pow_k" in thresholds:
        req = float(thresholds["min_regression_pass_pow_k"])
        reg_val = regression_summary.get("mean_pass_pow_k")
        if reg_val is None:
            checks.append(
                {
                    "metric": "regression.mean_pass_pow_k",
                    "threshold": req,
                    "actual": None,
                    "passed": True,
                    "applicable": False,
                }
            )
        else:
            ok = float(reg_val) >= req - 1e-12
            all_ok = all_ok and ok
            checks.append(
                {
                    "metric": "regression.mean_pass_pow_k",
                    "threshold": req,
                    "actual": float(reg_val),
                    "passed": ok,
                    "applicable": True,
                }
            )

    return all_ok, checks


def run_suite_dict(
    suite_data: Dict[str, Any],
    *,
    suite_dir: Union[str, Path],
    suite_path: str = "<memory>",
    k: Optional[int] = None,
    trials: Optional[int] = None,
    case_ids: Optional[Sequence[str]] = None,
    workers: int = 1,
    python_exe: Optional[str] = None,
) -> Dict[str, Any]:
    """Validate and execute a suite dictionary, returning a fully redacted report dict."""
    valid, errors, normalized = validate_suite_dict(suite_data)
    if not valid or normalized is None:
        raise ValueError("Invalid eval suite: " + "; ".join(errors))

    if trials is not None:
        if not _is_strict_int(trials) or not (MIN_TRIALS <= trials <= MAX_TRIALS):
            raise ValueError(f"--trials must be an integer in [{MIN_TRIALS}, {MAX_TRIALS}]")

    if not _is_strict_int(workers) or not (MIN_WORKERS <= workers <= MAX_WORKERS):
        raise ValueError(f"--workers must be an integer in [{MIN_WORKERS}, {MAX_WORKERS}]")

    all_cases: List[Dict[str, Any]] = normalized["cases"]
    if case_ids:
        known_ids = {str(c["id"]) for c in all_cases}
        requested = [str(cid) for cid in case_ids]
        unknown = [cid for cid in requested if cid not in known_ids]
        if unknown:
            raise ValueError(f"Unknown --case id(s): {', '.join(unknown)}")
        req_set = set(requested)
        selected_cases = [c for c in all_cases if str(c["id"]) in req_set]
    else:
        selected_cases = list(all_cases)

    case_trial_counts: List[int] = []
    for c in selected_cases:
        raw_case_trials = c.get("trials")
        n_case = (
            int(trials)
            if trials is not None
            else int(normalized["default_trials"] if raw_case_trials is None else raw_case_trials)
        )
        case_trial_counts.append(n_case)

    min_n = min(case_trial_counts)
    if k is not None:
        if not _is_strict_int(k) or k < 1:
            raise ValueError(f"--k must be an integer >= 1, got {k!r}")
        if k > min_n:
            raise ValueError(
                f"--k ({k}) exceeds trial count ({min_n}); increase --trials or reduce --k"
            )
        target_k = int(k)
    else:
        target_k = int(trials) if trials is not None else min_n

    harness_dir = Path(__file__).resolve().parent
    resolved_suite_dir = Path(suite_dir).expanduser().resolve()
    py_bin = python_exe or sys.executable

    t0 = time.monotonic()

    tasks: List[Tuple[int, Dict[str, Any], int]] = []
    for c_idx, (c_def, n_case) in enumerate(zip(selected_cases, case_trial_counts)):
        for t_idx in range(1, n_case + 1):
            tasks.append((c_idx, c_def, t_idx))

    results_map: Dict[Tuple[int, int], Dict[str, Any]] = {}
    if workers == 1 or len(tasks) <= 1:
        for c_idx, c_def, t_idx in tasks:
            results_map[(c_idx, t_idx)] = _run_single_trial(
                c_def,
                trial_index=t_idx,
                default_timeout_sec=normalized["default_timeout_sec"],
                harness_dir=harness_dir,
                suite_dir=resolved_suite_dir,
                python_exe=py_bin,
            )
    else:
        max_pool = min(workers, len(tasks))
        with ThreadPoolExecutor(max_workers=max_pool) as pool:
            future_to_key = {
                pool.submit(
                    _run_single_trial,
                    c_def,
                    trial_index=t_idx,
                    default_timeout_sec=normalized["default_timeout_sec"],
                    harness_dir=harness_dir,
                    suite_dir=resolved_suite_dir,
                    python_exe=py_bin,
                ): (c_idx, t_idx)
                for c_idx, c_def, t_idx in tasks
            }
            for fut in as_completed(future_to_key):
                key = future_to_key[fut]
                results_map[key] = fut.result()

    # Reassemble deterministically in original (case_idx, trial_index) order
    case_reports: List[Dict[str, Any]] = []
    for c_idx, (c_def, n_case) in enumerate(zip(selected_cases, case_trial_counts)):
        trial_list = [results_map[(c_idx, t_idx)] for t_idx in range(1, n_case + 1)]
        c_pass = sum(1 for tr in trial_list if tr["passed"])
        durations = [float(tr["duration_ms"]) for tr in trial_list]

        k_points = sorted({1, target_k} | {m for m in (1, 3, 5, 10) if 1 <= m <= target_k})
        pass_at_k_map = {str(kv): compute_pass_at_k(n_case, c_pass, kv) for kv in k_points}
        pass_pow_k_map = {str(kv): compute_pass_pow_k(n_case, c_pass, kv) for kv in k_points}

        case_reports.append(
            {
                "id": str(c_def["id"]),
                "kind": str(c_def.get("kind", "regression")),
                "description": safe_redact_text(str(c_def.get("description") or "")),
                "n": n_case,
                "c": c_pass,
                "pass_rate": c_pass / n_case,
                "k": target_k,
                "pass_at_k": pass_at_k_map,
                "pass_pow_k": pass_pow_k_map,
                "latency_ms": compute_latency_stats(durations),
                "trials": trial_list,
            }
        )

    k_str = str(target_k)
    mean_pass_at_1 = sum(float(c["pass_at_k"]["1"]) for c in case_reports) / len(case_reports)
    mean_pass_at_k = sum(float(c["pass_at_k"][k_str]) for c in case_reports) / len(case_reports)
    mean_pass_pow_1 = sum(float(c["pass_pow_k"]["1"]) for c in case_reports) / len(case_reports)
    mean_pass_pow_k = sum(float(c["pass_pow_k"][k_str]) for c in case_reports) / len(case_reports)

    cap_summary = _summarize_kind_group(case_reports, "capability", target_k)
    reg_summary = _summarize_kind_group(case_reports, "regression", target_k)
    passed, threshold_checks = _evaluate_thresholds(
        normalized["thresholds"],
        mean_pass_at_k=mean_pass_at_k,
        mean_pass_pow_k=mean_pass_pow_k,
        regression_summary=reg_summary,
    )

    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
    report: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "suite_id": normalized["suite_id"],
        "description": safe_redact_text(normalized["description"]),
        "suite_path": safe_redact_text(str(suite_path)),
        "run_at": _redact.iso_kst(),
        "elapsed_ms": elapsed_ms,
        "k": target_k,
        "workers": workers,
        "case_count": len(case_reports),
        "total_trials": sum(int(c["n"]) for c in case_reports),
        "passed_trials": sum(int(c["c"]) for c in case_reports),
        "mean_pass_at_1": mean_pass_at_1,
        "mean_pass_at_k": mean_pass_at_k,
        "mean_pass_pow_1": mean_pass_pow_1,
        "mean_pass_pow_k": mean_pass_pow_k,
        "capability_summary": cap_summary,
        "regression_summary": reg_summary,
        "thresholds": normalized["thresholds"],
        "threshold_checks": threshold_checks,
        "passed": passed,
        "cases": case_reports,
    }
    return safe_redact_obj(report)


def run_suite(
    suite_path: Union[str, Path],
    *,
    k: Optional[int] = None,
    trials: Optional[int] = None,
    case_ids: Optional[Sequence[str]] = None,
    workers: int = 1,
    python_exe: Optional[str] = None,
) -> Dict[str, Any]:
    """Validate and execute an eval suite JSON file."""
    v = validate_suite_file(suite_path)
    if not v["valid"] or v.get("_normalized") is None:
        raise ValueError("Invalid eval suite: " + "; ".join(v["errors"]))
    resolved_path: Path = v["_resolved_path"]
    return run_suite_dict(
        v["_normalized"],
        suite_dir=resolved_path.parent,
        suite_path=str(resolved_path),
        k=k,
        trials=trials,
        case_ids=case_ids,
        workers=workers,
        python_exe=python_exe,
    )


# ---------------------------------------------------------------------------
# Baseline vs Current report comparison (`compare`)
# ---------------------------------------------------------------------------

def _extract_case_metric(case_obj: Dict[str, Any], map_key: str, k_key: str) -> float:
    mapping = case_obj.get(map_key)
    if isinstance(mapping, dict):
        if k_key in mapping and _is_finite_number(mapping[k_key]):
            return float(mapping[k_key])
        if "1" in mapping and _is_finite_number(mapping["1"]):
            return float(mapping["1"])
    pr = case_obj.get("pass_rate")
    if _is_finite_number(pr):
        return float(pr)
    raise ValueError(f"Case {case_obj.get('id')!r} missing valid {map_key} metric")


def _extract_case_p50(case_obj: Dict[str, Any]) -> Optional[float]:
    lat = case_obj.get("latency_ms")
    if isinstance(lat, dict) and _is_finite_number(lat.get("p50_ms")):
        return float(lat["p50_ms"])
    return None


def _pick_common_k_key(base_case: Dict[str, Any], cur_case: Dict[str, Any], preferred_k: Optional[int]) -> str:
    base_map = base_case.get("pass_at_k") if isinstance(base_case.get("pass_at_k"), dict) else {}
    cur_map = cur_case.get("pass_at_k") if isinstance(cur_case.get("pass_at_k"), dict) else {}
    candidates: List[str] = []
    if preferred_k is not None:
        candidates.append(str(preferred_k))
    if cur_case.get("k") is not None:
        candidates.append(str(cur_case["k"]))
    if base_case.get("k") is not None:
        candidates.append(str(base_case["k"]))
    candidates.append("1")
    for cand in candidates:
        if cand in base_map and cand in cur_map:
            return cand
    return "1"


def compare_reports(
    baseline: Dict[str, Any],
    current: Dict[str, Any],
    *,
    tolerance: float = 0.0,
    latency_factor: Optional[float] = None,
) -> Dict[str, Any]:
    """Compare two JSON run reports by case_id for accuracy & optional latency regressions."""
    if not _is_finite_number(tolerance) or tolerance < 0.0 or tolerance > 1.0:
        raise ValueError(f"--tolerance must be a finite number in [0.0, 1.0], got {tolerance!r}")
    if latency_factor is not None:
        if not _is_finite_number(latency_factor) or float(latency_factor) <= 0.0:
            raise ValueError(f"--latency-factor must be a positive finite number, got {latency_factor!r}")

    if not isinstance(baseline, dict) or not isinstance(current, dict):
        raise ValueError("Baseline and current reports must be JSON objects")

    base_cases = baseline.get("cases")
    cur_cases = current.get("cases")
    if not isinstance(base_cases, list) or not isinstance(cur_cases, list):
        raise ValueError("Both reports must contain a 'cases' list")

    base_map: Dict[str, Dict[str, Any]] = {}
    for c in base_cases:
        if not isinstance(c, dict) or not isinstance(c.get("id"), str) or not c["id"]:
            raise ValueError("Baseline report contains invalid case entry missing 'id'")
        if c["id"] in base_map:
            raise ValueError(f"Baseline report contains duplicate case id {c['id']!r}")
        base_map[c["id"]] = c

    cur_map: Dict[str, Dict[str, Any]] = {}
    cur_order: List[str] = []
    for c in cur_cases:
        if not isinstance(c, dict) or not isinstance(c.get("id"), str) or not c["id"]:
            raise ValueError("Current report contains invalid case entry missing 'id'")
        if c["id"] in cur_map:
            raise ValueError(f"Current report contains duplicate case id {c['id']!r}")
        cur_map[c["id"]] = c
        cur_order.append(c["id"])

    preferred_k = current.get("k") if _is_strict_int(current.get("k")) else (
        baseline.get("k") if _is_strict_int(baseline.get("k")) else None
    )

    regressions: List[Dict[str, Any]] = []
    improved: List[Dict[str, Any]] = []
    unchanged: List[Dict[str, Any]] = []
    added_cases: List[Dict[str, Any]] = []
    removed_cases: List[Dict[str, Any]] = []

    tol = float(tolerance)
    lat_fac = float(latency_factor) if latency_factor is not None else None

    for cid in cur_order:
        cc = cur_map[cid]
        if cid not in base_map:
            ck = str(cc.get("k", preferred_k or 1))
            added_cases.append(
                {
                    "id": cid,
                    "kind": str(cc.get("kind", "regression")),
                    "k": ck,
                    "pass_at_k": _extract_case_metric(cc, "pass_at_k", ck),
                    "pass_pow_k": _extract_case_metric(cc, "pass_pow_k", ck),
                }
            )
            continue

        bc = base_map[cid]
        k_key = _pick_common_k_key(bc, cc, preferred_k)
        b_patk = _extract_case_metric(bc, "pass_at_k", k_key)
        c_patk = _extract_case_metric(cc, "pass_at_k", k_key)
        b_ppowk = _extract_case_metric(bc, "pass_pow_k", k_key)
        c_ppowk = _extract_case_metric(cc, "pass_pow_k", k_key)

        b_p50 = _extract_case_p50(bc)
        c_p50 = _extract_case_p50(cc)
        lat_ratio: Optional[float] = None
        if b_p50 is not None and c_p50 is not None and b_p50 > 0.0:
            lat_ratio = round(c_p50 / b_p50, 3)

        reasons: List[str] = []
        if c_patk < (b_patk - tol) - 1e-12:
            reasons.append(f"pass@{k_key} dropped {b_patk:.4f} -> {c_patk:.4f} (tol={tol:.4f})")
        if c_ppowk < (b_ppowk - tol) - 1e-12:
            reasons.append(f"pass^{k_key} dropped {b_ppowk:.4f} -> {c_ppowk:.4f} (tol={tol:.4f})")
        if lat_fac is not None and b_p50 is not None and c_p50 is not None and b_p50 > 0.0:
            if c_p50 > (b_p50 * lat_fac) + 1e-9:
                reasons.append(
                    f"p50_ms regressed {b_p50:.2f}ms -> {c_p50:.2f}ms ({lat_ratio:.2f}x > {lat_fac:.2f}x)"
                )

        entry: Dict[str, Any] = {
            "id": cid,
            "kind": str(cc.get("kind", bc.get("kind", "regression"))),
            "compared_k": int(k_key) if _DIGITS_RE.fullmatch(k_key) else k_key,
            "baseline_pass_at_k": b_patk,
            "current_pass_at_k": c_patk,
            "pass_at_k_delta": c_patk - b_patk,
            "baseline_pass_pow_k": b_ppowk,
            "current_pass_pow_k": c_ppowk,
            "pass_pow_k_delta": c_ppowk - b_ppowk,
            "baseline_p50_ms": b_p50,
            "current_p50_ms": c_p50,
            "latency_ratio": lat_ratio,
            "reasons": reasons,
        }

        if reasons:
            regressions.append(entry)
        elif (c_patk > b_patk + 1e-12) or (c_ppowk > b_ppowk + 1e-12):
            improved.append(entry)
        else:
            unchanged.append(entry)

    for c in base_cases:
        cid = str(c["id"])
        if cid not in cur_map:
            bk = str(c.get("k", preferred_k or 1))
            removed_cases.append(
                {
                    "id": cid,
                    "kind": str(c.get("kind", "regression")),
                    "k": bk,
                    "pass_at_k": _extract_case_metric(c, "pass_at_k", bk),
                    "pass_pow_k": _extract_case_metric(c, "pass_pow_k", bk),
                }
            )

    removed_regression_cases = [c for c in removed_cases if c.get("kind", "regression") == "regression"]

    def _finite_or_none(v: Any) -> Optional[float]:
        return float(v) if _is_finite_number(v) else None

    def _mean_delta(field: str) -> Optional[float]:
        bv = _finite_or_none(baseline.get(field))
        cv = _finite_or_none(current.get(field))
        if bv is not None and cv is not None:
            return cv - bv
        return None

    suite_delta = {
        "baseline_mean_pass_at_1": _finite_or_none(baseline.get("mean_pass_at_1")),
        "current_mean_pass_at_1": _finite_or_none(current.get("mean_pass_at_1")),
        "mean_pass_at_1_delta": _mean_delta("mean_pass_at_1"),
        "baseline_mean_pass_at_k": _finite_or_none(baseline.get("mean_pass_at_k")),
        "current_mean_pass_at_k": _finite_or_none(current.get("mean_pass_at_k")),
        "mean_pass_at_k_delta": _mean_delta("mean_pass_at_k"),
        "baseline_mean_pass_pow_1": _finite_or_none(baseline.get("mean_pass_pow_1")),
        "current_mean_pass_pow_1": _finite_or_none(current.get("mean_pass_pow_1")),
        "mean_pass_pow_1_delta": _mean_delta("mean_pass_pow_1"),
        "baseline_mean_pass_pow_k": _finite_or_none(baseline.get("mean_pass_pow_k")),
        "current_mean_pass_pow_k": _finite_or_none(current.get("mean_pass_pow_k")),
        "mean_pass_pow_k_delta": _mean_delta("mean_pass_pow_k"),
    }

    has_regression = bool(regressions or removed_regression_cases)

    diff_obj: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "compared_at": _redact.iso_kst(),
        "baseline_suite_id": str(baseline.get("suite_id") or ""),
        "current_suite_id": str(current.get("suite_id") or ""),
        "tolerance": tol,
        "latency_factor": lat_fac,
        "has_regression": has_regression,
        "regression_count": len(regressions),
        "removed_regression_count": len(removed_regression_cases),
        "improved_count": len(improved),
        "unchanged_count": len(unchanged),
        "added_count": len(added_cases),
        "removed_count": len(removed_cases),
        "suite_delta": suite_delta,
        "regressions": regressions,
        "improved": improved,
        "unchanged": unchanged,
        "added_cases": added_cases,
        "removed_cases": removed_cases,
        "removed_regression_cases": removed_regression_cases,
    }
    return safe_redact_obj(diff_obj)


def compare_report_files(
    baseline_path: Union[str, Path],
    current_path: Union[str, Path],
    *,
    tolerance: float = 0.0,
    latency_factor: Optional[float] = None,
) -> Dict[str, Any]:
    """Safely load and compare two JSON report files (rejecting symlinks & ancestor symlinks)."""
    base_safe = validate_safe_input_file(baseline_path, MAX_REPORT_FILE_BYTES)
    cur_safe = validate_safe_input_file(current_path, MAX_REPORT_FILE_BYTES)
    try:
        base_data = json.loads(base_safe.read_text(encoding="utf-8"))
        cur_data = json.loads(cur_safe.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"Failed to read/parse comparison report JSON: {exc}") from exc
    return compare_reports(
        base_data,
        cur_data,
        tolerance=tolerance,
        latency_factor=latency_factor,
    )


# ---------------------------------------------------------------------------
# Report formatters (`text`, `json`, `markdown`) — always fail-closed redacted
# ---------------------------------------------------------------------------

def format_validate_result(result: Dict[str, Any], fmt: str = "text") -> str:
    pub = _public_validate_result(result)
    if fmt == "json":
        return json.dumps(safe_redact_obj(pub), ensure_ascii=False, indent=2, allow_nan=False) + "\n"

    if pub["valid"]:
        lines = [
            f"VALID: {pub['suite_id']} ({pub['case_count']} cases, "
            f"default_trials={pub['default_trials']}, default_timeout_sec={pub['default_timeout_sec']})",
            f"  path: {pub['suite_path']}",
        ]
    else:
        lines = [
            f"INVALID: {pub['suite_path']} ({len(pub['errors'])} error(s))",
        ]
        for err in pub["errors"]:
            lines.append(f"  - {err}")
    return safe_redact_text("\n".join(lines)) + "\n"


def format_run_report(report: Dict[str, Any], fmt: str = "text") -> str:
    if fmt == "json":
        return json.dumps(safe_redact_obj(report), ensure_ascii=False, indent=2, allow_nan=False) + "\n"

    k = report["k"]
    k_str = str(k)
    status_label = "PASS" if report["passed"] else "FAIL"

    if fmt == "markdown":
        lines: List[str] = [
            f"# ECC Eval Harness Report — `{report['suite_id']}` ({status_label})",
            "",
            f"- **Run at**: `{report['run_at']}` (`{report['elapsed_ms']} ms`, workers=`{report['workers']}`)",
            f"- **Cases / Trials**: `{report['case_count']}` cases, `{report['passed_trials']}/{report['total_trials']}` trials passed (`k={k}`)",
            f"- **Suite Means**: `pass@1={report['mean_pass_at_1']:.4f}` | `pass@{k}={report['mean_pass_at_k']:.4f}` | `pass^1={report['mean_pass_pow_1']:.4f}` | `pass^{k}={report['mean_pass_pow_k']:.4f}`",
        ]
        reg = report["regression_summary"]
        cap = report["capability_summary"]
        if reg["case_count"] > 0:
            lines.append(
                f"- **Regression ({reg['case_count']})**: `pass@{k}={reg['mean_pass_at_k']:.4f}` | `pass^{k}={reg['mean_pass_pow_k']:.4f}`"
            )
        if cap["case_count"] > 0:
            lines.append(
                f"- **Capability ({cap['case_count']})**: `pass@{k}={cap['mean_pass_at_k']:.4f}` | `pass^{k}={cap['mean_pass_pow_k']:.4f}`"
            )
        lines.extend(
            [
                "",
                "## Cases",
                "",
                f"| Case | Kind | Pass | pass@1 | pass@{k} | pass^{k} | p50 (ms) |",
                "|---|---|---:|---:|---:|---:|---:|",
            ]
        )
        for c in report["cases"]:
            lat = c["latency_ms"]
            lines.append(
                f"| `{c['id']}` | `{c['kind']}` | {c['c']}/{c['n']} | "
                f"{c['pass_at_k']['1']:.4f} | {c['pass_at_k'][k_str]:.4f} | "
                f"{c['pass_pow_k'][k_str]:.4f} | {lat['p50_ms']:.2f} |"
            )

        if report["threshold_checks"]:
            lines.extend(["", "## Threshold Checks", ""])
            for tc in report["threshold_checks"]:
                if not tc["applicable"]:
                    lines.append(f"- `{tc['metric']}`: SKIPPED (no applicable cases, threshold={tc['threshold']:.4f})")
                else:
                    flag = "PASS" if tc["passed"] else "FAIL"
                    lines.append(
                        f"- **[{flag}]** `{tc['metric']}`: `{tc['actual']:.4f}` >= `{tc['threshold']:.4f}`"
                    )

        failed_trials = [
            (c["id"], tr)
            for c in report["cases"]
            for tr in c["trials"]
            if not tr["passed"]
        ]
        if failed_trials:
            lines.extend(["", "## Failed Trial Details", ""])
            for cid, tr in failed_trials:
                failed_graders = [g for g in tr["grader_results"] if not g["passed"]]
                reasons = "; ".join(f"{g['type']}: {g['reason']}" for g in failed_graders) or "trial failed"
                lines.append(f"- `{cid}` trial #{tr['trial']} (rc={tr['exit_code']}): {reasons}")
        lines.append("")
        return safe_redact_text("\n".join(lines))

    # Plain text format
    lines = [
        f"ECC Eval Harness — {report['suite_id']} [{status_label}]",
        f"  Run at: {report['run_at']} ({report['elapsed_ms']} ms, workers={report['workers']})",
        f"  Totals: {report['case_count']} cases, {report['passed_trials']}/{report['total_trials']} trials passed (k={k})",
        f"  Means : pass@1={report['mean_pass_at_1']:.4f}, pass@{k}={report['mean_pass_at_k']:.4f}, "
        f"pass^1={report['mean_pass_pow_1']:.4f}, pass^{k}={report['mean_pass_pow_k']:.4f}",
        "",
    ]
    for c in report["cases"]:
        lat = c["latency_ms"]
        lines.append(
            f"  - {c['id']} [{c['kind']}] {c['c']}/{c['n']} | "
            f"pass@1={c['pass_at_k']['1']:.4f} pass@{k}={c['pass_at_k'][k_str]:.4f} "
            f"pass^{k}={c['pass_pow_k'][k_str]:.4f} | p50={lat['p50_ms']:.2f}ms"
        )
        for tr in c["trials"]:
            if not tr["passed"]:
                failed_g = [f"{g['type']}({g['reason']})" for g in tr["grader_results"] if not g["passed"]]
                lines.append(f"      trial #{tr['trial']} FAIL (rc={tr['exit_code']}): {'; '.join(failed_g)}")

    if report["threshold_checks"]:
        lines.append("")
        lines.append("  Thresholds:")
        for tc in report["threshold_checks"]:
            if not tc["applicable"]:
                lines.append(f"    - [SKIP] {tc['metric']} >= {tc['threshold']:.4f} (no cases)")
            else:
                flag = "PASS" if tc["passed"] else "FAIL"
                lines.append(f"    - [{flag}] {tc['metric']} = {tc['actual']:.4f} >= {tc['threshold']:.4f}")

    return safe_redact_text("\n".join(lines)) + "\n"


def format_compare_report(diff: Dict[str, Any], fmt: str = "text") -> str:
    if fmt == "json":
        return json.dumps(safe_redact_obj(diff), ensure_ascii=False, indent=2, allow_nan=False) + "\n"

    status_label = "REGRESSION" if diff["has_regression"] else "OK"
    sd = diff["suite_delta"]
    patk_d = sd.get("mean_pass_at_k_delta")
    ppowk_d = sd.get("mean_pass_pow_k_delta")
    patk_s = f"{patk_d:+.4f}" if isinstance(patk_d, (int, float)) else "N/A"
    ppowk_s = f"{ppowk_d:+.4f}" if isinstance(ppowk_d, (int, float)) else "N/A"

    if fmt == "markdown":
        lines: List[str] = [
            f"# ECC Eval Harness Comparison ({status_label})",
            "",
            f"- **Suites**: `{diff['baseline_suite_id']}` -> `{diff['current_suite_id']}`",
            f"- **Tolerance**: `{diff['tolerance']}` | **Latency factor**: `{diff['latency_factor']}`",
            f"- **Suite Delta**: `mean_pass@k={patk_s}` | `mean_pass^k={ppowk_s}`",
            f"- **Counts**: regressions=`{diff['regression_count']}`, removed_regression=`{diff['removed_regression_count']}`, "
            f"improved=`{diff['improved_count']}`, unchanged=`{diff['unchanged_count']}`, "
            f"added=`{diff['added_count']}`, removed=`{diff['removed_count']}`",
            "",
        ]
        if diff["regressions"]:
            lines.extend(["## Regressions", ""])
            for r in diff["regressions"]:
                lines.append(f"- **`{r['id']}`** (`{r['kind']}`): {'; '.join(r['reasons'])}")
            lines.append("")
        if diff["removed_regression_cases"]:
            lines.extend(["## Removed Regression Cases", ""])
            for rc in diff["removed_regression_cases"]:
                lines.append(f"- **`{rc['id']}`** (`regression` case removed from current report)")
            lines.append("")
        if diff["improved"]:
            lines.extend(["## Improved", ""])
            for imp in diff["improved"]:
                k = imp["compared_k"]
                lines.append(
                    f"- `{imp['id']}`: pass@{k} `{imp['baseline_pass_at_k']:.4f}` -> `{imp['current_pass_at_k']:.4f}`, "
                    f"pass^{k} `{imp['baseline_pass_pow_k']:.4f}` -> `{imp['current_pass_pow_k']:.4f}`"
                )
            lines.append("")
        if diff["added_cases"]:
            lines.append("## Added Cases")
            lines.append("")
            for ac in diff["added_cases"]:
                lines.append(f"- `{ac['id']}` (`{ac['kind']}`)")
            lines.append("")
        if diff["removed_cases"]:
            lines.append("## Removed Cases")
            lines.append("")
            for rc in diff["removed_cases"]:
                lines.append(f"- `{rc['id']}` (`{rc['kind']}`)")
            lines.append("")
        return safe_redact_text("\n".join(lines))

    lines = [
        f"ECC Eval Harness Compare [{status_label}] — {diff['baseline_suite_id']} -> {diff['current_suite_id']}",
        f"  Suite delta: mean_pass@k={patk_s}, mean_pass^k={ppowk_s} (tol={diff['tolerance']}, latency_factor={diff['latency_factor']})",
        f"  Counts: regressions={diff['regression_count']}, removed_regression={diff['removed_regression_count']}, "
        f"improved={diff['improved_count']}, unchanged={diff['unchanged_count']}, "
        f"added={diff['added_count']}, removed={diff['removed_count']}",
    ]
    for r in diff["regressions"]:
        lines.append(f"  [REGRESS] {r['id']} ({r['kind']}): {'; '.join(r['reasons'])}")
    for rc in diff["removed_regression_cases"]:
        lines.append(f"  [REMOVED] {rc['id']} (regression case deleted)")
    for imp in diff["improved"]:
        k = imp["compared_k"]
        lines.append(
            f"  [IMPROVE] {imp['id']}: pass@{k} {imp['baseline_pass_at_k']:.4f}->{imp['current_pass_at_k']:.4f}, "
            f"pass^{k} {imp['baseline_pass_pow_k']:.4f}->{imp['current_pass_pow_k']:.4f}"
        )
    return safe_redact_text("\n".join(lines)) + "\n"


# ---------------------------------------------------------------------------
# CLI entrypoint (`validate`, `run`, `compare`)
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="eval_harness.py",
        description="ECC Eval Harness — pass@k / pass^k evaluator and regression comparator",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_val = sub.add_parser("validate", help="Statically validate an eval suite JSON file")
    p_val.add_argument("suite", help="Path to *.eval.json suite file")
    p_val.add_argument("--format", dest="fmt", choices=["text", "json"], default="text")

    p_run = sub.add_parser("run", help="Execute an eval suite with isolated workdirs and compute pass@k / pass^k")
    p_run.add_argument("suite", help="Path to *.eval.json suite file")
    p_run.add_argument("--k", type=int, default=None, help="Target k for pass@k / pass^k (default: trials)")
    p_run.add_argument("--trials", type=int, default=None, help="Override suite default_trials (1..50)")
    p_run.add_argument("--case", action="append", default=[], help="Filter to specific case ID(s) (repeatable)")
    p_run.add_argument("--workers", type=int, default=1, help="Parallel worker threads (1..16, default: 1)")
    p_run.add_argument("--format", dest="fmt", choices=["text", "json", "markdown"], default="text")
    p_run.add_argument("--out", default=None, help="Optional safe output file path")
    p_run.add_argument(
        "--fail-on-threshold",
        action="store_true",
        help="Exit with code 2 when suite thresholds are not satisfied",
    )

    p_cmp = sub.add_parser("compare", help="Compare baseline and current JSON eval reports")
    p_cmp.add_argument("--baseline", required=True, help="Baseline run JSON report file")
    p_cmp.add_argument("--current", required=True, help="Current run JSON report file")
    p_cmp.add_argument("--tolerance", type=float, default=0.0, help="Allowed metric drop tolerance (default: 0.0)")
    p_cmp.add_argument(
        "--latency-factor",
        type=float,
        default=None,
        help="Optional p50_ms regression factor (e.g. 2.0 flags >2x slowdown)",
    )
    p_cmp.add_argument("--format", dest="fmt", choices=["text", "json", "markdown"], default="text")
    p_cmp.add_argument("--out", default=None, help="Optional safe output file path")
    p_cmp.add_argument(
        "--fail-on-regression",
        action="store_true",
        help="Exit with code 2 if any regression or removed regression-kind case is detected",
    )

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    try:
        parser = build_parser()
        args = parser.parse_args(raw_argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    try:
        if args.command == "validate":
            res = validate_suite_file(args.suite)
            sys.stdout.write(format_validate_result(res, fmt=args.fmt))
            return 0 if res["valid"] else 2

        if args.command == "run":
            out_dest: Optional[Path] = None
            if args.out:
                out_dest = validate_safe_out_path(args.out)

            report = run_suite(
                args.suite,
                k=args.k,
                trials=args.trials,
                case_ids=args.case if args.case else None,
                workers=args.workers,
            )
            rendered = format_run_report(report, fmt=args.fmt)
            if out_dest is not None:
                dest_final = validate_safe_out_path(args.out)
                _redact.atomic_write_text(dest_final, rendered, base_dir=dest_final.parent)
                print(
                    safe_redact_text(
                        f"Eval report written to {dest_final} "
                        f"(suite={report['suite_id']}, passed={report['passed']}, "
                        f"pass@{report['k']}={report['mean_pass_at_k']:.4f}, "
                        f"pass^{report['k']}={report['mean_pass_pow_k']:.4f})"
                    )
                )
            else:
                sys.stdout.write(rendered)

            if args.fail_on_threshold and not report["passed"]:
                return 2
            return 0

        if args.command == "compare":
            out_dest = None
            if args.out:
                out_dest = validate_safe_out_path(args.out)

            diff = compare_report_files(
                args.baseline,
                args.current,
                tolerance=args.tolerance,
                latency_factor=args.latency_factor,
            )
            rendered = format_compare_report(diff, fmt=args.fmt)
            if out_dest is not None:
                dest_final = validate_safe_out_path(args.out)
                _redact.atomic_write_text(dest_final, rendered, base_dir=dest_final.parent)
                print(
                    safe_redact_text(
                        f"Compare report written to {dest_final} "
                        f"(has_regression={diff['has_regression']}, "
                        f"regressions={diff['regression_count']})"
                    )
                )
            else:
                sys.stdout.write(rendered)

            if args.fail_on_regression and diff["has_regression"]:
                return 2
            return 0

    except ValueError as exc:
        print(f"Error: {safe_redact_text(str(exc))}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"Internal error: {safe_redact_text(str(exc))}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

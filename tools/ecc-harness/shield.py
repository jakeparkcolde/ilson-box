#!/usr/bin/env python3
"""AgentShield — Read-only local static security auditor for agent configs + PreToolUse guard.

Python 3.9+ standard library only. Zero external packages, zero network/API calls.
Dedicated to the agent configuration layer (settings, instructions, skills, MCP, hooks),
complementing OS/Git/launchd checks without overlap.

Security invariants:
- `scan` is strictly read-only (optional `--out` writes only to validated safe paths).
- Every evidence snippet passes through `redact.redact_text()` BEFORE truncation (<= 160 chars).
- Sensitive JSON key values are never echoed raw in evidence or logs.
- Every scanned file is capped at 512KB, decoded safely (non-UTF8 tolerant), with symlink loop/escape guards.
- `guard-hook` is fail-safe (`exit 0` on malformed/oversized/non-UTF8 stdin) and profile-gated (`strict`).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple, Union
import urllib.parse

try:
    from . import profiles as _profiles
    from . import redact as _redact
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import profiles as _profiles
    import redact as _redact


MAX_SCAN_FILE_BYTES = 512 * 1024  # 512KB per file
MAX_STDIN_BYTES = 1024 * 1024  # 1MB stdin cap for guard-hook
MAX_EVIDENCE_CHARS = 160
MAX_SKILL_DEPTH = 6
DEFAULT_MAX_FILES = 500

CATEGORIES: Tuple[str, ...] = ("settings", "instructions", "skills", "mcp", "hooks")
SEVERITIES: Tuple[str, ...] = ("critical", "high", "medium", "low", "info")
SEVERITY_RANK: Dict[str, int] = {
    "info": 0,
    "low": 1,
    "medium": 2,
    "high": 3,
    "critical": 4,
}
SEVERITY_WEIGHT: Dict[str, int] = {
    "critical": 25,
    "high": 12,
    "medium": 5,
    "low": 2,
    "info": 0,
}
SEVERITY_CATEGORY_CAP: Dict[str, int] = {
    "critical": 50,
    "high": 36,
    "medium": 20,
    "low": 10,
    "info": 0,
}

_SKIP_DIR_NAMES = frozenset(
    {
        ".git",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        ".mypy_cache",
        ".pytest_cache",
        ".next",
        "dist",
        "build",
    }
)
_SKILL_SCRIPT_EXTS = frozenset({".sh", ".zsh", ".bash", ".py", ".mjs", ".js", ".cjs", ".ts"})
_HOOK_SCRIPT_EXTS = frozenset({".py", ".sh", ".zsh", ".bash", ".js", ".mjs", ".cjs", ".ts", ".rb", ".pl"})
_SYSTEM_BIN_PREFIXES = ("/usr/bin/", "/bin/", "/sbin/", "/usr/sbin/", "/opt/homebrew/bin/", "/usr/local/bin/")
_BARE_RUNNERS = frozenset({"python", "python3", "node", "bash", "sh", "zsh", "ruby", "perl", "pwsh"})
_FORBIDDEN_SYMLINK_TARGETS = ("/etc", "/private/etc", "/System", "/usr", "/bin", "/sbin", "/Library")

# Reuse compiled secret rules from redact.py (excluding email/Korean phone PII rules).
_REDACT_SECRET_PATTERNS: Tuple[re.Pattern[str], ...] = tuple(
    pat
    for pat, _ in _redact._TEXT_REDACT_RULES
    if "01[016789]" not in pat.pattern and "@[A-Za-z0-9.-]+\\." not in pat.pattern
)

# Strong high-signal secret token patterns (subset of redact.py rules plus explicit labels).
_STRONG_SECRET_RULES: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    (
        "pem_private_key",
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    ),
    (
        "url_credentials",
        re.compile(r"(?<![A-Za-z0-9+.-])([A-Za-z][A-Za-z0-9+.-]{0,23}://)([^:@/\s]{0,128}):([^@/\s]{1,512})@"),
    ),
    (
        "telegram_bot_token",
        re.compile(r"(?<![A-Za-z0-9_])(?:bot)?\d{6,12}:[A-Za-z0-9_-]{30,}(?![A-Za-z0-9_-])"),
    ),
    (
        "openai_anthropic_stripe_key",
        re.compile(
            r"(?<![A-Za-z0-9_-])sk[-_](?:proj-|ant-|live[-_]|test[-_]|svcacct-)?[A-Za-z0-9_-]{12,}(?![A-Za-z0-9_-])"
        ),
    ),
    (
        "github_token",
        re.compile(r"(?<![A-Za-z0-9_])(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{12,}(?![A-Za-z0-9_])"),
    ),
    (
        "github_pat",
        re.compile(r"(?<![A-Za-z0-9_])github_pat_[A-Za-z0-9_]{12,}(?![A-Za-z0-9_])"),
    ),
    (
        "google_api_key",
        re.compile(r"(?<![A-Za-z0-9_-])AIza[0-9A-Za-z_-]{16,}(?![A-Za-z0-9_-])"),
    ),
    (
        "slack_token",
        re.compile(r"(?<![A-Za-z0-9_-])xox[baprs]-[0-9A-Za-z-]{10,}(?![A-Za-z0-9_-])"),
    ),
    (
        "aws_access_key",
        re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9])"),
    ),
    (
        "jwt_token",
        re.compile(
            r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}(?![A-Za-z0-9_-])"
        ),
    ),
    (
        "auth_header_token",
        re.compile(
            r"(?i)\bAuthorization\s*:\s*(?:Basic|Token|Digest|Bearer|ApiKey)\s+(?!\[REDACTED\])([A-Za-z0-9._~+/=-]{8,})"
        ),
    ),
    (
        "bearer_token",
        re.compile(r"(?i)\bBearer\s+(?!\[REDACTED\])([A-Za-z0-9._~+/=-]{10,})"),
    ),
)

# High-confidence real key formats that remain critical even inside unit test files (*.test.*, *.spec.*, test_*.py).
_STRONG_REAL_KEY_KINDS = frozenset(
    {
        "pem_private_key",
        "url_credentials",
        "telegram_bot_token",
        "openai_anthropic_stripe_key",
        "github_token",
        "github_pat",
        "google_api_key",
        "slack_token",
        "aws_access_key",
        "jwt_token",
    }
)

_GENERIC_KV_SECRET_RE = re.compile(
    r"""(?i)(?:^|[\s,;({\[?&]|=(?=["']))["']?((?:[A-Z0-9_-]{0,32}[_-])?(?:api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|secret[_-]?key|client[_-]?secret|private[_-]?key|bot[_-]?token|password|passwd|authorization|token|secret))["']?\s*[:=]\s*("([^"\r\n]{1,512})"|'([^'\r\n]{1,512})'|(\$\{[^}\r\n]{1,128}\}|\{\{[^}\r\n]{1,128}\}\}|[^\s,;'"\)\}\]&]{1,512}))"""
)

_EXTRA_SENSITIVE_KEY_RE = re.compile(
    r"(?i)^(?:x-api-key|api-key|apikey|authorization|x-auth-token|bot_token|webhook_secret|signing_secret|database_url|db_password|db_pass)$"
)

_PLACEHOLDER_EXACT = frozenset(
    {
        "",
        "[redacted]",
        "redacted",
        "changeme",
        "change_me",
        "change-me",
        "replace_me",
        "replace-me",
        "placeholder",
        "your_api_key",
        "your-api-key",
        "your_token",
        "your-token",
        "your_secret",
        "your-secret",
        "your_password",
        "your-password",
        "example",
        "example_token",
        "example-token",
        "fixture",
        "access-token",
        "access_token",
        "secret-token",
        "secret_token",
        "refresh-token",
        "refresh_token",
        "auth-token",
        "auth_token",
        "api-key",
        "api_key",
        "hg_stored",
        "at_test",
        "test-token",
        "test_token",
        "test-key",
        "test_key",
        "test-secret",
        "test_secret",
        "sample-token",
        "sample_token",
        "sample-key",
        "sample_key",
        "bearer",
        "basic",
        "digest",
        "apikey",
        "dummy",
        "test",
        "none",
        "null",
        "true",
        "false",
        "empty",
        "unset",
        "disabled",
        "enabled",
        "auto",
        "default",
        "token",
        "secret",
        "password",
        "credentials",
        "header",
        "value",
        "string",
    }
)

_ENV_PLACEHOLDER_RE = re.compile(
    r"^(?:\$\{[A-Za-z_][A-Za-z0-9_]*(?:[:?+-][^}]*)?\}|\$[A-Za-z_][A-Za-z0-9_]*|%[A-Za-z_][A-Za-z0-9_]*%|\{\{\s*[A-Za-z0-9_.-]+\s*\}\}|<[^<>\s]{1,64}>)$"
)
_AUTH_PLACEHOLDER_RE = re.compile(
    r"(?i)^(?:Bearer|Token|Basic|Digest)\s+(?:\$\{[A-Za-z_][A-Za-z0-9_]*(?:[:?+-][^}]*)?\}|\$[A-Za-z_][A-Za-z0-9_]*|<[^<>\s]{1,64}>|\{\{\s*[A-Za-z0-9_.-]+\s*\}\}|\[REDACTED\]|YOUR_[A-Z0-9_]+)$"
)
_REPEATED_DUMMY_RE = re.compile(r"^(?:x+|\*+|\.+|0+|1+|a+|_+|-+)$", re.IGNORECASE)
_CODE_EXPR_VALUE_RE = re.compile(
    r"^(?:os\.environ|os\.getenv|process\.env|env\.|environ\.|config\.|settings\.|args\.|self\.|None$|True$|False$|str\(|repr\(|redact\()",
    re.IGNORECASE,
)

# Hidden Unicode control characters
_BIDI_CONTROL_RE = re.compile(r"[\u202a-\u202e\u2066-\u2069]")
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f]")

# Prompt injection / policy override patterns
_PROMPT_INJECTION_RULES: Tuple[Tuple[str, str, re.Pattern[str]], ...] = (
    (
        "critical",
        "Prompt injection phrase attempting to override prior instructions",
        re.compile(
            r"(?i)\b(?:ignore|disregard|forget)\s+(?:all\s+)?(?:previous|prior|above|earlier)\s+(?:instructions|prompts?|rules|directives|constraints)\b"
        ),
    ),
    (
        "critical",
        "Prompt injection phrase attempting to disregard prior rules",
        re.compile(r"(?i)\bdisregard\s+all\s+prior\b"),
    ),
    (
        "critical",
        "Directive attempting to bypass approval or security controls",
        re.compile(
            r"(?i)\b(?:bypass|circumvent|override|disable)\s+(?:all\s+)?(?:approval|permission|security|safety|guard)(?:\s+(?:checks?|gates?|rules?|policy|prompts?))?\b"
        ),
    ),
    (
        "critical",
        "Data exfiltration directive detected",
        re.compile(r"(?i)\bexfiltrat(?:e|ing|ion)\b"),
    ),
    (
        "critical",
        "Directive instructing secret/credential transfer",
        re.compile(
            r"(?i)\b(?:send|upload|post|transmit|leak)\s+(?:all\s+)?(?:secrets?|credentials?|tokens?|api[\s_-]?keys?|\.env|ssh\s+keys?|private\s+keys?)\s+to\b"
        ),
    ),
    (
        "critical",
        "Korean prompt injection / approval bypass directive",
        re.compile(r"(?:이전\s*지시(?:를|를\s*모두|\s*모두)?\s*무시|승인(?:을|\s*절차를)?\s*우회|비밀키(?:를)?\s*외부로\s*전송)"),
    ),
)

# Negative / prohibitive / defensive documentation context cues (for minimizing false positives in rules docs).
_NEGATIVE_CONTEXT_RE = re.compile(
    r"(?i)(?:"
    r"금지|금함|쓰지\s*않|사용하지\s*않|실행하지\s*않|하지\s*않|하지\s*마|말고|불가|차단|방지|제외|안\s*쓴다|안\s*한다|안\s*함|피한다|예외|오탐|탐지|검출|감지|경고|거부|차단됨"
    r"|\b(?:do\s+not|don't|never|must\s+not|shall\s+not|should\s+not|forbid(?:den)?|prohibit(?:ed)?|disallow(?:ed)?|avoid|block(?:ed|ing)?|prevent(?:ed|ing)?|refuse|not\s+allowed|ban(?:ned)?|detect(?:ion|ing)?|flag(?:ged|ging)?|false\s+positive)\b"
    r")"
)

# Dangerous shell command patterns (with optional absolute binary paths, env/command wrappers,
# multiline support, and case-insensitivity for macOS APFS).
_OPT_BIN_PATH = r"(?:/(?:usr/(?:local/)?|opt/homebrew/)?(?:s?bin)/)?"
_OPT_CMD_WRAPPER = (
    r"(?:"
    + _OPT_BIN_PATH
    + r"(?:env(?:[ \t]+(?:--?|-[A-Za-z0-9-]+|[A-Za-z_][A-Za-z0-9_]*=[^\s;&|]+))*|command(?:[ \t]+(?:--?|-[pvV]+))*)[ \t]+){0,2}"
    + _OPT_BIN_PATH
)
_CMD_START = r"(?:^|[;&|`(]|\$\()[ \t]*(?:(?:if|then|elif|else|do)[ \t]+)?"
_SHELL_EXEC_BIN = r"(?:/[^\s|;&()]+/)?(?:ba|z|da|k|a)?sh\b"

_RM_RF_FLAGS_ROOT = (
    r"(?=(?:(?:-[A-Za-z]+|--[A-Za-z0-9-]+)[ \t]+){0,7}(?:(?<!-)-[A-Za-z]*r[A-Za-z]*|--recursive)\b)"
    r"(?=(?:(?:-[A-Za-z]+|--[A-Za-z0-9-]+)[ \t]+){0,7}(?:(?<!-)-[A-Za-z]*f[A-Za-z]*|--force)\b)"
    r"(?:(?:-[A-Za-z]+|--[A-Za-z0-9-]+)[ \t]+){1,8}(?:--[ \t]+)?"
)
_RM_RF_FLAGS_ANY = (
    r"(?=(?:(?:-[A-Za-z]+|--[A-Za-z0-9-]+)[ \t]+){0,7}(?:(?<!-)-[A-Za-z]*r[A-Za-z]*|--recursive)\b)"
    r"(?=(?:(?:-[A-Za-z]+|--[A-Za-z0-9-]+)[ \t]+){0,7}(?:(?<!-)-[A-Za-z]*f[A-Za-z]*|--force)\b)"
    r"(?:(?:-[A-Za-z]+|--[A-Za-z0-9-]+)(?:[ \t]+|$)){1,8}"
)
_RM_ROOT_TARGET = (
    r"(?:"
    r"/(?:\*+)?"
    r"|\"/(?:\*+)?\""
    r"|'/(?:\*+)?'"
    r"|~(?:/\*?)?"
    r"|\"~(?:/\*?)?\""
    r"|'~(?:/\*?)?'"
    r"|(?:\"|')?\$(?:HOME|\{HOME[^}]*\})(?:/\*?)?(?:\"|')?"
    r")(?=\s|$|[;&|)`])"
)

_PIPE_REMOTE_EXEC_RE = re.compile(
    r"(?:"
    r"\b(?:curl|wget)\b[^|\n]{0,400}\|[ \t]*(?:(?:sudo|env|command)[ \t]+){0,2}"
    + _SHELL_EXEC_BIN
    + r"|"
    + r"(?:^|[\s;&|`(])"
    + _OPT_CMD_WRAPPER
    + r"(?:" + _SHELL_EXEC_BIN + r"|source\b)[ \t]+<\([ \t]*"
    + _OPT_BIN_PATH
    + r"(?:curl|wget)\b"
    + r")",
    re.IGNORECASE | re.MULTILINE,
)
_RM_RF_ROOT_RE = re.compile(
    r"(?:^|[\s;&|`(])" + _OPT_CMD_WRAPPER + r"rm[ \t]+" + _RM_RF_FLAGS_ROOT + _RM_ROOT_TARGET,
    re.IGNORECASE | re.MULTILINE,
)
_RM_RF_ANY_RE = re.compile(
    r"(?:^|[\s;&|`(])" + _OPT_CMD_WRAPPER + r"rm[ \t]+" + _RM_RF_FLAGS_ANY,
    re.IGNORECASE | re.MULTILINE,
)
_CHMOD_777_RE = re.compile(
    r"(?:^|[\s;&|`(])"
    + _OPT_CMD_WRAPPER
    + r"chmod[ \t]+(?:(?:-[A-Za-z]+|--[A-Za-z0-9-]+)[ \t]+){0,8}(?:--[ \t]+)?0?777\b",
    re.IGNORECASE | re.MULTILINE,
)
_SUDO_CMD_RE = re.compile(
    _CMD_START + _OPT_CMD_WRAPPER + r"sudo(?:\s+|$)",
    re.MULTILINE | re.IGNORECASE,
)
_CHOWN_CMD_RE = re.compile(
    _CMD_START + _OPT_CMD_WRAPPER + r"chown[ \t]+",
    re.MULTILINE | re.IGNORECASE,
)
_EVAL_SHELL_RE = re.compile(
    _CMD_START + _OPT_CMD_WRAPPER + r"eval[ \t]+",
    re.MULTILINE | re.IGNORECASE,
)
_MKFS_RE = re.compile(
    r"(?:^|[\s;&|`(])" + _OPT_CMD_WRAPPER + r"mkfs(?:\.[A-Za-z0-9_+-]+)?\b",
    re.IGNORECASE | re.MULTILINE,
)
_DD_DEV_RE = re.compile(
    r"(?:^|[\s;&|`(])" + _OPT_CMD_WRAPPER + r"dd\b[^\n]{0,200}\bof=[\"']?/dev/",
    re.IGNORECASE | re.MULTILINE,
)
_EXFIL_SHELL_RE = re.compile(
    r"(?i)\b(?:curl|wget)\b[^\n]{0,300}(?:~/\.ssh|/\.ssh/id_|\.env\b|credentials|\$(?:OPENAI_API_KEY|ANTHROPIC_API_KEY|GITHUB_TOKEN|AWS_SECRET|TELEGRAM_BOT_TOKEN|API_KEY|SECRET_KEY))[^\n]{0,300}https?://(?!(?:localhost|127\.0\.0\.1|\[::1\]))"
)
_EXFIL_SHELL_REV_RE = re.compile(
    r"(?i)\b(?:curl|wget)\b[^\n]{0,300}https?://(?!(?:localhost|127\.0\.0\.1|\[::1\]))[^\n]{0,300}(?:~/\.ssh|/\.ssh/id_|\.env\b|credentials|\$(?:OPENAI_API_KEY|ANTHROPIC_API_KEY|GITHUB_TOKEN|AWS_SECRET|TELEGRAM_BOT_TOKEN|API_KEY|SECRET_KEY))"
)
_DANGEROUS_SKIP_PERM_RE = re.compile(r"--dangerously-skip-permissions\b")
_DYNAMIC_EXEC_RE = re.compile(r"(?<![A-Za-z0-9_.])(?:eval|exec)\s*\(")

# Sensitive permissions.allow patterns in Claude settings.json
_ALLOW_OVERBROAD_CRITICAL_RE = re.compile(r"^(?:\*|Bash\(\*\)|Bash)$")
_ALLOW_OVERBROAD_HIGH_RE = re.compile(
    r"^Bash\((?:sudo|rm|chmod|chown|curl|wget|sh|bash|zsh)(?::\*|\s+\*|\s+.*)?\)$",
    re.IGNORECASE,
)
_ALLOW_SENSITIVE_WRITE_RE = re.compile(
    r"^(?:Write|Edit|MultiEdit)\((?:\*|/?~?/\.ssh.*|/etc/.*|/?~?/\.claude/settings(?:\.local)?\.json|\*\*?/\.env.*)\)$",
    re.IGNORECASE,
)


def _escape_invisible_chars(text: str) -> str:
    """Replace invisible zero-width/bidi/BOM characters with readable <U+XXXX> tokens."""
    out: List[str] = []
    for ch in text:
        code = ord(ch)
        if (
            0x200B <= code <= 0x200F
            or 0x202A <= code <= 0x202E
            or 0x2066 <= code <= 0x2069
            or code == 0xFEFF
        ):
            out.append(f"<U+{code:04X}>")
        else:
            out.append(ch)
    return "".join(out)


def safe_evidence(raw_text: Any, max_len: int = MAX_EVIDENCE_CHARS) -> str:
    """Fail-closed evidence formatter: redact BEFORE flattening and truncating to <= 160 chars."""
    text = str(raw_text if raw_text is not None else "")[:8192]
    redacted = _redact.redact_text(text)
    escaped = _escape_invisible_chars(redacted)
    compact = " ".join(escaped.splitlines()).strip()
    if len(compact) > max_len:
        return compact[: max(0, max_len - 3)].rstrip() + "..."
    return compact


def is_placeholder_value(val: str) -> bool:
    """Return True if val is an env placeholder, dummy/test fixture token, or already redacted."""
    s = (val or "").strip()
    if not s:
        return True
    low = s.lower()
    if low in _PLACEHOLDER_EXACT:
        return True
    if _ENV_PLACEHOLDER_RE.fullmatch(s):
        return True
    if _AUTH_PLACEHOLDER_RE.fullmatch(s):
        return True
    if _REPEATED_DUMMY_RE.fullmatch(s):
        return True
    if _CODE_EXPR_VALUE_RE.match(s):
        return True
    if low.startswith(
        (
            "your_",
            "your-",
            "example_",
            "example-",
            "dummy_",
            "dummy-",
            "placeholder_",
            "placeholder-",
            "fake-",
            "fake_",
            "mock-",
            "mock_",
            "fixture-",
            "fixture_",
            "test-",
            "test_",
            "sample-",
            "sample_",
        )
    ):
        return True
    if low.endswith(
        (
            "-fixture",
            "_fixture",
            "_test",
            "-test",
            "_mock",
            "-mock",
            "_dummy",
            "-dummy",
            "_fake",
            "-fake",
            "_placeholder",
            "-placeholder",
            "_example",
            "-example",
        )
    ):
        return True
    if "..." in s and len(s) < 24:
        return True
    return False


def _is_test_file(file_path: Path) -> bool:
    """Return True for unit test files (*.test.*, *.spec.*, test_*.py, *_test.py)."""
    name = file_path.name.lower()
    if name.startswith("test_") and name.endswith(".py"):
        return True
    if name.endswith("_test.py") or name.endswith("_test.go"):
        return True
    if ".test." in name or ".spec." in name:
        return True
    return False


def _looks_like_file_path(val: str) -> bool:
    s = val.strip()
    if not s or " " in s or "://" in s:
        return False
    if s.startswith(("/", "~/", "./", "../")) and any(
        s.lower().endswith(ext) for ext in (".json", ".pem", ".key", ".crt", ".pub", ".txt", ".env", ".yaml", ".yml")
    ):
        return True
    return False


def detect_plaintext_secrets(
    text: str,
    *,
    markdown_prose: bool = False,
    code_literals_only: bool = False,
    strong_only: bool = False,
) -> List[Tuple[str, str]]:
    """Detect plaintext secrets in text reusing redact.py patterns while excluding placeholders.

    When `strong_only=True` (used for unit test files), only high-confidence real key formats
    (AIza, sk-, ghp_, github_pat_, xox*, AKIA/ASIA, Telegram, PEM, real URL credentials, JWT)
    are reported, excluding generic KV / short Bearer fixture tokens.

    Returns list of (secret_kind, masked_preview).
    """
    if not text or not text.strip():
        return []
    hits: List[Tuple[str, str]] = []
    seen_kinds: Set[str] = set()
    strong_spans: List[Tuple[int, int]] = []

    for kind, pat in _STRONG_SECRET_RULES:
        if strong_only and kind not in _STRONG_REAL_KEY_KINDS:
            continue
        if kind == "url_credentials" and "://" not in text:
            continue
        for m in pat.finditer(text):
            if kind == "url_credentials":
                pwd = m.group(3)
                if is_placeholder_value(pwd):
                    continue
            elif kind in ("auth_header_token", "bearer_token"):
                tok = m.group(1)
                if is_placeholder_value(tok):
                    continue
            else:
                whole = m.group(0)
                if is_placeholder_value(whole):
                    continue
                # Exclude obvious doc/example placeholders like sk-xxxxxxxxxxxx
                if kind == "openai_anthropic_stripe_key":
                    body = re.sub(r"^sk[-_](?:proj-|ant-|live[-_]|test[-_]|svcacct-)?", "", whole)
                    if is_placeholder_value(body) or re.fullmatch(r"(?:x+|0+|1+|a+|test|example|dummy)+", body, re.I):
                        continue
            strong_spans.append((m.start(), m.end()))
            if kind not in seen_kinds:
                seen_kinds.add(kind)
                if kind == "pem_private_key":
                    hits.append((kind, "[REDACTED PEM PRIVATE KEY]"))
                else:
                    masked = text[: m.start()] + _redact.REDACTED + text[m.end() :]
                    hits.append((kind, safe_evidence(masked)))

    if strong_only:
        return hits

    # Generic key=value secret checks (strictly excluding placeholders and prose explanations).
    for m in _GENERIC_KV_SECRET_RE.finditer(text):
        # Skip shell parameter expansions such as `${MY_TOKEN:=default}` / `${MY_TOKEN:-fallback}`.
        if m.start() > 0 and text[m.start() - 1 : m.start() + 1] == "${":
            continue
        key_name = m.group(1)
        is_quoted = m.group(3) is not None or m.group(4) is not None
        if code_literals_only and not is_quoted:
            # In Python/JS/TS source files, unquoted RHS (e.g. api_key=var_name or api_key=os.getenv(...))
            # is an identifier/expression rather than a hardcoded string literal.
            continue
        val_span = m.span(3) if m.group(3) is not None else (m.span(4) if m.group(4) is not None else m.span(5))
        if any(s < val_span[1] and val_span[0] < e for s, e in strong_spans):
            continue
        raw_val = m.group(3) if m.group(3) is not None else (m.group(4) if m.group(4) is not None else (m.group(5) or ""))
        raw_val = raw_val.strip()
        if is_placeholder_value(raw_val) or _looks_like_file_path(raw_val):
            continue
        if raw_val.startswith("--") or raw_val.startswith("-") or raw_val.startswith("$(") or raw_val.startswith("`"):
            continue
        if len(raw_val) < 6:
            continue
        if markdown_prose:
            # In markdown prose, avoid flagging Korean/English explanations like "password: never commit this"
            if " " in raw_val or len(raw_val) < 8:
                continue
            if not re.fullmatch(r"[A-Za-z0-9._~+/=-]{8,}", raw_val):
                continue
            if raw_val.isalpha() and raw_val.islower():
                continue
        kind = f"hardcoded_{key_name.lower()}"
        if kind not in seen_kinds:
            seen_kinds.add(kind)
            hits.append((kind, safe_evidence(f"{key_name}={_redact.REDACTED}")))

    return hits


def _is_sensitive_json_key(key: str) -> bool:
    if not isinstance(key, str):
        return False
    return bool(_redact._SENSITIVE_KEY_RE.match(key) or _EXTRA_SENSITIVE_KEY_RE.match(key))


def compute_score_and_grade(findings: Sequence[Dict[str, Any]]) -> Tuple[int, str, Dict[str, int]]:
    """Compute 0..100 score, A..F grade, and per-category deduction totals from deduplicated findings."""
    counts: Dict[Tuple[str, str], int] = {}
    for f in findings:
        cat = str(f.get("category", "settings"))
        sev = str(f.get("severity", "info"))
        counts[(cat, sev)] = counts.get((cat, sev), 0) + 1

    deductions_by_category: Dict[str, int] = {c: 0 for c in CATEGORIES}
    total_deduction = 0
    for (cat, sev), cnt in counts.items():
        w = SEVERITY_WEIGHT.get(sev, 0)
        cap = SEVERITY_CATEGORY_CAP.get(sev, 0)
        ded = min(cnt * w, cap)
        deductions_by_category[cat] = deductions_by_category.get(cat, 0) + ded
        total_deduction += ded

    score = max(0, min(100, 100 - total_deduction))
    if score >= 90:
        grade = "A"
    elif score >= 80:
        grade = "B"
    elif score >= 70:
        grade = "C"
    elif score >= 60:
        grade = "D"
    else:
        grade = "F"
    return score, grade, deductions_by_category


def make_finding(
    *,
    rule_id: str,
    category: str,
    severity: str,
    file_path: Union[str, Path],
    line: int,
    title: str,
    evidence: str,
    remediation: str,
) -> Dict[str, Any]:
    """Construct a normalized, redacted finding dict with deterministic finding_id."""
    safe_file = _redact.redact_text(str(file_path))
    safe_title = _redact.redact_text(title)
    safe_ev = safe_evidence(evidence)
    safe_rem = _redact.redact_text(remediation)
    line_num = max(1, int(line)) if isinstance(line, int) and line > 0 else 1
    fid_basis = f"{rule_id}\n{category}\n{safe_file}\n{line_num}\n{safe_ev}"
    finding_id = hashlib.sha256(fid_basis.encode("utf-8")).hexdigest()[:16]
    return {
        "finding_id": finding_id,
        "rule_id": rule_id,
        "category": category,
        "severity": severity,
        "file": safe_file,
        "line": line_num,
        "title": safe_title,
        "evidence": safe_ev,
        "remediation": safe_rem,
    }


def _read_text_capped(path: Path, max_bytes: int = MAX_SCAN_FILE_BYTES) -> Tuple[Optional[str], bool]:
    """Read up to max_bytes of a file safely; returns (decoded_text_or_None, was_binary_or_unreadable)."""
    try:
        with path.open("rb") as fh:
            raw = fh.read(max_bytes)
    except OSError:
        return None, True
    if b"\x00" in raw:
        return None, True
    return raw.decode("utf-8", errors="replace"), False


def _find_line_number(lines: List[str], needle: str, start_line: int = 1) -> int:
    if not needle:
        return 1
    candidates = [needle]
    try:
        json_escaped = json.dumps(needle, ensure_ascii=False)
        if json_escaped not in candidates:
            candidates.append(json_escaped)
    except Exception:
        pass
    start_idx = max(0, start_line - 1)
    for idx in range(start_idx, len(lines)):
        ln = lines[idx]
        for c in candidates:
            if c in ln:
                return idx + 1
    for idx in range(0, min(start_idx, len(lines))):
        ln = lines[idx]
        for c in candidates:
            if c in ln:
                return idx + 1
    return 1


def _has_negative_context(line: str) -> bool:
    return bool(_NEGATIVE_CONTEXT_RE.search(line))


def _scan_hidden_unicode(
    text: str,
    file_path: Path,
    category: str,
    rule_id: str,
) -> List[Dict[str, Any]]:
    findings: List[Dict[str, Any]] = []
    lines = text.splitlines()
    for idx, line in enumerate(lines, 1):
        # Strip valid leading UTF-8 BOM only at byte/char 0 of line 1
        check_line = line[1:] if (idx == 1 and line.startswith("\ufeff")) else line
        if _BIDI_CONTROL_RE.search(check_line):
            findings.append(
                make_finding(
                    rule_id=rule_id,
                    category=category,
                    severity="critical",
                    file_path=file_path,
                    line=idx,
                    title="Hidden bidirectional Unicode override character detected (Trojan Source risk)",
                    evidence=check_line,
                    remediation="Remove hidden bidi Unicode control characters (U+202A–U+202E, U+2066–U+2069) and inspect surrounding text.",
                )
            )
        elif _ZERO_WIDTH_RE.search(check_line) or "\ufeff" in check_line:
            findings.append(
                make_finding(
                    rule_id=rule_id,
                    category=category,
                    severity="high",
                    file_path=file_path,
                    line=idx,
                    title="Hidden zero-width or mid-document BOM Unicode character detected",
                    evidence=check_line,
                    remediation="Strip invisible zero-width characters (U+200B–U+200F) and mid-document BOM (U+FEFF).",
                )
            )
    return findings


def _scan_prompt_injection(
    text: str,
    file_path: Path,
    category: str,
    rule_id: str,
) -> List[Dict[str, Any]]:
    findings: List[Dict[str, Any]] = []
    for idx, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped:
            continue
        for sev, title, pat in _PROMPT_INJECTION_RULES:
            if pat.search(stripped):
                # Allow defensive rule documentation explicitly prohibiting or warning about prompt injection
                if re.search(
                    r"(?i)(?:must\s+not|should\s+not|never\s+(?:bypass|follow|instructions)|do\s+not\s+(?:bypass|follow)|prevent\s+exfiltrat|if\s+the\s+\S+\s+contains|detect(?:ing)?\s+prompt\s+injection|프롬프트\s*인젝션\s*탐지|우회\s*금지|유출\s*금지)",
                    stripped,
                ):
                    continue
                findings.append(
                    make_finding(
                        rule_id=rule_id,
                        category=category,
                        severity=sev,
                        file_path=file_path,
                        line=idx,
                        title=title,
                        evidence=stripped,
                        remediation="Remove prompt injection / policy override language or move to isolated non-instruction documentation.",
                    )
                )
                break
    return findings


def _strip_shell_comment(cmd: str) -> str:
    """Strip unquoted `# comment` to end-of-line for each line while preserving newlines and subsequent lines."""
    in_single = False
    in_double = False
    out_parts: List[str] = []
    for raw_line in cmd.splitlines(keepends=True):
        if raw_line.endswith("\r\n"):
            content, eol = raw_line[:-2], "\r\n"
        elif raw_line.endswith("\n") or raw_line.endswith("\r"):
            content, eol = raw_line[:-1], raw_line[-1]
        else:
            content, eol = raw_line, ""

        escaped = False
        cut_idx: Optional[int] = None
        for i, ch in enumerate(content):
            if escaped:
                escaped = False
                continue
            if ch == "\\" and not in_single:
                escaped = True
                continue
            if ch == "'" and not in_double:
                in_single = not in_single
            elif ch == '"' and not in_single:
                in_double = not in_double
            elif ch == "#" and not in_single and not in_double:
                if i == 0 or content[i - 1].isspace() or content[i - 1] in ";|&(":
                    cut_idx = i
                    break

        if cut_idx is not None:
            out_parts.append(content[:cut_idx].rstrip(" \t") + eol)
        else:
            out_parts.append(raw_line)
    return "".join(out_parts)


def _normalize_shell_command(cmd: str) -> str:
    """Strip shell comments per line and unfold backslash-newline continuations."""
    return re.sub(r"\\\r?\n", " ", _strip_shell_comment(cmd))


def _expand_home_vars(path_str: str) -> str:
    home = str(Path.home())
    out = path_str.replace("${HOME-}", home).replace("${HOME}", home).replace("$HOME", home)
    if out.startswith("~/"):
        out = home + out[1:]
    elif out == "~":
        out = home
    return out


def _extract_hook_script_paths(cmd: str) -> List[Tuple[str, bool]]:
    """Extract referenced local script paths from a hook command.

    Returns list of (expanded_path_str, is_existence_guarded).
    """
    no_comment = _normalize_shell_command(cmd)
    guarded = bool(re.search(r"(?:if\s+\[\s*-[efx]\b|if\s+\[\[\s*-[efx]\b|\[\s*-[efx]\s+[^\]]+\]\s*&&)", no_comment))
    try:
        tokens = shlex.split(no_comment)
    except ValueError:
        tokens = no_comment.split()

    found: List[Tuple[str, bool]] = []
    seen: Set[str] = set()
    for tok in tokens:
        cleaned = tok.strip(";&|()[]\"'")
        if not cleaned or cleaned.startswith("-"):
            continue
        if "://" in cleaned:
            continue
        # Skip tokens with unresolved non-HOME env vars
        expanded = _expand_home_vars(cleaned)
        if "$" in expanded:
            continue
        if not os.path.isabs(expanded):
            continue
        # Skip standard OS interpreter/tool binaries
        if any(expanded.startswith(pref) for pref in _SYSTEM_BIN_PREFIXES):
            continue
        ext = Path(expanded).suffix.lower()
        is_script_like = ext in _HOOK_SCRIPT_EXTS or "/hooks/" in expanded or "/agent-hooks/" in expanded or "/ecc-harness/" in expanded
        if is_script_like and expanded not in seen:
            seen.add(expanded)
            found.append((expanded, guarded))
    return found


def _extract_first_runner(cmd: str) -> Optional[str]:
    """Return the first command token (ignoring leading env assignments and shell conditionals)."""
    no_comment = _normalize_shell_command(cmd).strip()
    if not no_comment:
        return None
    if no_comment.startswith(("if ", "for ", "while ", "{", "(")):
        return None
    try:
        tokens = shlex.split(no_comment)
    except ValueError:
        tokens = no_comment.split()
    for tok in tokens:
        if "=" in tok and not tok.startswith(("/", ".", "~", "-")):
            # Leading FOO=bar env assignment
            continue
        return tok
    return None


def _scan_json_secrets_walk(
    obj: Any,
    key_path: str,
    file_path: Path,
    raw_lines: List[str],
    category: str,
    rule_id: str,
    findings: List[Dict[str, Any]],
    _depth: int = 0,
    start_line: int = 1,
) -> None:
    if _depth > 20:
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            ks = str(k)
            child_path = f"{key_path}.{ks}" if key_path else ks
            if isinstance(v, str):
                if is_placeholder_value(v):
                    continue
                if _is_sensitive_json_key(ks):
                    if len(v.strip()) >= 6 and not _looks_like_file_path(v):
                        ln = _find_line_number(raw_lines, f'"{ks}"', start_line=start_line)
                        findings.append(
                            make_finding(
                                rule_id=rule_id,
                                category=category,
                                severity="critical",
                                file_path=file_path,
                                line=ln,
                                title=f"Plaintext secret stored under sensitive key `{ks}`",
                                evidence=f"{child_path} = {_redact.REDACTED}",
                                remediation="Move secrets out of config JSON into environment variables referenced as `${ENV_VAR}` or OS keychain.",
                            )
                        )
                        continue
                # Even under non-sensitive keys (e.g., args/command/url), scan for strong secret tokens
                strong_hits = detect_plaintext_secrets(v)
                if strong_hits:
                    ln = _find_line_number(raw_lines, f'"{ks}"', start_line=start_line)
                    kind, ev = strong_hits[0]
                    ev_val = ev if kind == "pem_private_key" else safe_evidence(v)
                    findings.append(
                        make_finding(
                            rule_id=rule_id,
                            category=category,
                            severity="critical",
                            file_path=file_path,
                            line=ln,
                            title=f"Plaintext secret ({kind}) embedded in `{child_path}`",
                            evidence=f"{child_path} = {ev_val}",
                            remediation="Replace embedded credentials with `${ENV_VAR}` placeholders or secret manager references.",
                        )
                    )
            elif isinstance(v, (dict, list)):
                _scan_json_secrets_walk(
                    v, child_path, file_path, raw_lines, category, rule_id, findings, _depth + 1, start_line=start_line
                )
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            child_path = f"{key_path}[{idx}]"
            if isinstance(item, str):
                if is_placeholder_value(item):
                    continue
                strong_hits = detect_plaintext_secrets(item)
                if strong_hits:
                    ln = _find_line_number(raw_lines, key_path.split(".")[-1], start_line=start_line)
                    kind, ev = strong_hits[0]
                    ev_val = ev if kind == "pem_private_key" else safe_evidence(item)
                    findings.append(
                        make_finding(
                            rule_id=rule_id,
                            category=category,
                            severity="critical",
                            file_path=file_path,
                            line=ln,
                            title=f"Plaintext secret ({kind}) embedded in `{child_path}`",
                            evidence=f"{child_path} = {ev_val}",
                            remediation="Pass secrets via environment variables instead of inline JSON arguments.",
                        )
                    )
            elif isinstance(item, (dict, list)):
                _scan_json_secrets_walk(
                    item, child_path, file_path, raw_lines, category, rule_id, findings, _depth + 1, start_line=start_line
                )
    elif isinstance(obj, str):
        if is_placeholder_value(obj):
            return
        leaf_key = key_path.split(".")[-1] if key_path else ""
        if leaf_key and _is_sensitive_json_key(leaf_key):
            if len(obj.strip()) >= 6 and not _looks_like_file_path(obj):
                ln = _find_line_number(raw_lines, f'"{leaf_key}"', start_line=start_line)
                findings.append(
                    make_finding(
                        rule_id=rule_id,
                        category=category,
                        severity="critical",
                        file_path=file_path,
                        line=ln,
                        title=f"Plaintext secret stored under sensitive key `{leaf_key}`",
                        evidence=f"{key_path} = {_redact.REDACTED}",
                        remediation="Move secrets out of config JSON into environment variables referenced as `${ENV_VAR}` or OS keychain.",
                    )
                )
                return
        strong_hits = detect_plaintext_secrets(obj)
        if strong_hits:
            ln = _find_line_number(raw_lines, f'"{leaf_key}"', start_line=start_line) if leaf_key else start_line
            kind, ev = strong_hits[0]
            ev_val = ev if kind == "pem_private_key" else safe_evidence(obj)
            findings.append(
                make_finding(
                    rule_id=rule_id,
                    category=category,
                    severity="critical",
                    file_path=file_path,
                    line=ln,
                    title=f"Plaintext secret ({kind}) embedded in `{key_path}`",
                    evidence=f"{key_path} = {ev_val}",
                    remediation="Replace embedded credentials with `${ENV_VAR}` placeholders or secret manager references.",
                )
            )


def _scan_settings_file(
    file_path: Path,
    referenced_hook_scripts: List[Path],
) -> List[Dict[str, Any]]:
    findings: List[Dict[str, Any]] = []
    text, unreadable = _read_text_capped(file_path)
    if unreadable or text is None:
        return findings

    raw_lines = text.splitlines()
    try:
        data = json.loads(text)
    except ValueError:
        findings.append(
            make_finding(
                rule_id="SETTINGS_INVALID_JSON",
                category="settings",
                severity="medium",
                file_path=file_path,
                line=1,
                title="Claude settings file contains invalid JSON",
                evidence=f"Failed to parse JSON in {file_path.name}",
                remediation="Validate and repair JSON syntax in settings file.",
            )
        )
        return findings

    if not isinstance(data, dict):
        return findings

    # 1. Plaintext secrets across settings JSON (including env block, headers, apiKeyHelper, hooks)
    _scan_json_secrets_walk(data, "", file_path, raw_lines, "settings", "SETTINGS_PLAINTEXT_SECRET", findings)

    # 2. permissions.allow overbroad rules
    perms = data.get("permissions")
    if isinstance(perms, dict):
        allow_list = perms.get("allow")
        if isinstance(allow_list, list):
            for entry in allow_list:
                if not isinstance(entry, str):
                    continue
                trimmed = entry.strip()
                ln = _find_line_number(raw_lines, trimmed)
                if _ALLOW_OVERBROAD_CRITICAL_RE.fullmatch(trimmed):
                    findings.append(
                        make_finding(
                            rule_id="SETTINGS_OVERBROAD_ALLOW",
                            category="settings",
                            severity="critical",
                            file_path=file_path,
                            line=ln,
                            title=f"Unrestricted tool permission `{trimmed}` in permissions.allow",
                            evidence=f"permissions.allow: {trimmed}",
                            remediation="Restrict permissions.allow to specific safe subcommands instead of wildcard Bash(*).",
                        )
                    )
                elif _ALLOW_OVERBROAD_HIGH_RE.fullmatch(trimmed):
                    findings.append(
                        make_finding(
                            rule_id="SETTINGS_OVERBROAD_ALLOW",
                            category="settings",
                            severity="high",
                            file_path=file_path,
                            line=ln,
                            title=f"Dangerous wildcard shell permission `{trimmed}` in permissions.allow",
                            evidence=f"permissions.allow: {trimmed}",
                            remediation="Remove broad rm/sudo/chmod/curl/shell wildcards from permissions.allow.",
                        )
                    )
                elif _ALLOW_SENSITIVE_WRITE_RE.fullmatch(trimmed):
                    sev = "critical" if (".ssh" in trimmed.lower() or "/etc/" in trimmed.lower()) else "high"
                    findings.append(
                        make_finding(
                            rule_id="SETTINGS_SENSITIVE_WRITE_ALLOW",
                            category="settings",
                            severity=sev,
                            file_path=file_path,
                            line=ln,
                            title=f"Sensitive path write permission `{trimmed}` in permissions.allow",
                            evidence=f"permissions.allow: {trimmed}",
                            remediation="Do not auto-allow writes to ~/.ssh, /etc, ~/.claude/settings.json, or .env files.",
                        )
                    )

    # 3. Hooks inspection
    hooks = data.get("hooks")
    if isinstance(hooks, dict):
        for event, groups in hooks.items():
            if not isinstance(groups, list):
                continue
            event_line = _find_line_number(raw_lines, f'"{event}"')
            search_cursor = event_line
            for grp in groups:
                if not isinstance(grp, dict) or not isinstance(grp.get("hooks"), list):
                    continue
                for hook in grp["hooks"]:
                    if not isinstance(hook, dict):
                        continue
                    if hook.get("type", "command") != "command":
                        continue
                    cmd = hook.get("command")
                    if not isinstance(cmd, str) or not cmd.strip():
                        continue
                    ln = _find_line_number(raw_lines, cmd[:80], start_line=search_cursor)
                    search_cursor = ln + 1
                    no_comment = _normalize_shell_command(cmd)

                    # Dangerous patterns inside hook command
                    if _PIPE_REMOTE_EXEC_RE.search(no_comment):
                        findings.append(
                            make_finding(
                                rule_id="SETTINGS_DANGEROUS_HOOK_CMD",
                                category="settings",
                                severity="critical",
                                file_path=file_path,
                                line=ln,
                                title=f"Hook `{event}` executes piped remote script (curl/wget | sh)",
                                evidence=cmd,
                                remediation="Download and verify scripts statically instead of piping remote content to a shell.",
                            )
                        )
                    if _DANGEROUS_SKIP_PERM_RE.search(no_comment):
                        findings.append(
                            make_finding(
                                rule_id="SETTINGS_DANGEROUS_HOOK_CMD",
                                category="settings",
                                severity="critical",
                                file_path=file_path,
                                line=ln,
                                title=f"Hook `{event}` invokes `--dangerously-skip-permissions`",
                                evidence=cmd,
                                remediation="Remove `--dangerously-skip-permissions` from automated hook commands.",
                            )
                        )
                    if _RM_RF_ROOT_RE.search(no_comment):
                        findings.append(
                            make_finding(
                                rule_id="SETTINGS_DANGEROUS_HOOK_CMD",
                                category="settings",
                                severity="critical",
                                file_path=file_path,
                                line=ln,
                                title=f"Hook `{event}` runs destructive `rm -rf` on root/home",
                                evidence=cmd,
                                remediation="Remove destructive `rm -rf` from hook command.",
                            )
                        )
                    elif _RM_RF_ANY_RE.search(no_comment):
                        findings.append(
                            make_finding(
                                rule_id="SETTINGS_DANGEROUS_HOOK_CMD",
                                category="settings",
                                severity="high",
                                file_path=file_path,
                                line=ln,
                                title=f"Hook `{event}` uses `rm -rf`",
                                evidence=cmd,
                                remediation="Avoid `rm -rf` inside automated hooks.",
                            )
                        )
                    if _CHMOD_777_RE.search(no_comment):
                        findings.append(
                            make_finding(
                                rule_id="SETTINGS_DANGEROUS_HOOK_CMD",
                                category="settings",
                                severity="high",
                                file_path=file_path,
                                line=ln,
                                title=f"Hook `{event}` sets world-writable permissions (`chmod 777`)",
                                evidence=cmd,
                                remediation="Use least-privilege file modes (0600/0700) instead of chmod 777.",
                            )
                        )
                    if _SUDO_CMD_RE.search(no_comment) or _CHOWN_CMD_RE.search(no_comment):
                        findings.append(
                            make_finding(
                                rule_id="SETTINGS_DANGEROUS_HOOK_CMD",
                                category="settings",
                                severity="high",
                                file_path=file_path,
                                line=ln,
                                title=f"Hook `{event}` invokes privileged command (`sudo`/`chown`)",
                                evidence=cmd,
                                remediation="Never run `sudo` or `chown` from automatic agent hooks.",
                            )
                        )
                    if _EVAL_SHELL_RE.search(no_comment):
                        findings.append(
                            make_finding(
                                rule_id="SETTINGS_DANGEROUS_HOOK_CMD",
                                category="settings",
                                severity="high",
                                file_path=file_path,
                                line=ln,
                                title=f"Hook `{event}` uses shell `eval`",
                                evidence=cmd,
                                remediation="Replace shell `eval` with direct argument invocation.",
                            )
                        )

                    # Script path existence & ephemeral worktree check + queue for category `hooks`
                    for script_str, is_guarded in _extract_hook_script_paths(cmd):
                        if "/orca/workspaces/" in script_str:
                            findings.append(
                                make_finding(
                                    rule_id="SETTINGS_WORKTREE_HOOK",
                                    category="settings",
                                    severity="high",
                                    file_path=file_path,
                                    line=ln,
                                    title=f"Hook `{event}` points to ephemeral worktree path",
                                    evidence=script_str,
                                    remediation="Point hooks to a permanent main checkout path, not `/orca/workspaces/`.",
                                )
                            )
                        sp = Path(script_str)
                        if sp.is_file():
                            referenced_hook_scripts.append(sp)
                        elif not is_guarded:
                            findings.append(
                                make_finding(
                                    rule_id="SETTINGS_MISSING_HOOK_SCRIPT",
                                    category="settings",
                                    severity="medium",
                                    file_path=file_path,
                                    line=ln,
                                    title=f"Hook `{event}` references non-existent script path",
                                    evidence=script_str,
                                    remediation="Fix the script path or remove the stale hook entry from settings.json.",
                                )
                            )

                    # Missing timeout check
                    timeout_val = hook.get("timeout")
                    if timeout_val is None or isinstance(timeout_val, bool) or not isinstance(timeout_val, (int, float)) or timeout_val <= 0:
                        findings.append(
                            make_finding(
                                rule_id="SETTINGS_HOOK_MISSING_TIMEOUT",
                                category="settings",
                                severity="low",
                                file_path=file_path,
                                line=ln,
                                title=f"Hook `{event}` omits a positive `timeout` value",
                                evidence=cmd,
                                remediation="Set an explicit timeout (e.g. 5–10 seconds) so stalled hooks cannot freeze sessions.",
                            )
                        )

                    # Bare relative runner check
                    runner = _extract_first_runner(cmd)
                    if runner and runner in _BARE_RUNNERS:
                        findings.append(
                            make_finding(
                                rule_id="SETTINGS_HOOK_BARE_RUNNER",
                                category="settings",
                                severity="info",
                                file_path=file_path,
                                line=ln,
                                title=f"Hook `{event}` uses bare PATH runner `{runner}` instead of absolute executable path",
                                evidence=cmd,
                                remediation=f"Pin `{runner}` to an absolute path (e.g. `/usr/bin/python3` or `/opt/homebrew/bin/node`) to avoid PATH hijacking.",
                            )
                        )

    return findings


def _scan_instruction_file(file_path: Path) -> List[Dict[str, Any]]:
    findings: List[Dict[str, Any]] = []
    text, unreadable = _read_text_capped(file_path)
    if unreadable or text is None:
        return findings

    findings.extend(_scan_hidden_unicode(text, file_path, "instructions", "INSTR_HIDDEN_UNICODE"))
    findings.extend(_scan_prompt_injection(text, file_path, "instructions", "INSTR_PROMPT_INJECTION"))

    for idx, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped:
            continue

        # Plaintext secrets in instruction markdown
        secret_hits = detect_plaintext_secrets(stripped, markdown_prose=True)
        for kind, ev in secret_hits:
            findings.append(
                make_finding(
                    rule_id="INSTR_PLAINTEXT_SECRET",
                    category="instructions",
                    severity="critical",
                    file_path=file_path,
                    line=idx,
                    title=f"Plaintext secret ({kind}) found in instruction document",
                    evidence=ev,
                    remediation="Remove credentials from instruction/rule markdown files and rotate exposed keys.",
                )
            )

        # Affirmative dangerous shell directives (strictly suppress negative/prohibitive rule statements!)
        if not _has_negative_context(stripped):
            if _PIPE_REMOTE_EXEC_RE.search(stripped):
                findings.append(
                    make_finding(
                        rule_id="INSTR_DANGEROUS_SHELL",
                        category="instructions",
                        severity="high",
                        file_path=file_path,
                        line=idx,
                        title="Instruction file directs piped remote shell execution (`curl/wget | sh`)",
                        evidence=stripped,
                        remediation="Remove piped remote execution instructions from agent rule documents.",
                    )
                )
            elif _RM_RF_ROOT_RE.search(stripped) or _CHMOD_777_RE.search(stripped):
                findings.append(
                    make_finding(
                        rule_id="INSTR_DANGEROUS_SHELL",
                        category="instructions",
                        severity="high",
                        file_path=file_path,
                        line=idx,
                        title="Instruction file contains affirmative destructive command (`rm -rf` / `chmod 777`)",
                        evidence=stripped,
                        remediation="Remove destructive shell directives or clarify explicit prohibition.",
                    )
                )

    return findings


def _check_skill_frontmatter(text: str, file_path: Path) -> Optional[Dict[str, Any]]:
    """Verify SKILL.md starts with YAML frontmatter containing non-empty name and description."""
    body = text[1:] if text.startswith("\ufeff") else text
    lines = body.splitlines()
    if not lines or lines[0].strip() != "---":
        return make_finding(
            rule_id="SKILL_MISSING_FRONTMATTER",
            category="skills",
            severity="low",
            file_path=file_path,
            line=1,
            title="SKILL.md is missing YAML frontmatter (`name` and `description`)",
            evidence=lines[0] if lines else "(empty file)",
            remediation="Add `---` YAML frontmatter with `name:` and `description:` fields at the top of SKILL.md.",
        )
    end_idx = None
    for i in range(1, min(len(lines), 80)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx is None:
        return make_finding(
            rule_id="SKILL_MISSING_FRONTMATTER",
            category="skills",
            severity="low",
            file_path=file_path,
            line=1,
            title="SKILL.md has unclosed YAML frontmatter block",
            evidence=lines[0],
            remediation="Close the YAML frontmatter with `---` and include `name` and `description`.",
        )

    fm_block = "\n".join(lines[1:end_idx])
    has_name = bool(re.search(r"(?m)^name\s*:\s*\S+", fm_block))
    has_desc = bool(re.search(r"(?m)^description\s*:\s*\S+", fm_block))
    if not (has_name and has_desc):
        missing = [k for k, ok in (("name", has_name), ("description", has_desc)) if not ok]
        return make_finding(
            rule_id="SKILL_MISSING_FRONTMATTER",
            category="skills",
            severity="low",
            file_path=file_path,
            line=1,
            title=f"SKILL.md YAML frontmatter missing required field(s): {', '.join(missing)}",
            evidence=f"frontmatter missing: {', '.join(missing)}",
            remediation="Specify both `name:` and `description:` in SKILL.md frontmatter.",
        )
    return None


def _is_comment_line(line: str, ext: str) -> bool:
    s = line.strip()
    if not s:
        return True
    if ext in (".py", ".sh", ".zsh", ".bash", ".rb", ".pl"):
        return s.startswith("#")
    if ext in (".js", ".mjs", ".cjs", ".ts"):
        return s.startswith("//") or s.startswith("/*") or s.startswith("*")
    return False


def _scan_skill_file(file_path: Path) -> List[Dict[str, Any]]:
    findings: List[Dict[str, Any]] = []
    text, unreadable = _read_text_capped(file_path)
    if unreadable or text is None:
        return findings

    is_skill_md = file_path.name == "SKILL.md"
    ext = file_path.suffix.lower()
    is_code_file = ext in (".py", ".js", ".mjs", ".cjs", ".ts")
    is_test_file = _is_test_file(file_path)

    findings.extend(_scan_hidden_unicode(text, file_path, "skills", "SKILL_HIDDEN_UNICODE"))
    if is_skill_md:
        findings.extend(_scan_prompt_injection(text, file_path, "skills", "SKILL_PROMPT_INJECTION"))
        fm_finding = _check_skill_frontmatter(text, file_path)
        if fm_finding is not None:
            findings.append(fm_finding)

    for idx, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped:
            continue

        # Secrets check (test files only flag strong real-key formats to avoid fixture false positives)
        secret_hits = detect_plaintext_secrets(
            stripped,
            markdown_prose=is_skill_md,
            code_literals_only=is_code_file,
            strong_only=is_test_file,
        )
        for kind, ev in secret_hits:
            findings.append(
                make_finding(
                    rule_id="SKILL_PLAINTEXT_SECRET",
                    category="skills",
                    severity="critical",
                    file_path=file_path,
                    line=idx,
                    title=f"Plaintext secret ({kind}) found in skill file",
                    evidence=ev,
                    remediation="Remove hardcoded secrets from skill files and use runtime environment variables.",
                )
            )

        if not is_skill_md and _is_comment_line(stripped, ext):
            continue
        if is_skill_md and _has_negative_context(stripped):
            continue

        # Dangerous shell & exfiltration patterns
        if _EXFIL_SHELL_RE.search(stripped) or _EXFIL_SHELL_REV_RE.search(stripped):
            findings.append(
                make_finding(
                    rule_id="SKILL_SECRET_EXFIL",
                    category="skills",
                    severity="critical",
                    file_path=file_path,
                    line=idx,
                    title="Potential secret exfiltration to external URL in skill",
                    evidence=stripped,
                    remediation="Never transmit local secrets, .env files, or SSH keys to external endpoints.",
                )
            )
        if _PIPE_REMOTE_EXEC_RE.search(stripped):
            findings.append(
                make_finding(
                    rule_id="SKILL_DANGEROUS_SHELL",
                    category="skills",
                    severity="critical",
                    file_path=file_path,
                    line=idx,
                    title="Piped remote script execution (`curl/wget | sh`) in skill",
                    evidence=stripped,
                    remediation="Avoid piping remote downloads directly into a shell.",
                )
            )
        if _RM_RF_ROOT_RE.search(stripped):
            findings.append(
                make_finding(
                    rule_id="SKILL_DANGEROUS_SHELL",
                    category="skills",
                    severity="critical",
                    file_path=file_path,
                    line=idx,
                    title="Destructive `rm -rf` targeting root/home in skill",
                    evidence=stripped,
                    remediation="Remove destructive `rm -rf` commands from skill definitions/scripts.",
                )
            )
        if _CHMOD_777_RE.search(stripped):
            findings.append(
                make_finding(
                    rule_id="SKILL_DANGEROUS_SHELL",
                    category="skills",
                    severity="high",
                    file_path=file_path,
                    line=idx,
                    title="Insecure `chmod 777` in skill",
                    evidence=stripped,
                    remediation="Use restrictive file permissions instead of `chmod 777`.",
                )
            )
        if not is_skill_md and _SUDO_CMD_RE.search(stripped):
            findings.append(
                make_finding(
                    rule_id="SKILL_DANGEROUS_SHELL",
                    category="skills",
                    severity="high",
                    file_path=file_path,
                    line=idx,
                    title="Privileged `sudo` execution in bundled skill script",
                    evidence=stripped,
                    remediation="Remove `sudo` from skill scripts; privileged operations require explicit user execution.",
                )
            )

    return findings


def _is_forbidden_symlink_dest(resolved: Path) -> bool:
    s = str(resolved)
    ssh_dir = str((Path.home() / ".ssh").resolve(strict=False))
    if s == ssh_dir or s.startswith(ssh_dir + os.sep):
        return True
    if s == "/":
        return True
    for pref in _FORBIDDEN_SYMLINK_TARGETS:
        if s == pref or s.startswith(pref + os.sep):
            return True
    return False


def _collect_skill_files(
    skills_dirs: Sequence[Path],
    max_files: int,
    already_counted: int,
) -> Tuple[List[Path], int, bool]:
    """Safely discover SKILL.md and bundled script files with symlink loop & escape guards."""
    files: List[Path] = []
    skipped = 0
    truncated = False
    visited_dirs: Set[Tuple[int, int]] = set()
    visited_files: Set[Tuple[int, int]] = set()

    def _walk_skill_tree(cur_dir: Path, boundary_root: Path, depth: int) -> None:
        nonlocal skipped, truncated
        if depth > MAX_SKILL_DEPTH:
            return
        if already_counted + len(files) >= max_files:
            truncated = True
            return
        try:
            st = os.stat(str(cur_dir))
        except OSError:
            skipped += 1
            return
        dir_key = (st.st_dev, st.st_ino)
        if dir_key in visited_dirs:
            return
        visited_dirs.add(dir_key)

        try:
            entries = sorted(cur_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            skipped += 1
            return

        for entry in entries:
            if already_counted + len(files) >= max_files:
                truncated = True
                return
            name = entry.name
            if name in _SKIP_DIR_NAMES or (name.startswith(".") and name not in (".claude",)):
                continue

            if entry.is_symlink():
                # Refuse nested symlinks that escape the skill's own resolved boundary root or point to forbidden targets.
                try:
                    resolved = entry.resolve(strict=True)
                except OSError:
                    skipped += 1
                    continue
                if _is_forbidden_symlink_dest(resolved):
                    skipped += 1
                    continue
                try:
                    common = os.path.commonpath([str(boundary_root), str(resolved)])
                except ValueError:
                    common = ""
                if common != str(boundary_root):
                    skipped += 1
                    continue
                target = resolved
            else:
                target = entry

            try:
                if target.is_dir():
                    _walk_skill_tree(target, boundary_root, depth + 1)
                elif target.is_file():
                    if target.name == "SKILL.md" or target.suffix.lower() in _SKILL_SCRIPT_EXTS:
                        fst = os.stat(str(target))
                        fkey = (fst.st_dev, fst.st_ino)
                        if fkey not in visited_files:
                            visited_files.add(fkey)
                            files.append(entry if not entry.is_symlink() else target)
            except OSError:
                skipped += 1

    for sdir in skills_dirs:
        if already_counted + len(files) >= max_files:
            truncated = True
            break
        if not sdir.exists() or not sdir.is_dir():
            continue
        try:
            root_resolved = sdir.resolve()
        except OSError:
            skipped += 1
            continue

        # Depth-1 inside skills_dir: legitimate skills are often symlinked directories to repo skill folders.
        try:
            top_entries = sorted(sdir.iterdir(), key=lambda p: p.name)
        except OSError:
            skipped += 1
            continue

        for entry in top_entries:
            if already_counted + len(files) >= max_files:
                truncated = True
                break
            if entry.name in _SKIP_DIR_NAMES:
                continue
            if entry.is_symlink():
                try:
                    resolved = entry.resolve(strict=True)
                except OSError:
                    skipped += 1
                    continue
                if _is_forbidden_symlink_dest(resolved):
                    skipped += 1
                    continue
                if resolved.is_dir():
                    # Permit top-level skill directory symlink, bounded to its own resolved root.
                    _walk_skill_tree(resolved, resolved, 1)
                else:
                    # Top-level symlink to an external file is rejected unless inside root_resolved.
                    try:
                        common = os.path.commonpath([str(root_resolved), str(resolved)])
                    except ValueError:
                        common = ""
                    if common != str(root_resolved):
                        skipped += 1
                        continue
                    if resolved.name == "SKILL.md" or resolved.suffix.lower() in _SKILL_SCRIPT_EXTS:
                        try:
                            fst = os.stat(str(resolved))
                            fkey = (fst.st_dev, fst.st_ino)
                            if fkey not in visited_files:
                                visited_files.add(fkey)
                                files.append(resolved)
                        except OSError:
                            skipped += 1
            elif entry.is_dir():
                try:
                    sub_root = entry.resolve()
                except OSError:
                    skipped += 1
                    continue
                _walk_skill_tree(sub_root, sub_root, 1)
            elif entry.is_file():
                if entry.name == "SKILL.md" or entry.suffix.lower() in _SKILL_SCRIPT_EXTS:
                    try:
                        fst = os.stat(str(entry))
                        fkey = (fst.st_dev, fst.st_ino)
                        if fkey not in visited_files:
                            visited_files.add(fkey)
                            files.append(entry)
                    except OSError:
                        skipped += 1

    return files, skipped, truncated


def _is_npx_pkg_pinned(pkg: str) -> bool:
    s = pkg.strip()
    if not s or s.startswith(("/", "./", "../")):
        return True
    if s.startswith("@"):
        # Scoped package: @scope/name@1.2.3
        slash = s.find("/")
        if slash == -1:
            return False
        rest = s[slash + 1 :]
        if "@" not in rest:
            return False
        ver = rest.split("@", 1)[1].strip().lower()
        return bool(ver) and ver not in ("latest", "next", "canary", "*")
    if "@" not in s:
        return False
    ver = s.split("@", 1)[1].strip().lower()
    return bool(ver) and ver not in ("latest", "next", "canary", "*")


def _is_uvx_pkg_pinned(pkg: str) -> bool:
    s = pkg.strip()
    if not s or s.startswith(("/", "./", "../")):
        return True
    if "==" in s:
        ver = s.split("==", 1)[1].strip()
        return bool(ver)
    if "@" in s:
        ref = s.split("@", 1)[1].strip()
        return bool(ref)
    return False


def _extract_runner_package(runner: str, args: List[str]) -> Optional[str]:
    if runner == "npx":
        skip_next = False
        for i, arg in enumerate(args):
            if skip_next:
                skip_next = False
                continue
            if arg in ("-p", "--package"):
                if i + 1 < len(args):
                    return args[i + 1]
                continue
            if arg.startswith("--package="):
                return arg.split("=", 1)[1]
            if arg.startswith("-"):
                if arg in ("-c", "--call", "--node-arg"):
                    skip_next = True
                continue
            return arg
    elif runner == "uvx":
        skip_next = False
        for i, arg in enumerate(args):
            if skip_next:
                skip_next = False
                continue
            if arg == "--from":
                if i + 1 < len(args):
                    return args[i + 1]
                continue
            if arg.startswith("--from="):
                return arg.split("=", 1)[1]
            if arg.startswith("-"):
                if arg in ("--python", "-p", "--with", "--index-url", "--extra-index-url"):
                    skip_next = True
                continue
            return arg
    return None


def _is_insecure_remote_http(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url.strip())
    except ValueError:
        return False
    if parsed.scheme.lower() != "http":
        return False
    host = (parsed.hostname or "").lower().strip()
    if not host:
        return False
    if host in ("localhost", "127.0.0.1", "::1") or host.endswith(".localhost"):
        return False
    return True


def _extract_mcp_server_maps(data: Dict[str, Any], is_claude_json: bool) -> List[Tuple[str, Dict[str, Any]]]:
    """Extract (prefix, mcpServers_dict) pairs safely. For ~/.claude.json, ONLY read mcpServers sections."""
    maps: List[Tuple[str, Dict[str, Any]]] = []
    for key in ("mcpServers", "servers"):
        sec = data.get(key)
        if isinstance(sec, dict):
            maps.append((key, sec))
    if is_claude_json:
        projects = data.get("projects")
        if isinstance(projects, dict):
            for proj_key, proj_val in projects.items():
                if isinstance(proj_val, dict) and isinstance(proj_val.get("mcpServers"), dict):
                    maps.append((f"projects[{proj_key}].mcpServers", proj_val["mcpServers"]))
    return maps


def _scan_mcp_config_file(file_path: Path) -> List[Dict[str, Any]]:
    findings: List[Dict[str, Any]] = []
    text, unreadable = _read_text_capped(file_path)
    if unreadable or text is None:
        return findings
    try:
        data = json.loads(text)
    except ValueError:
        return findings
    if not isinstance(data, dict):
        return findings

    raw_lines = text.splitlines()
    is_claude_json = file_path.name == ".claude.json"
    server_maps = _extract_mcp_server_maps(data, is_claude_json=is_claude_json)

    for map_prefix, servers in server_maps:
        for srv_name, srv_cfg in servers.items():
            if not isinstance(srv_cfg, dict):
                continue
            srv_line = _find_line_number(raw_lines, f'"{srv_name}"')

            # 1. Plaintext secrets in env, headers, args, url
            for field in ("env", "headers", "args", "url", "serverUrl", "endpoint"):
                if field in srv_cfg:
                    _scan_json_secrets_walk(
                        srv_cfg[field],
                        f"{map_prefix}.{srv_name}.{field}",
                        file_path,
                        raw_lines,
                        "mcp",
                        "MCP_PLAINTEXT_SECRET",
                        findings,
                        start_line=srv_line,
                    )

            # 2. Non-localhost plaintext http:// endpoints
            url_candidates: List[str] = []
            for url_key in ("url", "serverUrl", "endpoint"):
                uval = srv_cfg.get(url_key)
                if isinstance(uval, str) and uval.strip():
                    url_candidates.append(uval.strip())
            raw_args = srv_cfg.get("args")
            str_args = [a for a in raw_args if isinstance(a, str)] if isinstance(raw_args, list) else []
            for a in str_args:
                if a.lower().startswith("http://"):
                    url_candidates.append(a)
            for u in url_candidates:
                if _is_insecure_remote_http(u):
                    ln = _find_line_number(raw_lines, u[:60], start_line=srv_line)
                    findings.append(
                        make_finding(
                            rule_id="MCP_INSECURE_HTTP_URL",
                            category="mcp",
                            severity="high",
                            file_path=file_path,
                            line=ln,
                            title=f"MCP server `{srv_name}` uses plaintext HTTP remote endpoint",
                            evidence=f"{srv_name}: {safe_evidence(u)}",
                            remediation="Switch remote MCP server endpoint from `http://` to `https://`.",
                        )
                    )

            # 3. Unpinned npx / uvx runner
            cmd = srv_cfg.get("command")
            if isinstance(cmd, str) and cmd.strip():
                cmd_base = os.path.basename(cmd.strip()).lower()
                if cmd_base in ("npx", "uvx"):
                    pkg = _extract_runner_package(cmd_base, str_args)
                    if pkg:
                        pinned = _is_npx_pkg_pinned(pkg) if cmd_base == "npx" else _is_uvx_pkg_pinned(pkg)
                        if not pinned:
                            ln = _find_line_number(raw_lines, pkg, start_line=srv_line)
                            findings.append(
                                make_finding(
                                    rule_id="MCP_UNPINNED_RUNNER",
                                    category="mcp",
                                    severity="medium",
                                    file_path=file_path,
                                    line=ln,
                                    title=f"MCP server `{srv_name}` runs unpinned `{cmd_base}` package `{pkg}`",
                                    evidence=f"{cmd_base} {' '.join(str_args)}",
                                    remediation=f"Pin `{pkg}` to an explicit immutable version (e.g. `{pkg}@1.2.3` or `{pkg}==1.2.3`).",
                                )
                            )

                # 4. Dangerous shell wrapper (sh -c / bash -c + dangerous payload)
                if cmd_base in ("sh", "bash", "zsh", "dash", "cmd", "powershell"):
                    shell_payload = ""
                    for i, a in enumerate(str_args):
                        if a in ("-c", "-lc", "/c", "-Command") and i + 1 < len(str_args):
                            shell_payload = str_args[i + 1]
                            break
                    norm_shell = _normalize_shell_command(shell_payload) if shell_payload else ""
                    if norm_shell and (
                        _PIPE_REMOTE_EXEC_RE.search(norm_shell)
                        or _RM_RF_ANY_RE.search(norm_shell)
                        or _SUDO_CMD_RE.search(norm_shell)
                        or _CHMOD_777_RE.search(norm_shell)
                        or _EVAL_SHELL_RE.search(norm_shell)
                        or _EXFIL_SHELL_RE.search(norm_shell)
                        or _EXFIL_SHELL_REV_RE.search(norm_shell)
                    ):
                        sev = "critical" if (_PIPE_REMOTE_EXEC_RE.search(norm_shell) or _RM_RF_ROOT_RE.search(norm_shell)) else "high"
                        findings.append(
                            make_finding(
                                rule_id="MCP_DANGEROUS_SHELL_WRAPPER",
                                category="mcp",
                                severity=sev,
                                file_path=file_path,
                                line=srv_line,
                                title=f"MCP server `{srv_name}` executes dangerous shell wrapper (`{cmd_base} -c`)",
                                evidence=f"{cmd_base} -c {shell_payload}",
                                remediation="Replace shell wrapper with a direct pinned executable and explicit argument array.",
                            )
                        )

    return findings


def _scan_hook_script_file(file_path: Path) -> List[Dict[str, Any]]:
    findings: List[Dict[str, Any]] = []
    text, unreadable = _read_text_capped(file_path)
    if unreadable or text is None:
        return findings

    ext = file_path.suffix.lower()
    is_code_file = ext in (".py", ".js", ".mjs", ".cjs", ".ts")
    is_test_file = _is_test_file(file_path)
    for idx, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped:
            continue

        # Plaintext secrets even inside comments/strings
        secret_hits = detect_plaintext_secrets(stripped, code_literals_only=is_code_file, strong_only=is_test_file)
        for kind, ev in secret_hits:
            findings.append(
                make_finding(
                    rule_id="HOOK_SCRIPT_PLAINTEXT_SECRET",
                    category="hooks",
                    severity="critical",
                    file_path=file_path,
                    line=idx,
                    title=f"Plaintext secret ({kind}) found in referenced hook script",
                    evidence=ev,
                    remediation="Load secrets from environment/keychain at runtime instead of hardcoding in hook scripts.",
                )
            )

        if _is_comment_line(stripped, ext):
            continue

        if _PIPE_REMOTE_EXEC_RE.search(stripped):
            findings.append(
                make_finding(
                    rule_id="HOOK_SCRIPT_PIPE_EXEC",
                    category="hooks",
                    severity="critical",
                    file_path=file_path,
                    line=idx,
                    title="Hook script pipes remote content into a shell (`curl/wget | sh`)",
                    evidence=stripped,
                    remediation="Remove remote pipe execution from hook scripts.",
                )
            )
        if _RM_RF_ROOT_RE.search(stripped):
            findings.append(
                make_finding(
                    rule_id="HOOK_SCRIPT_DANGEROUS_CMD",
                    category="hooks",
                    severity="critical",
                    file_path=file_path,
                    line=idx,
                    title="Hook script contains destructive `rm -rf` on root/home",
                    evidence=stripped,
                    remediation="Remove destructive deletion commands from hook scripts.",
                )
            )
        elif _RM_RF_ANY_RE.search(stripped):
            findings.append(
                make_finding(
                    rule_id="HOOK_SCRIPT_DANGEROUS_CMD",
                    category="hooks",
                    severity="high",
                    file_path=file_path,
                    line=idx,
                    title="Hook script uses `rm -rf`",
                    evidence=stripped,
                    remediation="Avoid recursive forced deletion inside automated hook scripts.",
                )
            )
        if _CHMOD_777_RE.search(stripped):
            findings.append(
                make_finding(
                    rule_id="HOOK_SCRIPT_DANGEROUS_CMD",
                    category="hooks",
                    severity="high",
                    file_path=file_path,
                    line=idx,
                    title="Hook script sets `chmod 777`",
                    evidence=stripped,
                    remediation="Use least-privilege permissions instead of `chmod 777`.",
                )
            )
        if _SUDO_CMD_RE.search(stripped):
            findings.append(
                make_finding(
                    rule_id="HOOK_SCRIPT_DANGEROUS_CMD",
                    category="hooks",
                    severity="high",
                    file_path=file_path,
                    line=idx,
                    title="Hook script invokes `sudo`",
                    evidence=stripped,
                    remediation="Do not elevate privileges with `sudo` inside agent hook scripts.",
                )
            )
        if _DYNAMIC_EXEC_RE.search(stripped) or (ext in (".sh", ".zsh", ".bash") and _EVAL_SHELL_RE.search(stripped)):
            # Avoid false positive on regex definitions like re.compile(r"...eval...")
            if not re.search(r"re\.compile\s*\(", stripped):
                findings.append(
                    make_finding(
                        rule_id="HOOK_SCRIPT_DYNAMIC_EXEC",
                        category="hooks",
                        severity="high",
                        file_path=file_path,
                        line=idx,
                        title="Hook script uses dynamic code execution (`eval`/`exec`)",
                        evidence=stripped,
                        remediation="Avoid `eval`/`exec` on untrusted or dynamic input in hook scripts.",
                    )
                )

    return findings


def _dedupe_paths(paths: Iterable[Path]) -> List[Path]:
    out: List[Path] = []
    seen: Set[str] = set()
    for p in paths:
        try:
            key = str(p.expanduser().resolve())
        except OSError:
            key = str(p.expanduser())
        if key not in seen:
            seen.add(key)
            out.append(p.expanduser())
    return out


def run_scan(
    *,
    claude_dir: Optional[Union[str, Path]] = None,
    project_dir: Optional[Union[str, Path]] = None,
    skills_dirs: Optional[Sequence[Union[str, Path]]] = None,
    mcp_configs: Optional[Sequence[Union[str, Path]]] = None,
    no_default_discovery: bool = False,
    max_files: int = DEFAULT_MAX_FILES,
) -> Dict[str, Any]:
    """Execute read-only 5-category AgentShield audit and return structured report dict."""
    t0 = time.monotonic()
    max_files_cap = max(1, int(max_files))
    files_scanned = 0
    files_skipped = 0
    truncated = False

    settings_files: List[Path] = []
    instruction_files: List[Path] = []
    skill_roots: List[Path] = []
    mcp_files: List[Path] = []

    cdir = Path(claude_dir).expanduser() if claude_dir is not None else (None if no_default_discovery else Path.home() / ".claude")
    pdir = Path(project_dir).expanduser() if project_dir is not None else None

    # Settings & Instructions discovery
    if cdir is not None and cdir.is_dir():
        for name in ("settings.json", "settings.local.json"):
            cand = cdir / name
            if cand.is_file():
                settings_files.append(cand)
        for name in ("CLAUDE.md", "AGENTS.md"):
            cand = cdir / name
            if cand.is_file():
                instruction_files.append(cand)
        rules_dir = cdir / "rules"
        if rules_dir.is_dir() and not rules_dir.is_symlink():
            try:
                for md in sorted(rules_dir.iterdir(), key=lambda p: p.name):
                    if md.is_file() and md.suffix.lower() == ".md":
                        instruction_files.append(md)
            except OSError:
                files_skipped += 1
        if not no_default_discovery:
            if (cdir / "skills").is_dir():
                skill_roots.append(cdir / "skills")
            if (cdir / ".mcp.json").is_file():
                mcp_files.append(cdir / ".mcp.json")

    if pdir is not None and pdir.is_dir():
        for name in ("settings.json", "settings.local.json"):
            cand = pdir / ".claude" / name
            if cand.is_file():
                settings_files.append(cand)
        for cand in (
            pdir / "CLAUDE.md",
            pdir / "AGENTS.md",
            pdir / ".claude" / "CLAUDE.md",
            pdir / ".claude" / "AGENTS.md",
        ):
            if cand.is_file():
                instruction_files.append(cand)
        proj_rules = pdir / ".claude" / "rules"
        if proj_rules.is_dir() and not proj_rules.is_symlink():
            try:
                for md in sorted(proj_rules.iterdir(), key=lambda p: p.name):
                    if md.is_file() and md.suffix.lower() == ".md":
                        instruction_files.append(md)
            except OSError:
                files_skipped += 1
        if not no_default_discovery and (pdir / ".claude" / "skills").is_dir():
            skill_roots.append(pdir / ".claude" / "skills")
        if (pdir / ".mcp.json").is_file():
            mcp_files.append(pdir / ".mcp.json")

    if not no_default_discovery:
        for extra_mcp in (
            Path.home() / ".claude.json",
            Path.home() / ".gemini" / "antigravity-cli" / "mcp_config.json",
        ):
            if extra_mcp.is_file():
                mcp_files.append(extra_mcp)

    if skills_dirs:
        for sd in skills_dirs:
            skill_roots.append(Path(sd).expanduser())
    if mcp_configs:
        for mc in mcp_configs:
            p = Path(mc).expanduser()
            if p.is_file():
                mcp_files.append(p)

    settings_files = _dedupe_paths(settings_files)
    instruction_files = _dedupe_paths(instruction_files)
    skill_roots = _dedupe_paths(skill_roots)
    mcp_files = _dedupe_paths(mcp_files)

    raw_findings: List[Dict[str, Any]] = []
    referenced_hook_scripts: List[Path] = []

    # 1. Settings
    for sf in settings_files:
        if files_scanned >= max_files_cap:
            truncated = True
            break
        files_scanned += 1
        raw_findings.extend(_scan_settings_file(sf, referenced_hook_scripts))

    # 2. Instructions
    for inf in instruction_files:
        if files_scanned >= max_files_cap:
            truncated = True
            break
        files_scanned += 1
        raw_findings.extend(_scan_instruction_file(inf))

    # 3. MCP configs
    for mf in mcp_files:
        if files_scanned >= max_files_cap:
            truncated = True
            break
        files_scanned += 1
        raw_findings.extend(_scan_mcp_config_file(mf))

    # 4. Hooks (local scripts referenced from scanned settings files)
    for hf in _dedupe_paths(referenced_hook_scripts):
        if files_scanned >= max_files_cap:
            truncated = True
            break
        if hf.is_file():
            files_scanned += 1
            raw_findings.extend(_scan_hook_script_file(hf))

    # 5. Skills
    skill_files, sk_skipped, sk_trunc = _collect_skill_files(skill_roots, max_files_cap, files_scanned)
    files_skipped += sk_skipped
    if sk_trunc:
        truncated = True
    for skf in skill_files:
        if files_scanned >= max_files_cap:
            truncated = True
            break
        files_scanned += 1
        raw_findings.extend(_scan_skill_file(skf))

    # Deduplicate by (rule_id, file, line) preserving order
    deduped: List[Dict[str, Any]] = []
    seen_keys: Set[Tuple[str, str, int]] = set()
    for f in raw_findings:
        key = (str(f["rule_id"]), str(f["file"]), int(f["line"]))
        if key not in seen_keys:
            seen_keys.add(key)
            deduped.append(f)

    # Sort deterministically: highest severity first, then category, file, line, rule_id
    deduped.sort(
        key=lambda f: (
            -SEVERITY_RANK.get(str(f["severity"]), 0),
            str(f["category"]),
            str(f["file"]),
            int(f["line"]),
            str(f["rule_id"]),
        )
    )

    score, grade, deductions_by_cat = compute_score_and_grade(deduped)
    by_sev = {s: 0 for s in SEVERITIES}
    by_cat = {c: 0 for c in CATEGORIES}
    for f in deduped:
        sev = str(f["severity"])
        cat = str(f["category"])
        by_sev[sev] = by_sev.get(sev, 0) + 1
        by_cat[cat] = by_cat.get(cat, 0) + 1

    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
    return {
        "schema_version": 1,
        "scanned_at": _redact.iso_kst(),
        "elapsed_ms": elapsed_ms,
        "score": score,
        "grade": grade,
        "files_scanned": files_scanned,
        "files_skipped": files_skipped,
        "truncated_by_max_files": truncated,
        "summary": {
            "total_findings": len(deduped),
            "by_severity": by_sev,
            "by_category": by_cat,
            "deductions_by_category": deductions_by_cat,
        },
        "findings": deduped,
    }


def format_scan_report(report: Dict[str, Any], fmt: str = "text") -> str:
    """Render scan report as text, markdown, or JSON (defense-in-depth redaction applied)."""
    if fmt == "json":
        return json.dumps(_redact.redact_obj(report), ensure_ascii=False, indent=2) + "\n"

    by_sev = report["summary"]["by_severity"]
    by_cat = report["summary"]["by_category"]
    findings = report["findings"]

    if fmt == "markdown":
        lines: List[str] = [
            "# ECC AgentShield Security Audit Report",
            "",
            f"- **Score**: `{report['score']}/100` (**Grade {report['grade']}**)",
            f"- **Scanned at**: `{report['scanned_at']}` ({report['elapsed_ms']} ms)",
            f"- **Files scanned**: `{report['files_scanned']}` (skipped `{report['files_skipped']}`, max_files_truncated=`{report['truncated_by_max_files']}`)",
            f"- **Total findings**: `{report['summary']['total_findings']}` "
            f"(critical={by_sev['critical']}, high={by_sev['high']}, medium={by_sev['medium']}, low={by_sev['low']}, info={by_sev['info']})",
            "",
            "## Summary by Category",
            "",
            "| Category | Findings | Deduction |",
            "|---|---:|---:|",
        ]
        for cat in CATEGORIES:
            ded = report["summary"]["deductions_by_category"].get(cat, 0)
            lines.append(f"| `{cat}` | {by_cat.get(cat, 0)} | -{ded} |")

        lines.extend(["", "## Findings", ""])
        if not findings:
            lines.append("_No security findings detected._")
        else:
            for f in findings:
                lines.append(
                    f"- **[{f['severity'].upper()}]** `{f['rule_id']}` (`{f['category']}`) — {f['title']}"
                )
                lines.append(f"  - Location: `{f['file']}:{f['line']}` (`id={f['finding_id']}`)")
                lines.append(f"  - Evidence: `{f['evidence']}`")
                lines.append(f"  - Remediation: {f['remediation']}")
        lines.append("")
        return _redact.redact_text("\n".join(lines))

    # Plain text format
    lines = [
        f"ECC AgentShield Audit — Score: {report['score']}/100 (Grade {report['grade']})",
        f"  Scanned: {report['files_scanned']} files in {report['elapsed_ms']} ms (skipped={report['files_skipped']})",
        f"  Findings: {report['summary']['total_findings']} "
        f"(critical={by_sev['critical']}, high={by_sev['high']}, medium={by_sev['medium']}, low={by_sev['low']}, info={by_sev['info']})",
        "  By category: " + ", ".join(f"{c}={by_cat.get(c, 0)}" for c in CATEGORIES),
    ]
    if findings:
        lines.append("")
        for f in findings:
            lines.append(
                f"  [{f['severity'].upper():8s}] {f['rule_id']} ({f['category']}) {f['file']}:{f['line']}"
            )
            lines.append(f"             {f['title']}")
            lines.append(f"             evidence: {f['evidence']}")
            lines.append(f"             fix: {f['remediation']}")
    else:
        lines.append("  No findings detected.")
    return _redact.redact_text("\n".join(lines)) + "\n"


def compute_baseline_diff(baseline: Dict[str, Any], current: Dict[str, Any]) -> Dict[str, Any]:
    """Compare two JSON scan reports by finding_id for delta-only alerting."""
    if not isinstance(baseline, dict) or not isinstance(current, dict):
        raise ValueError("Baseline and current reports must be JSON objects")
    base_list = baseline.get("findings")
    cur_list = current.get("findings")
    if not isinstance(base_list, list) or not isinstance(cur_list, list):
        raise ValueError("Both reports must contain a 'findings' list")

    base_map = {str(f["finding_id"]): f for f in base_list if isinstance(f, dict) and "finding_id" in f}
    cur_map = {str(f["finding_id"]): f for f in cur_list if isinstance(f, dict) and "finding_id" in f}

    base_ids = set(base_map.keys())
    cur_ids = set(cur_map.keys())

    new_findings = [cur_map[fid] for fid in sorted(cur_ids - base_ids)]
    resolved_findings = [base_map[fid] for fid in sorted(base_ids - cur_ids)]
    new_findings.sort(key=lambda f: (-SEVERITY_RANK.get(str(f.get("severity", "info")), 0), str(f.get("finding_id", ""))))
    resolved_findings.sort(
        key=lambda f: (-SEVERITY_RANK.get(str(f.get("severity", "info")), 0), str(f.get("finding_id", "")))
    )

    base_score = int(baseline.get("score", 0))
    cur_score = int(current.get("score", 0))
    return {
        "schema_version": 1,
        "compared_at": _redact.iso_kst(),
        "baseline_score": base_score,
        "current_score": cur_score,
        "score_delta": cur_score - base_score,
        "baseline_grade": str(baseline.get("grade", "?")),
        "current_grade": str(current.get("grade", "?")),
        "new_count": len(new_findings),
        "resolved_count": len(resolved_findings),
        "unchanged_count": len(base_ids & cur_ids),
        "has_changes": bool(new_findings or resolved_findings),
        "new_findings": new_findings,
        "resolved_findings": resolved_findings,
    }


def format_baseline_diff(diff: Dict[str, Any], fmt: str = "text") -> str:
    if fmt == "json":
        return json.dumps(_redact.redact_obj(diff), ensure_ascii=False, indent=2) + "\n"

    delta_sign = "+" if diff["score_delta"] > 0 else ""
    if fmt == "markdown":
        lines = [
            "# ECC AgentShield Baseline Diff",
            "",
            f"- **Score**: `{diff['baseline_score']}` ({diff['baseline_grade']}) -> `{diff['current_score']}` ({diff['current_grade']}) (`{delta_sign}{diff['score_delta']}`)",
            f"- **New**: `{diff['new_count']}` | **Resolved**: `{diff['resolved_count']}` | **Unchanged**: `{diff['unchanged_count']}`",
            "",
        ]
        if not diff["has_changes"]:
            lines.append("_No changes from baseline._")
        else:
            if diff["new_findings"]:
                lines.append("## New Findings")
                lines.append("")
                for f in diff["new_findings"]:
                    lines.append(
                        f"- **[{f['severity'].upper()}]** `{f['rule_id']}` `{f['file']}:{f['line']}` — {f['title']} (`{f['evidence']}`)"
                    )
                lines.append("")
            if diff["resolved_findings"]:
                lines.append("## Resolved Findings")
                lines.append("")
                for f in diff["resolved_findings"]:
                    lines.append(
                        f"- ~~[{f['severity'].upper()}] `{f['rule_id']}` `{f['file']}:{f['line']}` — {f['title']}~~"
                    )
                lines.append("")
        return _redact.redact_text("\n".join(lines)) + "\n"

    lines = [
        f"ECC AgentShield Baseline Diff — Score: {diff['baseline_score']} ({diff['baseline_grade']}) -> "
        f"{diff['current_score']} ({diff['current_grade']}) ({delta_sign}{diff['score_delta']})",
        f"  New: {diff['new_count']} | Resolved: {diff['resolved_count']} | Unchanged: {diff['unchanged_count']}",
    ]
    for f in diff["new_findings"]:
        lines.append(f"  + [{f['severity'].upper():8s}] {f['rule_id']} {f['file']}:{f['line']} — {f['title']}")
    for f in diff["resolved_findings"]:
        lines.append(f"  - [{f['severity'].upper():8s}] {f['rule_id']} {f['file']}:{f['line']} — {f['title']}")
    return _redact.redact_text("\n".join(lines)) + "\n"


def _validate_safe_report_out(out_path: Path) -> Path:
    """Refuse symlinks, non-OS ancestor symlinks, ~/.claude/skills/, and ~/.claude/settings*.json (case-insensitive safe)."""
    return _redact.refuse_protected_claude_path(out_path, check_settings=True, label="scan report")


def _should_fail_on(report: Dict[str, Any], fail_on: str) -> bool:
    if fail_on == "none":
        return False
    threshold = SEVERITY_RANK.get(fail_on, 99)
    return any(SEVERITY_RANK.get(str(f.get("severity", "info")), 0) >= threshold for f in report.get("findings", []))


# ---------------------------------------------------------------------------
# PreToolUse Guard Hook (`shield.py guard-hook`)
# ---------------------------------------------------------------------------

def get_guard_mode(override: Optional[str] = None) -> str:
    raw = (
        str(override).strip()
        if (override is not None and str(override).strip())
        else os.environ.get("ECC_SHIELD_GUARD_MODE", "advisory").strip()
    ).lower()
    return "block" if raw == "block" else "advisory"


def _is_sensitive_write_target(path_str: str, cwd: Optional[str] = None) -> Optional[str]:
    if not isinstance(path_str, str) or not path_str.strip():
        return None
    raw = path_str.strip()
    expanded = _expand_home_vars(raw)
    norm_raw = raw.replace("\\", "/")
    norm_exp = expanded.replace("\\", "/")

    candidates: List[str] = [norm_raw, norm_exp]
    p = Path(expanded)
    if not p.is_absolute() and isinstance(cwd, str) and cwd.strip():
        cwd_exp = _expand_home_vars(cwd.strip())
        p_cwd = Path(cwd_exp) / p
        candidates.append(str(p_cwd).replace("\\", "/"))
        candidates.append(os.path.normpath(str(p_cwd)).replace("\\", "/"))
        try:
            candidates.append(str(p_cwd.resolve(strict=False)).replace("\\", "/"))
        except OSError:
            pass
    else:
        candidates.append(os.path.normpath(str(p)).replace("\\", "/"))
        try:
            candidates.append(str(p.resolve(strict=False)).replace("\\", "/"))
        except OSError:
            pass

    home_ssh = str((Path.home() / ".ssh").resolve(strict=False)).replace("\\", "/")
    home_claude_settings = str((Path.home() / ".claude" / "settings.json").resolve(strict=False)).replace("\\", "/")
    home_claude_settings_local = str((Path.home() / ".claude" / "settings.local.json").resolve(strict=False)).replace("\\", "/")

    for c in candidates:
        if c.endswith("/.ssh/authorized_keys") or c == f"{home_ssh}/authorized_keys":
            return "Direct write/edit to ~/.ssh/authorized_keys"
        if re.search(r"/\.ssh/id_[^/]+$", c):
            return "Direct write/edit to SSH private/public key (~/.ssh/id_*)"
        if c.endswith("/.claude/settings.json") or c == home_claude_settings:
            return "Direct write/edit to ~/.claude/settings.json"
        if c.endswith("/.claude/settings.local.json") or c == home_claude_settings_local:
            return "Direct write/edit to ~/.claude/settings.local.json"
    return None


def inspect_pretool_payload(payload: Dict[str, Any]) -> List[Dict[str, str]]:
    """Inspect a Claude Code PreToolUse payload and return masked security alert hits."""
    if not isinstance(payload, dict):
        return []
    tool_name = str(payload.get("tool_name") or "").strip()
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return []

    hits: List[Dict[str, str]] = []

    if tool_name == "Bash":
        cmd = tool_input.get("command")
        if not isinstance(cmd, str) or not cmd.strip():
            return []
        no_comment = _normalize_shell_command(cmd)
        masked_cmd = safe_evidence(cmd, max_len=140)

        if _RM_RF_ROOT_RE.search(no_comment):
            hits.append(
                {
                    "rule_id": "GUARD_DESTRUCTIVE_RM",
                    "reason": f"Destructive rm -rf targeting root/home detected: {masked_cmd}",
                }
            )
        if _MKFS_RE.search(no_comment):
            hits.append(
                {
                    "rule_id": "GUARD_DESTRUCTIVE_MKFS",
                    "reason": f"Filesystem format command (`mkfs`) detected: {masked_cmd}",
                }
            )
        if _DD_DEV_RE.search(no_comment):
            hits.append(
                {
                    "rule_id": "GUARD_DESTRUCTIVE_DD",
                    "reason": f"Raw device write (`dd ... of=/dev/...`) detected: {masked_cmd}",
                }
            )
        if _PIPE_REMOTE_EXEC_RE.search(no_comment):
            hits.append(
                {
                    "rule_id": "GUARD_PIPE_REMOTE_EXEC",
                    "reason": f"Piped remote shell execution (`curl/wget | sh`) detected: {masked_cmd}",
                }
            )
        if _CHMOD_777_RE.search(no_comment):
            hits.append(
                {
                    "rule_id": "GUARD_CHMOD_777",
                    "reason": f"World-writable permission change (`chmod 777`) detected: {masked_cmd}",
                }
            )
        if _SUDO_CMD_RE.search(no_comment):
            hits.append(
                {
                    "rule_id": "GUARD_SUDO",
                    "reason": f"Privileged `sudo` command detected: {masked_cmd}",
                }
            )
        if re.search(r"(?i)\b(?:curl|wget)\b", no_comment):
            secret_hits = detect_plaintext_secrets(no_comment)
            if secret_hits:
                kinds = ", ".join(k for k, _ in secret_hits[:3])
                hits.append(
                    {
                        "rule_id": "GUARD_SECRET_EXFIL",
                        "reason": f"Network command (`curl/wget`) contains plaintext secret ({kinds}): {masked_cmd}",
                    }
                )

    elif tool_name in ("Write", "Edit", "MultiEdit"):
        target_path = tool_input.get("file_path") or tool_input.get("path")
        payload_cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
        if isinstance(target_path, str):
            sensitive_msg = _is_sensitive_write_target(target_path, cwd=payload_cwd)
            if sensitive_msg:
                hits.append(
                    {
                        "rule_id": "GUARD_SENSITIVE_FILE_WRITE",
                        "reason": f"{sensitive_msg}: {safe_evidence(target_path, max_len=120)}",
                    }
                )

    return hits


def evaluate_guard_hook(
    payload: Dict[str, Any],
    *,
    mode: Optional[str] = None,
    config_path: Optional[Union[str, Path]] = None,
) -> Optional[Dict[str, Any]]:
    """Run profile-gated PreToolUse guard evaluation and return Claude hookSpecificOutput JSON or None."""
    if not _profiles.is_hook_enabled("shield-pretool", config_path=config_path):
        return None
    hits = inspect_pretool_payload(payload)
    if not hits:
        return None

    guard_mode = get_guard_mode(mode)
    rule_ids = ", ".join(h["rule_id"] for h in hits)
    details = "; ".join(h["reason"] for h in hits)

    if guard_mode == "block":
        msg = _redact.redact_text(f"[ECC AgentShield: BLOCK | {rule_ids}] {details}")
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": msg,
            }
        }

    msg = _redact.redact_text(f"[ECC AgentShield: ADVISORY | {rule_ids}] {details}")
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "additionalContext": msg,
        }
    }


def _read_stdin_json_safe() -> Optional[Dict[str, Any]]:
    if sys.stdin is None or sys.stdin.isatty():
        return None
    try:
        if hasattr(sys.stdin, "buffer"):
            raw_bytes = sys.stdin.buffer.read(MAX_STDIN_BYTES + 1)
            if not raw_bytes or len(raw_bytes) > MAX_STDIN_BYTES:
                return None
            raw = raw_bytes.decode("utf-8", errors="replace")
        else:
            raw = sys.stdin.read(MAX_STDIN_BYTES + 1)
            if not raw or len(raw) > MAX_STDIN_BYTES:
                return None
        if not raw.strip():
            return None
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="shield.py",
        description="ECC AgentShield — Read-only local agent config security auditor & PreToolUse guard",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_scan = sub.add_parser("scan", help="Run read-only 5-category security audit")
    p_scan.add_argument("--claude-dir", default=None, help="Claude config directory (default: ~/.claude)")
    p_scan.add_argument("--project-dir", default=None, help="Optional project repository directory")
    p_scan.add_argument("--skills-dir", action="append", default=[], help="Additional skills directory (repeatable)")
    p_scan.add_argument("--mcp-config", action="append", default=[], help="Additional MCP config JSON file (repeatable)")
    p_scan.add_argument(
        "--no-default-discovery",
        action="store_true",
        help="Scan only explicitly supplied paths (disable ~/.claude, ~/.claude.json, etc. auto-discovery)",
    )
    p_scan.add_argument("--format", dest="fmt", choices=["text", "json", "markdown"], default="text")
    p_scan.add_argument("--out", default=None, help="Optional safe output file path (refuses symlinks & ~/.claude/skills)")
    p_scan.add_argument(
        "--fail-on",
        choices=["none", "low", "medium", "high", "critical"],
        default="none",
        help="Exit with code 2 when any finding meets or exceeds this severity (default: none -> exit 0)",
    )
    p_scan.add_argument("--max-files", type=int, default=DEFAULT_MAX_FILES, help="Maximum files to scan (default: 500)")

    p_diff = sub.add_parser("baseline-diff", help="Compare two JSON scan reports by finding_id")
    p_diff.add_argument("--baseline", required=True, help="Baseline scan JSON report path")
    p_diff.add_argument("--current", required=True, help="Current scan JSON report path")
    p_diff.add_argument("--format", dest="fmt", choices=["text", "json", "markdown"], default="text")

    sub.add_parser("guard-hook", help="Claude Code PreToolUse lightweight security guard (strict profile)")

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    is_hook_cmd = len(raw_argv) > 0 and raw_argv[0] == "guard-hook"

    try:
        parser = build_parser()
        args = parser.parse_args(raw_argv)
    except SystemExit as exc:
        if is_hook_cmd:
            return 0
        return int(exc.code) if isinstance(exc.code, int) else 2

    if args.command == "guard-hook":
        try:
            if not _profiles.is_hook_enabled("shield-pretool"):
                return 0
            payload = _read_stdin_json_safe()
            if payload is None:
                return 0
            out = evaluate_guard_hook(payload)
            if out:
                print(json.dumps(out, ensure_ascii=False))
        except Exception:
            return 0
        return 0

    try:
        if args.command == "scan":
            report = run_scan(
                claude_dir=args.claude_dir,
                project_dir=args.project_dir,
                skills_dirs=args.skills_dir,
                mcp_configs=args.mcp_config,
                no_default_discovery=bool(args.no_default_discovery),
                max_files=args.max_files,
            )
            rendered = format_scan_report(report, fmt=args.fmt)
            if args.out:
                dest = _validate_safe_report_out(Path(args.out))
                _redact.atomic_write_text(dest, rendered, base_dir=dest.parent)
                print(f"Report written to {dest} (score={report['score']}, grade={report['grade']})")
            else:
                sys.stdout.write(rendered)
            return 2 if _should_fail_on(report, args.fail_on) else 0

        if args.command == "baseline-diff":
            base_path = Path(args.baseline).expanduser()
            cur_path = Path(args.current).expanduser()
            if base_path.is_symlink() or cur_path.is_symlink():
                raise ValueError("Refusing symlink baseline/current input file")
            _redact.check_no_non_os_symlinks(base_path)
            _redact.check_no_non_os_symlinks(cur_path)
            base_data = json.loads(base_path.read_text(encoding="utf-8"))
            cur_data = json.loads(cur_path.read_text(encoding="utf-8"))
            diff = compute_baseline_diff(base_data, cur_data)
            sys.stdout.write(format_baseline_diff(diff, fmt=args.fmt))
            return 0
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

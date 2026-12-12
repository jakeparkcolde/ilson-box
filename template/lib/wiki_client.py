#!/usr/bin/env python3
"""ilson-wiki: Employee Terminal CLI & Supabase RBAC Client.

Python 3.9+ standard library only (macOS + Windows + Linux).

Core Security & Isolation Contracts:
- Uses ONLY the logged-in employee's personal Supabase JWT (never office codes
  or owner/runner credentials).
- Stores personal sessions in the OS secret store:
  - macOS: Keychain via `/usr/bin/security -i` (stdin only, zero secrets in argv)
  - Windows: DPAPI (`ProtectedData::Protect(..., CurrentUser)`) via stdin only
  - Linux / fallback: `os.open(..., 0o600)` (never runs `chmod`, `sudo`, `chown`)
- ZERO local `.md` disk caching: wiki document bodies and search results are
  streamed strictly in memory to stdout (CLI) or JSON-RPC stdout (MCP).
- Browser auto-connect enforces PKCE S256, constant-time CSRF `state` check
  (`hmac.compare_digest`), and loopback-only binding (`127.0.0.1`).
- PostgREST `or=(...)` search filters strip metacharacters before URL-encoding
  and always scope queries to `company_id=eq.<company_id>` alongside RLS.
- NEVER prints `access_token`, `refresh_token`, or `supabase_anon_key`.
"""
from __future__ import annotations

import argparse
import base64
import errno
import gzip
import hashlib
import hmac
import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Optional
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

_O_BINARY = getattr(os, "O_BINARY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400

DEFAULT_WEB_URL = "https://ilson.work"
KEYCHAIN_SERVICE = "ilson-wiki-staff-session"
DEFAULT_PROFILE = "default"
DEFAULT_LOGIN_TIMEOUT = 180
MAX_LOGIN_TIMEOUT = 600
HTTP_TIMEOUT_SEC = 30.0
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_SESSION_BYTES = 256 * 1024
MAX_MACOS_SECURITY_LINE_BYTES = 3900
MAX_DOC_KEY_CHARS = 200
MAX_TITLE_CHARS = 140
MAX_CONTENT_MD_CHARS = 65536
MAX_DOC_GROUP_CHARS = 48
JWT_REFRESH_LEEWAY_SEC = 60.0
MCP_SERVER_NAME = "ilson-wiki"

_UNSAFE_URL_CHARS = frozenset('"\'`\\<>|{}^')
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_PROFILE_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_POSTGREST_META_RE = re.compile(r"[\x00-\x1f\x7f,()*\\\"'%;]+")
_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
_TOML_HEADER_RE = re.compile(r"^\s*\[.*\]\s*(?:#.*)?$")
_CODEX_WIKI_HEADER_RE = re.compile(
    r"""^\s*\[mcp_servers\.(?:ilson-wiki|"ilson-wiki"|'ilson-wiki')\]\s*(?:#.*)?$"""
)

HttpSend = Callable[[str, str, dict[str, str], Optional[bytes], float], tuple[int, bytes]]
SubprocessRunner = Callable[..., subprocess.CompletedProcess]


# ── Exceptions ────────────────────────────────────────────────────────────────


class WikiClientError(RuntimeError):
    """Operational error in ilson wiki client."""


class WikiNotLoggedInError(WikiClientError):
    """No saved personal staff session found."""


class WikiAuthError(WikiClientError):
    """Session expired, revoked, or authentication failed."""


class WikiAccessDeniedError(WikiClientError):
    """Requested wiki resource was not found or denied by RLS."""


class WikiPermissionError(WikiClientError):
    """Write or space access denied by RLS."""


# ── Validation, PKCE & PostgREST Escaping ─────────────────────────────────────


def validate_base_url(raw: str, *, allow_localhost_http: bool = True) -> str:
    """Validate an HTTPS base URL (allowing http://127.0.0.1|localhost for tests)."""
    if not isinstance(raw, str):
        raise WikiClientError("URL이 올바르지 않습니다. https:// 주소를 사용해 주세요.")
    cleaned = raw.strip().rstrip("/")
    if not cleaned:
        raise WikiClientError("URL이 비어 있습니다. https:// 주소를 사용해 주세요.")
    if any(ch.isspace() or ord(ch) < 32 or 127 <= ord(ch) <= 159 or ch in _UNSAFE_URL_CHARS for ch in cleaned):
        raise WikiClientError("URL에 허용되지 않는 문자(공백·제어문자·따옴표)가 포함되어 있습니다.")
    parsed = urllib.parse.urlsplit(cleaned)
    if not parsed.netloc or not parsed.hostname:
        raise WikiClientError("올바른 호스트가 포함된 URL이 필요합니다.")
    if parsed.username is not None or parsed.password is not None:
        raise WikiClientError("URL에 계정 정보(username/password)를 포함할 수 없습니다.")
    if parsed.query or parsed.fragment:
        raise WikiClientError("기본 URL에는 쿼리 문자열이나 프래그먼트를 포함할 수 없습니다.")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise WikiClientError("URL 포트 형식이 올바르지 않습니다.") from exc
    scheme = parsed.scheme.lower()
    host = parsed.hostname.lower()
    if scheme == "https":
        return cleaned
    if scheme == "http" and allow_localhost_http and host in ("127.0.0.1", "localhost"):
        return cleaned
    raise WikiClientError("보안상 https:// 주소만 허용됩니다.")


def validate_profile_name(profile: str) -> str:
    if not isinstance(profile, str) or not _PROFILE_RE.match(profile):
        raise WikiClientError("프로필 이름은 영문·숫자·._- 조합(1~64자)이어야 합니다.")
    return profile


def generate_pkce_pair() -> tuple[str, str]:
    """Generate RFC 7636 PKCE (code_verifier, S256 code_challenge)."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def sanitize_postgrest_query(raw: str) -> str:
    """Strip PostgREST filter/wildcard metacharacters and control chars from a search term."""
    if not isinstance(raw, str):
        return ""
    cleaned = _POSTGREST_META_RE.sub(" ", raw)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:200]


def _clean_single_line(raw: str, *, field_name: str, max_len: int = 240) -> str:
    if not isinstance(raw, str):
        raise WikiClientError(f"{field_name} 값이 올바르지 않습니다.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise WikiClientError(f"{field_name}에 제어 문자를 포함할 수 없습니다.")
    cleaned = raw.strip()
    if not cleaned:
        raise WikiClientError(f"{field_name}을(를) 입력해 주세요.")
    if len(cleaned) > max_len:
        raise WikiClientError(f"{field_name}은(는) {max_len}자 이내여야 합니다.")
    return cleaned


def _validate_uuid(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str) or not _UUID_RE.match(value.strip()):
        raise WikiAuthError(f"세션의 {field_name} 형식이 올바르지 않습니다. `ilson wiki login` 으로 다시 로그인해 주세요.")
    return value.strip().lower()


def decode_jwt_payload(token: str) -> Optional[dict[str, Any]]:
    """Decode JWT payload JSON without verifying signature."""
    if not isinstance(token, str):
        return None
    parts = token.split(".")
    if len(parts) != 3 or not parts[1]:
        return None
    payload_b64 = parts[1]
    pad = "=" * ((4 - len(payload_b64) % 4) % 4)
    try:
        raw = base64.urlsafe_b64decode((payload_b64 + pad).encode("ascii"))
        obj = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    return obj if isinstance(obj, dict) else None


def decode_jwt_exp(token: str) -> Optional[float]:
    """Extract numeric `exp` claim from a JWT payload without verifying signature."""
    obj = decode_jwt_payload(token)
    if obj is None:
        return None
    exp = obj.get("exp")
    if isinstance(exp, (int, float)) and not isinstance(exp, bool):
        return float(exp)
    return None


def decode_jwt_sub(token: str) -> Optional[str]:
    """Extract `sub` claim from a JWT payload without verifying signature."""
    obj = decode_jwt_payload(token)
    if obj is None:
        return None
    sub = obj.get("sub")
    if isinstance(sub, str) and sub.strip():
        return sub.strip()
    return None


def is_jwt_expiring(token: str, *, now: Optional[float] = None, leeway: float = JWT_REFRESH_LEEWAY_SEC) -> bool:
    exp = decode_jwt_exp(token)
    if exp is None:
        return False
    current = time.time() if now is None else float(now)
    return exp <= current + leeway


def _make_excerpt(body: str, limit: int = 180) -> str:
    if not isinstance(body, str):
        return ""
    lines = []
    for line in body.splitlines():
        s = line.strip()
        if not s:
            continue
        s = re.sub(r"^#+\s*", "", s)
        s = re.sub(r"[`*_~]+", "", s)
        lines.append(s)
        if sum(len(x) for x in lines) >= limit + 40:
            break
    joined = re.sub(r"\s+", " ", " ".join(lines)).strip()
    if len(joined) > limit:
        return joined[: limit - 1].rstrip() + "…"
    return joined


def _doc_body(row: dict[str, Any]) -> str:
    if row.get("content_md") is not None:
        return str(row.get("content_md") or "")
    return str(row.get("body") or "")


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


def _assert_safe_file_path(path: Path) -> None:
    if _is_link_or_reparse(path.parent):
        raise WikiClientError(f"보안 오류: 설정 디렉터리가 심볼릭 링크입니다 ({path.parent})")
    if _is_link_or_reparse(path):
        raise WikiClientError(f"보안 오류: 설정 파일이 심볼릭 링크입니다 ({path})")


def _write_restricted_bytes(path: Path, data: bytes) -> None:
    """Atomically write a 0600 file using os.open(..., 0o600) — never runs chmod."""
    path = Path(path)
    _assert_safe_file_path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _assert_safe_file_path(path)

    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _O_NOFOLLOW | _O_BINARY
    fd = os.open(str(tmp_path), flags, 0o600)
    try:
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
        _assert_safe_file_path(path)
        os.replace(str(tmp_path), str(path))
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _read_restricted_bytes(path: Path) -> Optional[bytes]:
    path = Path(path)
    _assert_safe_file_path(path)
    try:
        fd = os.open(str(path), os.O_RDONLY | _O_NOFOLLOW | _O_BINARY)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise WikiClientError(f"보안 오류: 세션 파일이 심볼릭 링크입니다 ({path})") from exc
        raise WikiClientError(f"세션 파일을 읽을 수 없습니다: {exc}") from exc
    try:
        with os.fdopen(fd, "rb") as fh:
            return fh.read(MAX_RESPONSE_BYTES)
    except OSError as exc:
        raise WikiClientError(f"세션 파일을 읽을 수 없습니다: {exc}") from exc


# ── OS Keychain / Secure Credential Store ─────────────────────────────────────


def encode_session_blob(session: dict[str, Any]) -> str:
    """Encode session dict as pure-ASCII gzipped base64url JSON (stays under macOS security -i 4 KiB line limit)."""
    raw = json.dumps(session, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    compressed = gzip.compress(raw, compresslevel=9, mtime=0)
    return "gz:" + base64.urlsafe_b64encode(compressed).decode("ascii")


def decode_session_blob(blob: str) -> dict[str, Any]:
    """Decode gz:<b64url>, legacy <b64url>, hex-encoded macOS keychain output, or raw JSON."""
    text = (blob or "").strip()
    if not text:
        raise WikiClientError("세션 데이터가 비어 있습니다.")
    # Raw JSON fallback (e.g. direct JSON file)
    if text.startswith("{"):
        try:
            obj = json.loads(text)
        except json.JSONDecodeError as exc:
            raise WikiClientError("세션 JSON 형식이 올바르지 않습니다.") from exc
        if isinstance(obj, dict):
            return obj
        raise WikiClientError("세션 JSON 형식이 올바르지 않습니다.")
    # Gzip-compressed base64url format (gz:<b64url>)
    if text.startswith("gz:"):
        b64_part = text[3:].strip()
        pad = "=" * ((4 - len(b64_part) % 4) % 4)
        try:
            gz_bytes = base64.urlsafe_b64decode((b64_part + pad).encode("ascii"))
            raw = gzip.decompress(gz_bytes)
            if len(raw) > MAX_SESSION_BYTES:
                raise WikiClientError("세션 데이터 크기가 허용 한도를 초과했습니다.")
            obj = json.loads(raw.decode("utf-8"))
        except WikiClientError:
            raise
        except Exception as exc:
            raise WikiClientError("저장된 세션 데이터를 해석할 수 없습니다. 다시 로그인해 주세요.") from exc
        if not isinstance(obj, dict):
            raise WikiClientError("세션 데이터 형식이 올바르지 않습니다.")
        return obj
    # macOS `security` sometimes returns hex-encoded UTF-8 if stored externally
    if len(text) % 2 == 0 and _HEX_RE.match(text):
        try:
            maybe = bytes.fromhex(text).decode("utf-8")
            if maybe.lstrip().startswith("{"):
                obj = json.loads(maybe)
                if isinstance(obj, dict):
                    return obj
        except Exception:
            pass
    pad = "=" * ((4 - len(text) % 4) % 4)
    try:
        decoded = base64.urlsafe_b64decode((text + pad).encode("ascii")).decode("utf-8")
        obj = json.loads(decoded)
    except Exception as exc:
        raise WikiClientError("저장된 세션 데이터를 해석할 수 없습니다. 다시 로그인해 주세요.") from exc
    if not isinstance(obj, dict):
        raise WikiClientError("세션 데이터 형식이 올바르지 않습니다.")
    return obj


class SessionStore:
    """Cross-platform personal staff session store (macOS Keychain / Windows DPAPI / 0600 fallback)."""

    def __init__(
        self,
        *,
        profile: str = DEFAULT_PROFILE,
        session_file: Optional[Path | str] = None,
        platform_name: Optional[str] = None,
        runner: Optional[SubprocessRunner] = None,
        service: str = KEYCHAIN_SERVICE,
    ) -> None:
        self.profile = validate_profile_name(profile)
        if not isinstance(service, str) or not _PROFILE_RE.match(service):
            raise WikiClientError("키체인 서비스 이름은 영문·숫자·._- 조합(1~64자)이어야 합니다.")
        self.service = service
        self._runner = runner or subprocess.run
        env_file = os.environ.get("ILSON_WIKI_SESSION_FILE", "").strip()
        if session_file is not None:
            self._explicit_file: Optional[Path] = Path(session_file).expanduser()
        elif env_file:
            self._explicit_file = Path(env_file).expanduser()
        else:
            self._explicit_file = None
        self.platform_name = platform_name or sys.platform

    def fallback_file_path(self) -> Path:
        if self._explicit_file is not None:
            return self._explicit_file
        xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
        base = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
        filename = "session.json" if self.profile == DEFAULT_PROFILE else f"session-{self.profile}.json"
        return base / "ilson-wiki" / filename

    def dpapi_file_path(self) -> Path:
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local_app) / "ilson-wiki" if local_app else (Path.home() / ".ilson-wiki")
        filename = "session.dpapi" if self.profile == DEFAULT_PROFILE else f"session-{self.profile}.dpapi"
        return base / filename

    def save(self, session: dict[str, Any]) -> str:
        """Persist session and return storage backend name ('file', 'keychain', 'dpapi', 'file-fallback')."""
        if not isinstance(session, dict) or not session.get("access_token"):
            raise WikiClientError("저장할 세션 정보가 올바르지 않습니다.")
        if self._explicit_file is not None:
            self._save_file(self._explicit_file, session)
            return "file"
        if self.platform_name == "darwin":
            if self._save_macos_keychain(session):
                # Remove any stale fallback file once keychain succeeds
                self._remove_path(self.fallback_file_path())
                return "keychain"
            print(
                "경고: macOS 키체인 저장에 실패해 0600 보호 파일로 대체 저장합니다.",
                file=sys.stderr,
            )
            self._save_file(self.fallback_file_path(), session)
            return "file-fallback"
        if self.platform_name == "win32":
            if self._save_windows_dpapi(session):
                self._remove_path(self.fallback_file_path())
                return "dpapi"
            print(
                "경고: Windows DPAPI 저장에 실패해 0600 보호 파일로 대체 저장합니다.",
                file=sys.stderr,
            )
            self._save_file(self.fallback_file_path(), session)
            return "file-fallback"
        self._save_file(self.fallback_file_path(), session)
        return "file"

    def load(self) -> Optional[dict[str, Any]]:
        if self._explicit_file is not None:
            return self._load_file(self._explicit_file)
        if self.platform_name == "darwin":
            sess = self._load_macos_keychain()
            if sess is not None:
                return sess
            return self._load_file(self.fallback_file_path())
        if self.platform_name == "win32":
            sess = self._load_windows_dpapi()
            if sess is not None:
                return sess
            return self._load_file(self.fallback_file_path())
        return self._load_file(self.fallback_file_path())

    def delete(self) -> None:
        if self._explicit_file is not None:
            self._remove_path(self._explicit_file)
            return
        if self.platform_name == "darwin":
            self._delete_macos_keychain()
        elif self.platform_name == "win32":
            self._remove_path(self.dpapi_file_path())
        self._remove_path(self.fallback_file_path())

    # ── File backend (0600) ──

    @staticmethod
    def _save_file(path: Path, session: dict[str, Any]) -> None:
        payload = (json.dumps(session, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        _write_restricted_bytes(path, payload)

    @staticmethod
    def _load_file(path: Path) -> Optional[dict[str, Any]]:
        raw = _read_restricted_bytes(path)
        if raw is None:
            return None
        return decode_session_blob(raw.decode("utf-8"))

    @staticmethod
    def _remove_path(path: Path) -> None:
        try:
            if path.exists() or path.is_symlink():
                path.unlink()
        except OSError:
            pass

    # ── macOS Keychain backend (`security -i` stdin-only secret delivery) ──

    def _save_macos_keychain(self, session: dict[str, Any]) -> bool:
        encoded = encode_session_blob(session)
        # Interactive stdin mode keeps the secret completely out of process argv / `ps`.
        # Guard against macOS `/usr/bin/security -i` 4096-byte interactive line splitting.
        stdin_cmd = f'add-generic-password -U -s "{self.service}" -a "{self.profile}" -w "{encoded}"\n'
        if len(stdin_cmd.encode("utf-8")) >= MAX_MACOS_SECURITY_LINE_BYTES:
            return False
        try:
            proc = self._runner(
                ["/usr/bin/security", "-i"],
                input=stdin_cmd,
                text=True,
                capture_output=True,
                shell=False,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        stderr_text = (proc.stderr or "").strip()
        if proc.returncode != 0 or "security:" in stderr_text:
            return False
        return True

    def _load_macos_keychain(self) -> Optional[dict[str, Any]]:
        try:
            proc = self._runner(
                [
                    "/usr/bin/security",
                    "find-generic-password",
                    "-s",
                    self.service,
                    "-a",
                    self.profile,
                    "-w",
                ],
                text=True,
                capture_output=True,
                shell=False,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0:
            return None
        out = (proc.stdout or "").strip()
        if not out:
            return None
        try:
            return decode_session_blob(out)
        except WikiClientError:
            print("경고: macOS 키체인 세션 데이터가 손상되어 읽을 수 없습니다. 다시 로그인해 주세요.", file=sys.stderr)
            return None

    def _delete_macos_keychain(self) -> None:
        try:
            self._runner(
                [
                    "/usr/bin/security",
                    "delete-generic-password",
                    "-s",
                    self.service,
                    "-a",
                    self.profile,
                ],
                text=True,
                capture_output=True,
                shell=False,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass

    # ── Windows DPAPI backend (stdin-only secret delivery) ──

    _PS_PROTECT_SCRIPT = (
        "Add-Type -AssemblyName System.Security; "
        "$raw = [Console]::In.ReadToEnd().Trim(); "
        "$bytes = [Text.Encoding]::UTF8.GetBytes($raw); "
        "$enc = [Security.Cryptography.ProtectedData]::Protect("
        "$bytes, $null, [Security.Cryptography.DataProtectionScope]::CurrentUser); "
        "[Console]::Out.Write([Convert]::ToBase64String($enc))"
    )

    _PS_UNPROTECT_SCRIPT = (
        "Add-Type -AssemblyName System.Security; "
        "$b64 = [Console]::In.ReadToEnd().Trim(); "
        "$enc = [Convert]::FromBase64String($b64); "
        "$dec = [Security.Cryptography.ProtectedData]::Unprotect("
        "$enc, $null, [Security.Cryptography.DataProtectionScope]::CurrentUser); "
        "[Console]::Out.Write([Text.Encoding]::UTF8.GetString($dec))"
    )

    def _save_windows_dpapi(self, session: dict[str, Any]) -> bool:
        encoded = encode_session_blob(session)
        try:
            proc = self._runner(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    self._PS_PROTECT_SCRIPT,
                ],
                input=encoded,
                text=True,
                capture_output=True,
                shell=False,
                timeout=20,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        out = (proc.stdout or "").strip()
        if proc.returncode != 0 or not out:
            return False
        _write_restricted_bytes(self.dpapi_file_path(), (out + "\n").encode("ascii"))
        return True

    def _load_windows_dpapi(self) -> Optional[dict[str, Any]]:
        raw = _read_restricted_bytes(self.dpapi_file_path())
        if raw is None:
            return None
        try:
            b64_blob = raw.decode("ascii", errors="strict").strip()
        except UnicodeDecodeError:
            print("경고: Windows DPAPI 세션 파일이 손상되어 읽을 수 없습니다. 다시 로그인해 주세요.", file=sys.stderr)
            return None
        if not b64_blob:
            return None
        try:
            proc = self._runner(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    self._PS_UNPROTECT_SCRIPT,
                ],
                input=b64_blob,
                text=True,
                capture_output=True,
                shell=False,
                timeout=20,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        out = (proc.stdout or "").strip()
        if proc.returncode != 0 or not out:
            return None
        try:
            return decode_session_blob(out)
        except WikiClientError:
            print("경고: Windows DPAPI 세션 데이터가 손상되어 읽을 수 없습니다. 다시 로그인해 주세요.", file=sys.stderr)
            return None


# ── HTTP Transport ────────────────────────────────────────────────────────────


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Fail-closed redirect handler so JWT/apikey/PKCE verifier never leak across redirects."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: Any, headers: Any, newurl: str) -> Any:
        raise WikiClientError(f"보안 정책상 HTTP 리다이렉트(HTTP {code})를 따라가지 않습니다.")


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirect())


def default_http_send(
    method: str,
    url: str,
    headers: dict[str, str],
    body: Optional[bytes],
    timeout: float,
) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with _NO_REDIRECT_OPENER.open(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            if 300 <= status < 400:
                raise WikiClientError(f"보안 정책상 HTTP 리다이렉트(HTTP {status})를 따라가지 않습니다.")
            data = resp.read(MAX_RESPONSE_BYTES + 1)
            if len(data) > MAX_RESPONSE_BYTES:
                raise WikiClientError("서버 응답 크기가 허용 한도를 초과했습니다.")
            return status, data
    except WikiClientError:
        raise
    except urllib.error.HTTPError as exc:
        if 300 <= int(exc.code) < 400:
            raise WikiClientError(f"보안 정책상 HTTP 리다이렉트(HTTP {int(exc.code)})를 따라가지 않습니다.") from None
        try:
            err_body = exc.read(MAX_RESPONSE_BYTES)
        except Exception:
            err_body = b""
        return int(exc.code), err_body
    except urllib.error.URLError as exc:
        raise WikiClientError(f"네트워크 연결에 실패했습니다: {exc.reason}") from exc
    except OSError as exc:
        raise WikiClientError(f"네트워크 오류가 발생했습니다: {exc}") from exc


def _http_json(
    http_send: HttpSend,
    method: str,
    url: str,
    *,
    headers: Optional[dict[str, str]] = None,
    payload: Any = None,
    timeout: float = HTTP_TIMEOUT_SEC,
) -> tuple[int, Any]:
    req_headers = {
        "Accept": "application/json",
        "User-Agent": "ilson-wiki-cli/1.0",
    }
    if headers:
        req_headers.update(headers)
    body_bytes: Optional[bytes] = None
    if payload is not None:
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    status, raw = http_send(method, url, req_headers, body_bytes, timeout)
    if not raw:
        return status, None
    try:
        return status, json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return status, raw.decode("utf-8", errors="replace")


# ── Browser Auto-Connect (PKCE + Loopback Callback) ───────────────────────────


def _render_callback_html(title: str, heading: str, message: str, *, ok: bool) -> bytes:
    safe_title = html.escape(title, quote=True)
    safe_heading = html.escape(heading, quote=True)
    safe_message = html.escape(message, quote=True)
    accent = "#16a34a" if ok else "#dc2626"
    badge = "연결 완료" if ok else "연결 실패"
    doc = (
        "<!doctype html>"
        '<html lang="ko"><head><meta charset="utf-8">'
        f"<title>{safe_title}</title>"
        "<style>"
        "body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;"
        "background:#f8fafc;color:#0f172a;display:flex;align-items:center;"
        "justify-content:center;min-height:100vh;margin:0;padding:24px;}"
        ".card{background:#fff;border:1px solid #e2e8f0;border-radius:14px;"
        "max-width:460px;width:100%;padding:28px 24px;box-shadow:0 8px 24px rgba(15,23,42,.08);}"
        f".badge{{display:inline-block;padding:4px 10px;border-radius:999px;font-size:12px;"
        f"font-weight:700;color:#fff;background:{accent};margin-bottom:12px;}}"
        "h1{font-size:20px;margin:0 0 10px;}"
        "p{font-size:14px;line-height:1.6;color:#334155;margin:0;}"
        "</style></head><body><div class=\"card\">"
        f'<div class="badge">{badge}</div>'
        f"<h1>{safe_heading}</h1>"
        f"<p>{safe_message}</p>"
        "</div></body></html>"
    )
    return doc.encode("utf-8")


def _open_browser_default(url: str) -> bool:
    if os.name == "nt":
        try:
            os.startfile(url)  # type: ignore[attr-defined]
            return True
        except OSError:
            return False
    if sys.platform == "darwin":
        try:
            proc = subprocess.run(["/usr/bin/open", url], check=False, capture_output=True)
            return proc.returncode == 0
        except OSError:
            return False
    try:
        return bool(webbrowser.open(url))
    except Exception:
        return False


class _LoopbackCallbackServer(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True


def _make_callback_handler(
    expected_state: str,
    result_box: dict[str, Any],
    lock: threading.Lock,
    done_event: threading.Event,
) -> type[BaseHTTPRequestHandler]:
    class CallbackHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Never log query strings (code/state) to stdout or stderr.
            return

        def _send_html(self, status_code: int, payload: bytes) -> None:
            self.send_response(status_code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Pragma", "no-cache")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path != "/callback":
                body = _render_callback_html(
                    "ilson wiki",
                    "잘못된 경로입니다",
                    "터미널에서 ilson wiki login 을 다시 실행해 주세요.",
                    ok=False,
                )
                self._send_html(404, body)
                return

            params = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
            received_state = (params.get("state") or [""])[0]
            received_code = (params.get("code") or [""])[0]
            received_error = (params.get("error") or [""])[0]

            if not received_state or not hmac.compare_digest(received_state, expected_state):
                body = _render_callback_html(
                    "ilson wiki 로그인 오류",
                    "보안 확인(state)에 실패했습니다",
                    "요청이 변조되었거나 만료되었습니다. 터미널에서 ilson wiki login 을 다시 실행해 주세요.",
                    ok=False,
                )
                self._send_html(400, body)
                return

            if received_error:
                with lock:
                    if not result_box.get("done"):
                        result_box["error"] = received_error[:160]
                        result_box["done"] = True
                        done_event.set()
                body = _render_callback_html(
                    "ilson wiki 로그인 취소",
                    "로그인이 완료되지 않았습니다",
                    f"사유: {received_error[:160]} — 터미널에서 다시 시도해 주세요.",
                    ok=False,
                )
                self._send_html(400, body)
                return

            if not received_code or len(received_code) > 512:
                body = _render_callback_html(
                    "ilson wiki 로그인 오류",
                    "인증 코드가 누락되었습니다",
                    "터미널에서 ilson wiki login 을 다시 실행해 주세요.",
                    ok=False,
                )
                self._send_html(400, body)
                return

            with lock:
                if not result_box.get("done"):
                    result_box["code"] = received_code
                    result_box["done"] = True
                    done_event.set()

            body = _render_callback_html(
                "ilson wiki 로그인 완료",
                "터미널 연결이 완료되었습니다",
                "이 브라우저 창을 닫고 터미널로 돌아가시면 바로 사내 위키를 사용할 수 있습니다.",
                ok=True,
            )
            self._send_html(200, body)

    return CallbackHandler


def build_login_url(web_url: str, *, port: int, state: str, challenge: str) -> str:
    base = validate_base_url(web_url)
    query = urllib.parse.urlencode(
        {
            "cli_wiki_login": "1",
            "port": str(port),
            "state": state,
            "challenge": challenge,
        }
    )
    return f"{base}/?{query}"


def exchange_cli_auth_code(
    web_url: str,
    *,
    code: str,
    code_verifier: str,
    http_send: HttpSend = default_http_send,
) -> dict[str, Any]:
    base = validate_base_url(web_url)
    url = f"{base}/api/company/wiki_cli_auth"
    status, data = _http_json(
        http_send,
        "POST",
        url,
        payload={
            "action": "exchange",
            "code": code,
            "code_verifier": code_verifier,
        },
    )
    if status >= 400 or not isinstance(data, dict) or not data.get("ok"):
        detail = ""
        if isinstance(data, dict) and data.get("error"):
            detail = f" ({str(data.get('error'))[:120]})"
        raise WikiAuthError(f"로그인 코드 교환에 실패했습니다 (HTTP {status}){detail}.")
    session = data.get("session")
    if not isinstance(session, dict):
        raise WikiAuthError("서버 응답에 세션 정보가 없습니다.")
    required = ("access_token", "refresh_token", "supabase_url", "supabase_anon_key", "company_id")
    missing = [k for k in required if not session.get(k)]
    if missing:
        raise WikiAuthError(f"서버 세션 응답에 필수 필드가 누락되었습니다: {', '.join(missing)}")
    # Validate supabase_url and UUID identifiers strictly
    session["supabase_url"] = validate_base_url(str(session["supabase_url"]))
    session["company_id"] = _validate_uuid(session.get("company_id"), field_name="company_id")
    if session.get("user_id") is not None and str(session.get("user_id")).strip():
        session["user_id"] = _validate_uuid(session.get("user_id"), field_name="user_id")
    return session


def login_via_browser(
    *,
    web_url: Optional[str] = None,
    no_browser: bool = False,
    timeout: int = DEFAULT_LOGIN_TIMEOUT,
    store: Optional[SessionStore] = None,
    http_send: HttpSend = default_http_send,
    browser_opener: Optional[Callable[[str], bool]] = None,
    on_ready: Optional[Callable[[str, int, str, str], None]] = None,
) -> dict[str, Any]:
    """Run loopback PKCE browser login and persist personal staff session."""
    if timeout < 1 or timeout > MAX_LOGIN_TIMEOUT:
        raise WikiClientError(f"--timeout 값은 1~{MAX_LOGIN_TIMEOUT}초 사이여야 합니다.")
    base = validate_base_url(web_url or os.environ.get("ILSON_WEB_URL") or DEFAULT_WEB_URL)
    verifier, challenge = generate_pkce_pair()
    state = secrets.token_urlsafe(32)
    result_box: dict[str, Any] = {}
    lock = threading.Lock()
    done_event = threading.Event()

    handler_cls = _make_callback_handler(state, result_box, lock, done_event)
    server = _LoopbackCallbackServer(("127.0.0.1", 0), handler_cls)
    port = int(server.server_address[1])
    auth_url = build_login_url(base, port=port, state=state, challenge=challenge)

    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    thread.start()
    try:
        if on_ready is not None:
            on_ready(auth_url, port, state, challenge)
        if not no_browser:
            opener = browser_opener or _open_browser_default
            opener(auth_url)

        signaled = done_event.wait(timeout=float(timeout))
        if not signaled:
            raise WikiAuthError(
                f"브라우저 로그인 응답 대기 시간이 초과되었습니다 ({timeout}초). 다시 시도해 주세요."
            )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)

    if result_box.get("error"):
        raise WikiAuthError(f"브라우저 로그인이 취소되거나 실패했습니다: {result_box['error']}")
    code = result_box.get("code")
    if not code:
        raise WikiAuthError("인증 코드를 수신하지 못했습니다.")

    session = exchange_cli_auth_code(base, code=code, code_verifier=verifier, http_send=http_send)
    session_store = store or SessionStore()
    backend = session_store.save(session)
    return {
        "ok": True,
        "backend": backend,
        "company_id": session.get("company_id"),
        "company_name": session.get("company_name") or "",
        "user_id": session.get("user_id") or "",
        "email": session.get("email") or "",
        "display_name": session.get("display_name") or "",
        "department": session.get("department") or "",
        "mgmt_level": session.get("mgmt_level"),
        "role": session.get("role") or "staff",
    }


# ── Supabase RBAC Wiki Client ─────────────────────────────────────────────────


def _is_rls_or_permission_error(status: int, data: Any) -> bool:
    if status in (401, 403):
        return True
    if isinstance(data, dict):
        code = str(data.get("code") or "")
        if code == "42501":
            return True
        msg = str(data.get("message") or "").lower()
        if "row-level security" in msg or "permission denied" in msg:
            return True
    return False


class WikiClient:
    """Direct Supabase PostgREST client authenticated strictly with personal staff JWT."""

    def __init__(
        self,
        *,
        store: Optional[SessionStore] = None,
        http_send: HttpSend = default_http_send,
        now_fn: Optional[Callable[[], float]] = None,
    ) -> None:
        self.store = store or SessionStore()
        self.http_send = http_send
        self._now = now_fn or time.time

    def _require_session(self) -> dict[str, Any]:
        session = self.store.load()
        if not session:
            raise WikiNotLoggedInError(
                "사내 위키에 로그인되어 있지 않습니다. 먼저 `ilson wiki login` 을 실행해 주세요."
            )
        for field in ("access_token", "supabase_url", "supabase_anon_key", "company_id"):
            if not session.get(field):
                raise WikiAuthError(
                    "저장된 로그인 세션이 손상되었습니다. `ilson wiki login` 으로 다시 로그인해 주세요."
                )
        session["supabase_url"] = validate_base_url(str(session["supabase_url"]))
        session["company_id"] = _validate_uuid(session.get("company_id"), field_name="company_id")
        if session.get("user_id") is not None and str(session.get("user_id")).strip():
            session["user_id"] = _validate_uuid(session.get("user_id"), field_name="user_id")
        return session

    @staticmethod
    def _resolve_actor_uid(session: dict[str, Any]) -> str:
        raw_uid = session.get("user_id")
        if raw_uid is None or not str(raw_uid).strip():
            raw_uid = decode_jwt_sub(str(session.get("access_token") or ""))
        return _validate_uuid(raw_uid, field_name="user_id")

    def _refresh_session(self, session: dict[str, Any]) -> dict[str, Any]:
        refresh_token = str(session.get("refresh_token") or "").strip()
        if not refresh_token:
            raise WikiAuthError(
                "로그인 세션이 만료되었습니다. `ilson wiki login` 으로 다시 로그인해 주세요."
            )
        base_url = validate_base_url(str(session["supabase_url"]))
        anon_key = str(session["supabase_anon_key"])
        status, data = _http_json(
            self.http_send,
            "POST",
            f"{base_url}/auth/v1/token?grant_type=refresh_token",
            headers={"apikey": anon_key},
            payload={"refresh_token": refresh_token},
        )
        if status >= 400 or not isinstance(data, dict) or not data.get("access_token"):
            raise WikiAuthError(
                "로그인 세션이 만료되었거나 권한이 해제되었습니다. `ilson wiki login` 으로 다시 로그인해 주세요."
            )
        updated = dict(session)
        updated["access_token"] = str(data["access_token"])
        if data.get("refresh_token"):
            updated["refresh_token"] = str(data["refresh_token"])
        self.store.save(updated)
        return updated

    def _auth_headers(self, session: dict[str, Any], extra: Optional[dict[str, str]] = None) -> dict[str, str]:
        headers = {
            "apikey": str(session["supabase_anon_key"]),
            "Authorization": f"Bearer {session['access_token']}",
        }
        if extra:
            headers.update(extra)
        return headers

    def _postgrest(
        self,
        method: str,
        path_and_query: str,
        *,
        payload: Any = None,
        extra_headers: Optional[dict[str, str]] = None,
    ) -> tuple[int, Any, dict[str, Any]]:
        session = self._require_session()
        if is_jwt_expiring(str(session["access_token"]), now=self._now()):
            session = self._refresh_session(session)

        base_url = str(session["supabase_url"]).rstrip("/")
        url = f"{base_url}{path_and_query}"
        status, data = _http_json(
            self.http_send,
            method,
            url,
            headers=self._auth_headers(session, extra_headers),
            payload=payload,
        )
        if status == 401:
            session = self._refresh_session(session)
            status, data = _http_json(
                self.http_send,
                method,
                url,
                headers=self._auth_headers(session, extra_headers),
                payload=payload,
            )
            if status == 401:
                raise WikiAuthError(
                    "인증이 거부되었거나 세션이 만료되었습니다. `ilson wiki login` 으로 다시 로그인해 주세요."
                )
        return status, data, session

    def log_access(
        self,
        action: str,
        *,
        channel: str = "cli",
        doc_id: Optional[str] = None,
        doc_key: Optional[str] = None,
        query_excerpt: Optional[str] = None,
        session: Optional[dict[str, Any]] = None,
    ) -> None:
        """Best-effort audit log via `log_wiki_access` RPC. Never crashes read/search/write."""
        if action not in ("read", "search", "write", "delete", "denied"):
            return
        if channel not in ("cli", "mcp"):
            channel = "cli"
        try:
            sess = session or self._require_session()
            base_url = str(sess["supabase_url"]).rstrip("/")
            excerpt = str(query_excerpt)[:200] if query_excerpt else None
            _http_json(
                self.http_send,
                "POST",
                f"{base_url}/rest/v1/rpc/log_wiki_access",
                headers=self._auth_headers(sess),
                payload={
                    "p_company_id": str(sess["company_id"]),
                    "p_doc_id": doc_id,
                    "p_doc_key": doc_key,
                    "p_action": action,
                    "p_channel": channel,
                    "p_query_excerpt": excerpt,
                },
                timeout=10.0,
            )
        except Exception:
            return

    def list_spaces(self) -> list[dict[str, Any]]:
        session = self._require_session()
        params = urllib.parse.urlencode(
            {
                "company_id": f"eq.{session['company_id']}",
                "select": "*",
                "order": "sort_order.asc,name.asc",
            }
        )
        status, data, _ = self._postgrest("GET", f"/rest/v1/wiki_space?{params}")
        if status >= 400 or not isinstance(data, list):
            raise WikiClientError(f"위키 공간 목록을 불러오지 못했습니다 (HTTP {status}).")
        spaces: list[dict[str, Any]] = []
        for row in data:
            if not isinstance(row, dict):
                continue
            spaces.append(
                {
                    "id": row.get("id"),
                    "slug": row.get("slug") or "",
                    "name": row.get("name") or "",
                    "description": row.get("description") or "",
                    "min_level": row.get("min_level", 1),
                    "allowed_departments": row.get("allowed_departments") or [],
                    "default_staff_access": row.get("default_staff_access") or "",
                }
            )
        return spaces

    def whoami(self) -> dict[str, Any]:
        session = self._require_session()
        company_id = str(session["company_id"])
        user_id = str(session.get("user_id") or "")
        role = str(session.get("role") or "staff")

        profile_row: Optional[dict[str, Any]] = None
        if user_id:
            params = urllib.parse.urlencode(
                {
                    "company_id": f"eq.{company_id}",
                    "user_id": f"eq.{user_id}",
                    "select": "*",
                    "limit": "1",
                }
            )
            status, data, session = self._postgrest("GET", f"/rest/v1/company_member_profile?{params}")
            if status >= 400:
                raise WikiAuthError(
                    f"사용자 권한 정보를 확인할 수 없습니다 (HTTP {status}). `ilson wiki login` 으로 다시 로그인해 주세요."
                )
            if isinstance(data, list) and data and isinstance(data[0], dict):
                profile_row = data[0]

        if profile_row is not None:
            is_active = profile_row.get("is_active")
            disabled_at = profile_row.get("disabled_at")
            member_status = str(profile_row.get("status") or "").lower()
            if is_active is False or disabled_at or member_status in ("disabled", "revoked", "inactive"):
                raise WikiAuthError(
                    "계정이 비활성화되었거나 위키 접근 권한이 해제되었습니다. 회사 관리자에게 문의하세요."
                )
            effective_role = str(profile_row.get("role") or role).lower()
            allowed_tabs = profile_row.get("allowed_tabs")
            if effective_role == "staff" and isinstance(allowed_tabs, list) and "wiki" not in allowed_tabs:
                raise WikiAuthError(
                    "현재 계정에는 사내 위키(wiki) 접근 권한이 부여되어 있지 않습니다. 회사 관리자에게 문의하세요."
                )
        elif role == "staff" and user_id:
            raise WikiAuthError(
                "회사 구성원 프로필을 찾을 수 없습니다(권한 해제 또는 비활성화됨). 회사 관리자에게 문의하거나 다시 로그인해 주세요."
            )

        spaces = self.list_spaces()
        merged_name = (profile_row or {}).get("display_name") or session.get("display_name") or ""
        merged_dept = (profile_row or {}).get("department")
        if merged_dept is None:
            merged_dept = session.get("department") or ""
        merged_level = (profile_row or {}).get("mgmt_level")
        if merged_level is None:
            merged_level = session.get("mgmt_level", 1)
        merged_role = (profile_row or {}).get("role") or role
        merged_email = (profile_row or {}).get("email") or session.get("email") or ""

        return {
            "ok": True,
            "company_id": company_id,
            "company_name": session.get("company_name") or "",
            "user_id": user_id,
            "email": merged_email,
            "display_name": merged_name,
            "department": merged_dept,
            "mgmt_level": merged_level,
            "role": merged_role,
            "spaces": spaces,
        }

    def search(
        self,
        query: str,
        *,
        space: Optional[str] = None,
        limit: int = 10,
        channel: str = "cli",
    ) -> dict[str, Any]:
        if limit < 1 or limit > 50:
            raise WikiClientError("--limit 값은 1~50 사이여야 합니다.")
        clean_query = sanitize_postgrest_query(query)
        if not clean_query:
            raise WikiClientError("유효한 검색어를 입력해 주세요.")

        spaces = self.list_spaces()
        space_by_id = {str(s["id"]): s for s in spaces if s.get("id")}
        space_by_slug = {str(s["slug"]): s for s in spaces if s.get("slug")}

        session = self._require_session()
        query_params: list[tuple[str, str]] = [
            ("company_id", f"eq.{session['company_id']}"),
            ("select", "*"),
            ("or", f"(title.ilike.*{clean_query}*,doc_key.ilike.*{clean_query}*,content_md.ilike.*{clean_query}*)"),
            ("order", "updated_at.desc"),
            ("limit", str(limit)),
        ]
        if space:
            clean_space = _clean_single_line(space, field_name="공간 슬러그", max_len=120)
            target_space = space_by_slug.get(clean_space)
            if not target_space:
                self.log_access("denied", channel=channel, query_excerpt=f"space:{clean_space} {clean_query}", session=session)
                raise WikiAccessDeniedError(
                    f"위키 공간 '{clean_space}'을(를) 찾을 수 없거나 현재 권한으로 접근할 수 없습니다."
                )
            query_params.append(("space_id", f"eq.{target_space['id']}"))

        qs = urllib.parse.urlencode(query_params)
        status, data, session = self._postgrest("GET", f"/rest/v1/wiki_document?{qs}")
        if status >= 400 or not isinstance(data, list):
            raise WikiClientError(f"위키 검색에 실패했습니다 (HTTP {status}).")

        self.log_access("search", channel=channel, query_excerpt=clean_query, session=session)

        results: list[dict[str, Any]] = []
        for row in data:
            if not isinstance(row, dict):
                continue
            sp = space_by_id.get(str(row.get("space_id") or ""), {})
            body = _doc_body(row)
            snippet = str(row.get("excerpt") or "").strip() or _make_excerpt(body)
            results.append(
                {
                    "id": row.get("id"),
                    "doc_key": row.get("doc_key") or "",
                    "title": row.get("title") or "",
                    "space_id": row.get("space_id"),
                    "space_slug": sp.get("slug") or "",
                    "space_name": sp.get("name") or "",
                    "min_level": row.get("min_level", sp.get("min_level", 1)),
                    "snippet": snippet,
                    "updated_at": row.get("updated_at") or "",
                }
            )
        return {
            "ok": True,
            "query": clean_query,
            "space": space or None,
            "count": len(results),
            "results": results,
        }

    def read(self, doc_key_or_id: str, *, channel: str = "cli") -> dict[str, Any]:
        target = _clean_single_line(doc_key_or_id, field_name="문서 키 또는 ID", max_len=320)
        session = self._require_session()
        is_uuid = bool(_UUID_RE.match(target))
        filter_key = "id" if is_uuid else "doc_key"
        qs = urllib.parse.urlencode(
            [
                ("company_id", f"eq.{session['company_id']}"),
                (filter_key, f"eq.{target}"),
                ("select", "*"),
                ("limit", "1"),
            ]
        )
        status, data, session = self._postgrest("GET", f"/rest/v1/wiki_document?{qs}")
        if status >= 400:
            if _is_rls_or_permission_error(status, data):
                self.log_access(
                    "denied",
                    channel=channel,
                    doc_id=target if is_uuid else None,
                    doc_key=None if is_uuid else target,
                    session=session,
                )
                raise WikiAccessDeniedError(
                    "문서를 찾을 수 없거나 현재 직급·부서 권한으로 열람할 수 없습니다."
                )
            raise WikiClientError(f"문서 조회에 실패했습니다 (HTTP {status}).")

        if not isinstance(data, list) or not data or not isinstance(data[0], dict):
            self.log_access(
                "denied",
                channel=channel,
                doc_id=target if is_uuid else None,
                doc_key=None if is_uuid else target,
                session=session,
            )
            raise WikiAccessDeniedError(
                "문서를 찾을 수 없거나 현재 직급·부서 권한으로 열람할 수 없습니다."
            )

        row = data[0]
        space_slug = ""
        space_name = ""
        try:
            for sp in self.list_spaces():
                if str(sp.get("id")) == str(row.get("space_id")):
                    space_slug = str(sp.get("slug") or "")
                    space_name = str(sp.get("name") or "")
                    break
        except WikiClientError:
            pass

        self.log_access(
            "read",
            channel=channel,
            doc_id=str(row.get("id")) if row.get("id") else None,
            doc_key=str(row.get("doc_key")) if row.get("doc_key") else None,
            session=session,
        )

        return {
            "ok": True,
            "id": row.get("id"),
            "doc_key": row.get("doc_key") or "",
            "title": row.get("title") or "",
            "space_id": row.get("space_id"),
            "space_slug": space_slug,
            "space_name": space_name,
            "min_level": row.get("min_level", 1),
            "visibility": row.get("visibility") or "space",
            "source": row.get("source") or "",
            "updated_at": row.get("updated_at") or "",
            "content_md": _doc_body(row),
        }

    def write(
        self,
        doc_key: str,
        *,
        space: str,
        title: str,
        body: str,
        channel: str = "cli",
    ) -> dict[str, Any]:
        clean_key = _clean_single_line(doc_key, field_name="문서 키", max_len=MAX_DOC_KEY_CHARS)
        if ".." in clean_key:
            raise WikiClientError("문서 키에는 '..' 경로 이동 문자열을 포함할 수 없습니다.")
        clean_space = _clean_single_line(space, field_name="공간 슬러그", max_len=120)
        clean_title = _clean_single_line(title, field_name="문서 제목", max_len=MAX_TITLE_CHARS)
        if not isinstance(body, str):
            raise WikiClientError("문서 본문은 문자열이어야 합니다.")
        if len(body) > MAX_CONTENT_MD_CHARS:
            raise WikiClientError(f"문서 본문은 최대 {MAX_CONTENT_MD_CHARS}자까지 허용됩니다.")

        session = self._require_session()
        actor_uid = self._resolve_actor_uid(session)
        spaces = self.list_spaces()
        target_space = next((s for s in spaces if str(s.get("slug")) == clean_space), None)
        if not target_space or not target_space.get("id"):
            self.log_access("denied", channel=channel, doc_key=clean_key, query_excerpt=f"space:{clean_space}", session=session)
            raise WikiPermissionError(
                f"위키 공간 '{clean_space}'을(를) 찾을 수 없거나 현재 권한으로 접근할 수 없습니다."
            )
        space_id = str(target_space["id"])

        check_qs = urllib.parse.urlencode(
            [
                ("company_id", f"eq.{session['company_id']}"),
                ("doc_key", f"eq.{clean_key}"),
                ("select", "id,doc_key,space_id,title"),
                ("limit", "1"),
            ]
        )
        st_chk, chk_rows, session = self._postgrest("GET", f"/rest/v1/wiki_document?{check_qs}")
        if st_chk >= 400:
            raise WikiClientError(f"기존 문서 확인에 실패했습니다 (HTTP {st_chk}).")

        existing = chk_rows[0] if isinstance(chk_rows, list) and chk_rows and isinstance(chk_rows[0], dict) else None
        excerpt = _make_excerpt(body)

        if existing is not None:
            patch_qs = urllib.parse.urlencode(
                [
                    ("company_id", f"eq.{session['company_id']}"),
                    ("doc_key", f"eq.{clean_key}"),
                ]
            )
            st_wr, wr_data, session = self._postgrest(
                "PATCH",
                f"/rest/v1/wiki_document?{patch_qs}",
                payload={
                    "title": clean_title,
                    "content_md": body,
                    "excerpt": excerpt,
                    "space_id": space_id,
                    "updated_by": actor_uid,
                },
                extra_headers={"Prefer": "return=representation"},
            )
            if _is_rls_or_permission_error(st_wr, wr_data) or (
                st_wr < 300 and isinstance(wr_data, list) and len(wr_data) == 0
            ):
                self.log_access(
                    "denied",
                    channel=channel,
                    doc_id=str(existing.get("id")) if existing.get("id") else None,
                    doc_key=clean_key,
                    session=session,
                )
                raise WikiPermissionError(
                    "문서를 수정할 권한이 없습니다. 해당 공간의 쓰기 권한(직급·부서)을 확인해 주세요."
                )
            if st_wr >= 400:
                raise WikiClientError(f"문서 수정에 실패했습니다 (HTTP {st_wr}).")
            saved_row = wr_data[0] if isinstance(wr_data, list) and wr_data else existing
            action_taken = "updated"
        else:
            st_wr, wr_data, session = self._postgrest(
                "POST",
                "/rest/v1/wiki_document",
                payload={
                    "company_id": str(session["company_id"]),
                    "space_id": space_id,
                    "doc_key": clean_key,
                    "section": "general",
                    "doc_group": clean_space[:MAX_DOC_GROUP_CHARS],
                    "title": clean_title,
                    "excerpt": excerpt,
                    "content_md": body,
                    "visibility": "space",
                    "source": "web",
                    "min_level": 1,
                    "created_by": actor_uid,
                    "updated_by": actor_uid,
                },
                extra_headers={"Prefer": "return=representation"},
            )
            if _is_rls_or_permission_error(st_wr, wr_data):
                self.log_access("denied", channel=channel, doc_key=clean_key, session=session)
                raise WikiPermissionError(
                    "이 공간에 새 문서를 작성할 권한이 없습니다. 해당 공간의 쓰기 권한(직급·부서)을 확인해 주세요."
                )
            if st_wr >= 400:
                raise WikiClientError(f"문서 작성에 실패했습니다 (HTTP {st_wr}).")
            saved_row = wr_data[0] if isinstance(wr_data, list) and wr_data else (wr_data if isinstance(wr_data, dict) else {})
            action_taken = "created"

        self.log_access(
            "write",
            channel=channel,
            doc_id=str(saved_row.get("id")) if isinstance(saved_row, dict) and saved_row.get("id") else None,
            doc_key=clean_key,
            session=session,
        )
        return {
            "ok": True,
            "action": action_taken,
            "id": saved_row.get("id") if isinstance(saved_row, dict) else None,
            "doc_key": clean_key,
            "title": clean_title,
            "space_slug": clean_space,
            "space_id": space_id,
        }


# ── MCP Config Installer (`mcp-install`) ──────────────────────────────────────


def resolve_wiki_mcp_path() -> Path:
    return (Path(__file__).resolve().parent / "wiki_mcp.py").resolve()


def _toml_basic_string(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def build_mcp_server_entry(
    *,
    python_exe: Optional[str] = None,
    wiki_mcp_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    py = str(python_exe or sys.executable)
    mcp_path = str(Path(wiki_mcp_path).resolve() if wiki_mcp_path else resolve_wiki_mcp_path())
    return {
        "command": py,
        "args": [mcp_path],
    }


def render_codex_toml_section(entry: dict[str, Any]) -> str:
    cmd = _toml_basic_string(str(entry["command"]))
    args_str = ", ".join(_toml_basic_string(str(a)) for a in entry["args"])
    return f"[mcp_servers.{MCP_SERVER_NAME}]\ncommand = {cmd}\nargs = [{args_str}]\n"


def upsert_json_mcp_config(
    path: Path,
    entry: dict[str, Any],
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    path = Path(path).expanduser()
    _assert_safe_file_path(path)
    if path.exists():
        try:
            raw = path.read_text(encoding="utf-8")
            data = json.loads(raw) if raw.strip() else {}
        except (OSError, json.JSONDecodeError) as exc:
            raise WikiClientError(f"기존 JSON 설정을 읽을 수 없습니다 ({path}): {exc}") from exc
        if not isinstance(data, dict):
            raise WikiClientError(f"JSON 설정 최상위는 객체여야 합니다 ({path}).")
    else:
        data = {}

    servers = data.get("mcpServers")
    if servers is None:
        servers = {}
        data["mcpServers"] = servers
    elif not isinstance(servers, dict):
        raise WikiClientError(f"`mcpServers` 항목이 JSON 객체가 아닙니다 ({path}).")

    existed = MCP_SERVER_NAME in servers
    servers[MCP_SERVER_NAME] = entry
    rendered = json.dumps(data, ensure_ascii=False, indent=2) + "\n"

    if not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _O_NOFOLLOW | _O_BINARY, 0o600)
        try:
            payload = rendered.encode("utf-8")
            written = 0
            view = memoryview(payload)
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
                    os.unlink(tmp)
                except OSError:
                    pass
            raise
        os.close(fd)
        os.replace(str(tmp), str(path))

    return {
        "path": str(path),
        "status": "dry_run" if dry_run else ("updated" if existed else "added"),
    }


def merge_codex_toml(existing_text: str, entry: dict[str, Any]) -> tuple[str, bool]:
    """Idempotently add or replace `[mcp_servers.ilson-wiki]` while preserving all other TOML."""
    block_lines = render_codex_toml_section(entry).splitlines(keepends=True)
    if not existing_text:
        return "".join(block_lines), False

    lines = existing_text.splitlines(keepends=True)
    # Ensure last line ends with newline for clean concatenation
    if lines and not lines[-1].endswith("\n"):
        lines[-1] = lines[-1] + "\n"

    start_idx: Optional[int] = None
    end_idx: Optional[int] = None
    for idx, line in enumerate(lines):
        if start_idx is None:
            if _CODEX_WIKI_HEADER_RE.match(line):
                start_idx = idx
        else:
            if _TOML_HEADER_RE.match(line):
                end_idx = idx
                break

    if start_idx is not None:
        if end_idx is None:
            end_idx = len(lines)
        # Preserve one trailing blank line if there is a following section
        replacement = list(block_lines)
        if end_idx < len(lines) and (not replacement[-1].endswith("\n\n")):
            replacement.append("\n")
        new_lines = lines[:start_idx] + replacement + lines[end_idx:]
        return "".join(new_lines), True

    # Not present: append with a blank separator line
    new_lines = list(lines)
    if new_lines and new_lines[-1].strip() != "":
        new_lines.append("\n")
    new_lines.extend(block_lines)
    return "".join(new_lines), False


def upsert_codex_mcp_config(
    path: Path,
    entry: dict[str, Any],
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    path = Path(path).expanduser()
    _assert_safe_file_path(path)
    if path.exists():
        try:
            existing = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise WikiClientError(f"기존 Codex 설정을 읽을 수 없습니다 ({path}): {exc}") from exc
    else:
        existing = ""
    merged, existed = merge_codex_toml(existing, entry)

    if not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _O_NOFOLLOW | _O_BINARY, 0o600)
        try:
            payload = merged.encode("utf-8")
            written = 0
            view = memoryview(payload)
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
                    os.unlink(tmp)
                except OSError:
                    pass
            raise
        os.close(fd)
        os.replace(str(tmp), str(path))

    return {
        "path": str(path),
        "status": "dry_run" if dry_run else ("updated" if existed else "added"),
    }


def render_mcp_snippets(entry: dict[str, Any]) -> str:
    json_snippet = json.dumps({"mcpServers": {MCP_SERVER_NAME: entry}}, ensure_ascii=False, indent=2)
    toml_snippet = render_codex_toml_section(entry).rstrip("\n")
    return (
        "# Claude Code (~/.claude.json) / Cursor (~/.cursor/mcp.json)\n"
        f"{json_snippet}\n\n"
        "# Codex (~/.codex/config.toml)\n"
        f"{toml_snippet}\n"
    )


def install_mcp_configs(
    *,
    claude: bool = False,
    codex: bool = False,
    cursor: bool = False,
    dry_run: bool = False,
    python_exe: Optional[str] = None,
    wiki_mcp_path: Optional[Path | str] = None,
    claude_config: Optional[Path | str] = None,
    cursor_config: Optional[Path | str] = None,
    codex_config: Optional[Path | str] = None,
) -> dict[str, Any]:
    entry = build_mcp_server_entry(python_exe=python_exe, wiki_mcp_path=wiki_mcp_path)
    results: dict[str, Any] = {}
    if claude:
        p = Path(claude_config) if claude_config else (Path.home() / ".claude.json")
        results["claude"] = upsert_json_mcp_config(p, entry, dry_run=dry_run)
    if cursor:
        p = Path(cursor_config) if cursor_config else (Path.home() / ".cursor" / "mcp.json")
        results["cursor"] = upsert_json_mcp_config(p, entry, dry_run=dry_run)
    if codex:
        p = Path(codex_config) if codex_config else (Path.home() / ".codex" / "config.toml")
        results["codex"] = upsert_codex_mcp_config(p, entry, dry_run=dry_run)
    return {"ok": True, "entry": entry, "targets": results}


# ── Human-Readable Formatters (Zero Secret Exposure) ──────────────────────────


def format_whoami_human(info: dict[str, Any]) -> str:
    lines = [
        f"회사: {info.get('company_name') or info.get('company_id')}",
        f"사용자: {info.get('display_name') or '(이름 없음)'} ({info.get('email') or '-'})",
        f"부서: {info.get('department') or '-'} · 직급: Lv.{info.get('mgmt_level', 1)} · 역할: {info.get('role') or 'staff'}",
    ]
    spaces = info.get("spaces") or []
    lines.append(f"접근 가능한 위키 공간 ({len(spaces)}개):")
    if not spaces:
        lines.append("  (접근 가능한 공간이 없습니다)")
    else:
        for sp in spaces:
            depts = sp.get("allowed_departments") or []
            dept_txt = ",".join(str(d) for d in depts) if depts else "전체 부서"
            lines.append(
                f"  - {sp.get('slug')} ({sp.get('name')}) · Lv.{sp.get('min_level', 1)}+ · {dept_txt}"
            )
    return "\n".join(lines)


def format_spaces_human(spaces: list[dict[str, Any]]) -> str:
    if not spaces:
        return "접근 가능한 위키 공간이 없습니다."
    lines = [f"접근 가능한 위키 공간 ({len(spaces)}개):"]
    for sp in spaces:
        depts = sp.get("allowed_departments") or []
        dept_txt = ",".join(str(d) for d in depts) if depts else "전체"
        access = sp.get("default_staff_access") or "-"
        lines.append(
            f"  - [{sp.get('slug')}] {sp.get('name')} | 최소직급 Lv.{sp.get('min_level', 1)} | 부서: {dept_txt} | 기본권한: {access}"
        )
    return "\n".join(lines)


def format_search_human(result: dict[str, Any]) -> str:
    rows = result.get("results") or []
    if not rows:
        return f"검색 결과가 없습니다: {result.get('query')}"
    lines = [f"검색 결과 ({len(rows)}건) — 검색어: {result.get('query')}"]
    for idx, item in enumerate(rows, 1):
        space_label = item.get("space_slug") or item.get("space_name") or "-"
        lines.append(
            f"{idx}. [{space_label} | Lv.{item.get('min_level', 1)}+] {item.get('title')} ({item.get('doc_key')})"
        )
        snippet = item.get("snippet") or ""
        if snippet:
            lines.append(f"   {snippet}")
    return "\n".join(lines)


def format_read_human(doc: dict[str, Any]) -> str:
    space_label = doc.get("space_slug") or doc.get("space_name") or "-"
    header = [
        f"# {doc.get('title') or doc.get('doc_key')}",
        f"문서 키: {doc.get('doc_key')} | 공간: {space_label} | 최소직급: Lv.{doc.get('min_level', 1)}+",
        "---",
        doc.get("content_md") or "",
    ]
    return "\n".join(header)


# ── CLI Argument Parser & Entrypoint ──────────────────────────────────────────


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ilson wiki",
        description="일손 사내 위키 직원 CLI 및 MCP 서버 (로컬 .md 저장 없음, PostgreSQL RLS 적용)",
    )
    parser.add_argument("--profile", default=DEFAULT_PROFILE, help="세션 프로필 이름 (기본: default)")
    sub = parser.add_subparsers(dest="command")

    p_login = sub.add_parser("login", help="브라우저 PKCE 자동 연결로 사내 위키 로그인")
    p_login.add_argument("--url", default=None, help="일손 웹 주소 (기본: https://ilson.work)")
    p_login.add_argument("--no-browser", action="store_true", help="브라우저 자동 열기 생략 (URL만 출력)")
    p_login.add_argument("--timeout", type=int, default=DEFAULT_LOGIN_TIMEOUT, help="로그인 대기 시간(초, 기본 180)")
    p_login.add_argument("--json", action="store_true", help="JSON 출력")

    p_logout = sub.add_parser("logout", help="저장된 사내 위키 로그인 세션 삭제")
    p_logout.add_argument("--json", action="store_true", help="JSON 출력")

    p_whoami = sub.add_parser("whoami", help="현재 로그인 계정·직급·접근 가능 공간 실시간 조회")
    p_whoami.add_argument("--json", action="store_true", help="JSON 출력")

    p_spaces = sub.add_parser("spaces", help="접근 가능한 위키 공간 목록 조회")
    p_spaces.add_argument("--json", action="store_true", help="JSON 출력")

    p_search = sub.add_parser("search", help="권한이 허용된 사내 위키 문서 검색")
    p_search.add_argument("query", help="검색어")
    p_search.add_argument("--space", default=None, help="특정 공간 슬러그 필터")
    p_search.add_argument("--limit", type=int, default=10, help="최대 결과 수 (1..50, 기본 10)")
    p_search.add_argument("--json", action="store_true", help="JSON 출력")

    p_read = sub.add_parser("read", help="사내 위키 문서 본문 읽기 (메모리 스트림, 로컬 .md 저장 안 함)")
    p_read.add_argument("target", help="문서 키(doc_key) 또는 문서 UUID")
    p_read.add_argument("--json", action="store_true", help="JSON 출력")
    p_read.add_argument("--raw", action="store_true", help="메타데이터 없이 마크다운 본문만 출력")

    p_write = sub.add_parser("write", help="사내 위키 문서 작성 또는 수정 (RLS 쓰기 권한 검증)")
    p_write.add_argument("doc_key", help="문서 키 (예: engineering/deploy-guide.md)")
    p_write.add_argument("--space", required=True, help="대상 위키 공간 슬러그")
    p_write.add_argument("--title", required=True, help="문서 제목")
    body_src = p_write.add_mutually_exclusive_group(required=True)
    body_src.add_argument("--file", dest="body_file", default=None, help="본문을 읽을 로컬 파일 경로")
    body_src.add_argument("--stdin", dest="body_stdin", action="store_true", help="표준입력(stdin)에서 본문 읽기")
    p_write.add_argument("--json", action="store_true", help="JSON 출력")

    sub.add_parser("mcp", help="MCP stdio JSON-RPC 서버 실행 (stdout은 순수 JSON-RPC만 출력)")

    p_mcp_inst = sub.add_parser("mcp-install", help="Claude/Cursor/Codex용 ilson-wiki MCP 설정 생성·설치")
    p_mcp_inst.add_argument("--claude", action="store_true", help="~/.claude.json 에 ilson-wiki 추가/갱신")
    p_mcp_inst.add_argument("--codex", action="store_true", help="~/.codex/config.toml 에 ilson-wiki 추가/갱신")
    p_mcp_inst.add_argument("--cursor", action="store_true", help="~/.cursor/mcp.json 에 ilson-wiki 추가/갱신")
    p_mcp_inst.add_argument("--all", dest="install_all", action="store_true", help="Claude·Cursor·Codex 모두 설치")
    p_mcp_inst.add_argument("--print", dest="print_only", action="store_true", help="파일 수정 없이 설정 스니펫만 출력")
    p_mcp_inst.add_argument("--dry-run", action="store_true", help="파일을 실제로 쓰지 않고 대상만 확인")
    p_mcp_inst.add_argument("--json", action="store_true", help="JSON 출력")

    return parser


def _run_mcp_delegate(*, profile: str = DEFAULT_PROFILE) -> int:
    lib_dir = str(Path(__file__).resolve().parent)
    if lib_dir not in sys.path:
        sys.path.insert(0, lib_dir)
    import wiki_mcp  # type: ignore[import-not-found]

    return int(wiki_mcp.run_stdio_server(profile=profile))


def main(
    argv: Optional[list[str]] = None,
    *,
    store: Optional[SessionStore] = None,
    http_send: HttpSend = default_http_send,
) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 0

    if args.command == "mcp":
        return _run_mcp_delegate(profile=args.profile)

    try:
        session_store = store or SessionStore(profile=args.profile)

        if args.command == "login":
            def _notify_ready(auth_url: str, _port: int, _state: str, _challenge: str) -> None:
                if not args.json:
                    print("브라우저에서 일손 사내 위키 로그인을 진행해 주세요.", file=sys.stderr)
                    print(f"자동으로 열리지 않으면 아래 주소를 브라우저에 붙여넣으세요:\n  {auth_url}", file=sys.stderr)

            res = login_via_browser(
                web_url=args.url,
                no_browser=args.no_browser,
                timeout=args.timeout,
                store=session_store,
                http_send=http_send,
                on_ready=_notify_ready,
            )
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                company = res.get("company_name") or res.get("company_id")
                name = res.get("display_name") or res.get("email") or "(사용자)"
                dept = res.get("department") or "-"
                lvl = res.get("mgmt_level", 1)
                print(f"로그인 완료: {company} · {name} ({dept} / Lv.{lvl})")
            return 0

        if args.command == "logout":
            session_store.delete()
            if args.json:
                print(json.dumps({"ok": True, "logged_out": True}, ensure_ascii=False))
            else:
                print("사내 위키 로그인 세션을 삭제했습니다.")
            return 0

        if args.command == "mcp-install":
            entry = build_mcp_server_entry()
            do_claude = bool(args.claude or args.install_all)
            do_codex = bool(args.codex or args.install_all)
            do_cursor = bool(args.cursor or args.install_all)
            if args.print_only or not (do_claude or do_codex or do_cursor):
                if args.json:
                    print(json.dumps({"ok": True, "entry": entry}, ensure_ascii=False, indent=2))
                else:
                    print(render_mcp_snippets(entry), end="")
                return 0
            res = install_mcp_configs(
                claude=do_claude,
                codex=do_codex,
                cursor=do_cursor,
                dry_run=args.dry_run,
            )
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                for name, info in res["targets"].items():
                    print(f"[{name}] {info['status']}: {info['path']}")
            return 0

        client = WikiClient(store=session_store, http_send=http_send)

        if args.command == "whoami":
            info = client.whoami()
            if args.json:
                print(json.dumps(info, ensure_ascii=False, indent=2))
            else:
                print(format_whoami_human(info))
            return 0

        if args.command == "spaces":
            spaces = client.list_spaces()
            if args.json:
                print(json.dumps({"ok": True, "spaces": spaces}, ensure_ascii=False, indent=2))
            else:
                print(format_spaces_human(spaces))
            return 0

        if args.command == "search":
            res = client.search(args.query, space=args.space, limit=args.limit, channel="cli")
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(format_search_human(res))
            return 0

        if args.command == "read":
            doc = client.read(args.target, channel="cli")
            if args.json:
                print(json.dumps(doc, ensure_ascii=False, indent=2))
            elif args.raw:
                sys.stdout.write(doc.get("content_md") or "")
                if doc.get("content_md") and not str(doc["content_md"]).endswith("\n"):
                    sys.stdout.write("\n")
            else:
                print(format_read_human(doc))
            return 0

        if args.command == "write":
            if args.body_file is not None:
                body_path = Path(args.body_file).expanduser()
                if not body_path.is_file():
                    raise WikiClientError(f"파일을 찾을 수 없습니다: {body_path}")
                try:
                    with body_path.open("r", encoding="utf-8") as fh:
                        body_text = fh.read(MAX_CONTENT_MD_CHARS + 1)
                except (OSError, UnicodeDecodeError) as exc:
                    raise WikiClientError(f"본문 파일을 읽을 수 없습니다 ({body_path}): {exc}") from exc
            else:
                body_text = sys.stdin.read(MAX_CONTENT_MD_CHARS + 1)
            if len(body_text) > MAX_CONTENT_MD_CHARS:
                raise WikiClientError(f"문서 본문은 최대 {MAX_CONTENT_MD_CHARS}자까지 허용됩니다.")
            res = client.write(
                args.doc_key,
                space=args.space,
                title=args.title,
                body=body_text,
                channel="cli",
            )
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                verb = "수정했습니다" if res["action"] == "updated" else "작성했습니다"
                print(f"문서를 {verb}: [{res['space_slug']}] {res['title']} ({res['doc_key']})")
            return 0

        parser.print_help()
        return 2
    except WikiClientError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"오류: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""macOS desktop launcher builder and native Korean UI runner for Ilson Box.

Creates a single double-clickable `일손.app` on the user's Desktop using
macOS built-in `osacompile`, preserves existing files/symlinks/user edits,
and provides a concise native Korean setup/tools menu without requiring
Terminal commands.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import unicodedata


MANAGED_BY = "ilson-box"
LAUNCHER_VERSION = 1
APP_NAME = "일손.app"
PLAIN_CONFLICT_NAME = "일손"
STATE_FILENAME = "mac-desktop-launcher.json"

OSACOMPILE = "/usr/bin/osacompile"
OSASCRIPT = "/usr/bin/osascript"
CODESIGN = "/usr/bin/codesign"
BASH = "/bin/bash"
SYSTEM_PYTHON = "/usr/bin/python3"
HOMEBREW_ARM_PYTHON = "/opt/homebrew/bin/python3"
HOMEBREW_INTEL_PYTHON = "/usr/local/bin/python3"
STABLE_PYTHON_CANDIDATES = (HOMEBREW_ARM_PYTHON, HOMEBREW_INTEL_PYTHON)
DEFAULT_SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
DEFAULT_CLI_PATH_TAIL = (
    "/opt/homebrew/bin",
    "/usr/local/bin",
    "/usr/bin",
    "/bin",
    "/usr/sbin",
    "/sbin",
)

ALLOWED_ACTIONS = ("open", "onboard", "start", "doctor", "update", "license")

ACTION_LABELS = {
    "open": "업무 화면 열기",
    "onboard": "Claude 로그인 · 회사 소개",
    "start": "예약 업무 시작",
    "doctor": "문제 해결 · 설치 진단",
    "update": "업데이트",
    "license": "라이선스 등록",
}

LABEL_TO_ACTION = {label: action for action, label in ACTION_LABELS.items()}

ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
MAX_DIALOG_OUTPUT = 600


class LauncherError(RuntimeError):
    """Expected operational error with a concise Korean message."""


def validate_safe_abs_path(value: str, label: str = "경로") -> str:
    if not isinstance(value, str) or not value:
        raise LauncherError(f"{label}가 비어 있습니다.")
    if not value.startswith("/"):
        raise LauncherError(f"{label}는 절대 경로여야 합니다.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise LauncherError(f"{label}에 허용되지 않는 제어 문자가 포함되어 있습니다.")
    return value


def applescript_string(text: str) -> str:
    """Return a safe AppleScript string expression supporting quotes, backslashes, and newlines."""
    clean = text.replace("\r\n", "\n").replace("\r", "\n")
    parts = clean.split("\n")
    encoded = [
        '"' + part.replace("\\", "\\\\").replace('"', '\\"') + '"'
        for part in parts
    ]
    return " & linefeed & ".join(encoded)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sanitize_output(
    text: str,
    redact: tuple[str, ...] = (),
    max_length: int | None = MAX_DIALOG_OUTPUT,
) -> str:
    cleaned = ANSI_ESCAPE_RE.sub("", text or "")
    for secret in redact:
        if secret:
            cleaned = cleaned.replace(secret, "[REDACTED]")
            stripped = secret.strip()
            if stripped and stripped != secret:
                cleaned = cleaned.replace(stripped, "[REDACTED]")
    lines = [line.rstrip() for line in cleaned.splitlines() if line.strip()]
    joined = "\n".join(lines).strip()
    if max_length is not None and len(joined) > max_length:
        return joined[: max_length - 3].rstrip() + "..."
    return joined


def is_sandbox_box(box_home: Path) -> bool:
    return (box_home / "state" / "sandbox").exists()


def _is_cellar_python_path(path_str: str) -> bool:
    return "/Cellar/python" in path_str or "/Frameworks/Python.framework/" in path_str


def resolve_python_path(preferred: str | None = None) -> str:
    candidates: list[str] = []
    if preferred:
        candidates.append(os.path.abspath(preferred) if preferred.startswith("/") else preferred)
    candidates.extend(STABLE_PYTHON_CANDIDATES)
    if sys.executable:
        abs_exec = os.path.abspath(sys.executable)
        if not _is_cellar_python_path(abs_exec):
            candidates.append(abs_exec)
    candidates.append(SYSTEM_PYTHON)
    if sys.executable:
        candidates.append(os.path.abspath(sys.executable))
    for cand in candidates:
        if not cand or not cand.startswith("/"):
            continue
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return validate_safe_abs_path(cand, "Python 경로")
    return SYSTEM_PYTHON


def _is_safe_path_entry(path_str: str) -> bool:
    if not path_str or not path_str.startswith("/"):
        return False
    if ":" in path_str:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path_str):
        return False
    return True


def build_command_path(user_home: Path, cli_path: Path) -> str:
    entries: list[str] = []
    for candidate in (user_home / ".local" / "bin", cli_path.parent):
        cand_str = os.path.abspath(str(candidate))
        if not _is_safe_path_entry(cand_str):
            continue
        try:
            if candidate.is_symlink():
                continue
        except OSError:
            continue
        if cand_str not in entries:
            entries.append(cand_str)
    for sys_dir in DEFAULT_CLI_PATH_TAIL:
        if sys_dir not in entries:
            entries.append(sys_dir)
    return ":".join(entries)


def resolve_claude_path(user_home: Path, cli_path: Path) -> str | None:
    candidates = [
        user_home / ".local" / "bin" / "claude",
        cli_path.parent / "claude",
        Path("/opt/homebrew/bin/claude"),
        Path("/usr/local/bin/claude"),
    ]
    for cand in candidates:
        cand_str = str(cand)
        if os.path.isfile(cand_str) and os.access(cand_str, os.X_OK):
            try:
                return validate_safe_abs_path(cand_str, "Claude 경로")
            except LauncherError:
                continue
    return None


def _read_context_company_ready(box_home: Path) -> bool:
    candidates = []
    if (box_home / "state" / "company.json").exists():
        candidates.append(box_home / "vault" / "company" / "CONTEXT.md")
    candidates.append(box_home / "vault" / "CONTEXT.md")
    for ctx in candidates:
        if not ctx.is_file() or ctx.is_symlink():
            continue
        try:
            content = ctx.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in content.splitlines():
            if line.startswith("- 회사명:"):
                company = line.split(":", 1)[1].strip()
                if company and not company.startswith("("):
                    return True
                return False
    return False


def _read_box_trusted(user_home: Path, box_home: Path) -> bool:
    claude_json = user_home / ".claude.json"
    if not claude_json.is_file() or claude_json.is_symlink():
        return False
    try:
        if claude_json.stat().st_size > 2 * 1024 * 1024:
            return False
        data = json.loads(claude_json.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    projects = data.get("projects")
    if not isinstance(projects, dict):
        return False
    keys = {str(box_home), os.path.realpath(str(box_home))}
    for key in keys:
        entry = projects.get(key)
        if isinstance(entry, dict) and entry.get("hasTrustDialogAccepted") is True:
            return True
    return False


def _read_license_indicator(box_home: Path) -> str:
    """Offline read-only hint; never reads the serial value itself."""
    lic_dir = box_home / "state" / "license"
    serial_path = lic_dir / "serial"
    if not serial_path.is_file() or serial_path.is_symlink():
        return "missing"
    state_path = lic_dir / "state.json"
    if state_path.is_file() and not state_path.is_symlink():
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("denied"):
                return "needs_attention"
        except (OSError, ValueError):
            return "needs_attention"
    return "present"


def inspect_status(box_home: Path, user_home: Path, cli_path: Path) -> dict:
    """Inspect local Box readiness offline without side effects or network calls."""
    box_ready = (box_home / "CLAUDE.md").is_file() and (box_home / "lib" / "web-admin.py").is_file()
    sandbox = is_sandbox_box(box_home)
    context_ok = _read_context_company_ready(box_home)
    trust_ok = _read_box_trusted(user_home, box_home)
    setup_complete = (box_home / "state" / "setup-complete").is_file()
    setup_pending = (box_home / "state" / "setup-pending").exists()
    jobs_ok = setup_complete and not setup_pending and not sandbox
    license_hint = _read_license_indicator(box_home)
    claude_bin = resolve_claude_path(user_home, cli_path)
    ready_for_direct_open = bool(box_ready and not sandbox and context_ok and jobs_ok)

    if ready_for_direct_open:
        recommended = "open"
    elif not box_ready:
        recommended = "doctor"
    elif not context_ok or not trust_ok:
        recommended = "onboard"
    elif not jobs_ok:
        recommended = "start"
    else:
        recommended = "open"

    return {
        "box_ready": box_ready,
        "is_sandbox": sandbox,
        "context_ok": context_ok,
        "trust_ok": trust_ok,
        "jobs_ok": jobs_ok,
        "license_hint": license_hint,
        "claude_installed": claude_bin is not None,
        "claude_path": claude_bin,
        "ready_for_direct_open": ready_for_direct_open,
        "recommended_action": recommended,
    }


def build_applet_source(
    *,
    python_path: str,
    helper_path: str,
    fallback_helper_path: str,
    cli_path: str,
    box_home: str,
    user_home: str,
) -> str:
    """Generate the AppleScript source compiled into `일손.app`."""
    for value, label in (
        (python_path, "Python 경로"),
        (helper_path, "런처 도우미 경로"),
        (fallback_helper_path, "예비 런처 도우미 경로"),
        (cli_path, "ilson CLI 경로"),
        (box_home, "박스 경로"),
        (user_home, "홈 경로"),
    ):
        validate_safe_abs_path(value, label)

    runtime_pythons: list[str] = []
    if python_path != SYSTEM_PYTHON:
        runtime_pythons.append(python_path)
    for cand in (HOMEBREW_ARM_PYTHON, HOMEBREW_INTEL_PYTHON, SYSTEM_PYTHON):
        if cand not in runtime_pythons:
            runtime_pythons.append(cand)
    python_candidates_expr = "{" + ", ".join(applescript_string(p) for p in runtime_pythons) + "}"

    return "\n".join(
        [
            'use framework "AppKit"',
            "use scripting additions",
            "",
            f'property ilsonManagedBy : {applescript_string(MANAGED_BY)}',
            f"property ilsonLauncherVersion : {LAUNCHER_VERSION}",
            f"property ilsonPythonPath : {applescript_string(python_path)}",
            f"property ilsonPythonCandidates : {python_candidates_expr}",
            f"property ilsonHelperPath : {applescript_string(helper_path)}",
            f"property ilsonFallbackHelperPath : {applescript_string(fallback_helper_path)}",
            f"property ilsonCliPath : {applescript_string(cli_path)}",
            f"property ilsonBoxHome : {applescript_string(box_home)}",
            f"property ilsonUserHome : {applescript_string(user_home)}",
            "",
            "on run",
            "    set optHeld to false",
            "    try",
            "        set modFlags to (current application's NSEvent's modifierFlags()) as integer",
            "        if ((modFlags div 524288) mod 2) is 1 then",
            "            set optHeld to true",
            "        end if",
            "    end try",
            "",
            '    set pyBin to ""',
            "    repeat with candPy in ilsonPythonCandidates",
            "        set candPath to contents of candPy",
            "        if my isExecutable(candPath) then",
            "            set pyBin to candPath",
            "            exit repeat",
            "        end if",
            "    end repeat",
            '    if pyBin is "" then',
            '        display alert "일손을 열 수 없습니다" message "Python 실행 파일을 찾지 못했습니다. 일손 설치 상태를 확인해 주세요." as warning buttons {"닫기"} default button "닫기"',
            "        return",
            "    end if",
            "",
            "    set helperScript to ilsonHelperPath",
            "    if not (my pathExists(helperScript)) then",
            "        if my pathExists(ilsonFallbackHelperPath) then",
            "            set helperScript to ilsonFallbackHelperPath",
            "        else",
            '            display alert "일손을 열 수 없습니다" message "일손 런처 파일을 찾지 못했습니다. 터미널에서 ilson doctor --install 로 확인해 주세요." as warning buttons {"닫기"} default button "닫기"',
            "            return",
            "        end if",
            "    end if",
            "",
            '    set modeArg to "launch"',
            "    if optHeld then",
            '        set modeArg to "settings"',
            "    end if",
            "",
            '    set cmd to quoted form of pyBin & " -B " & quoted form of helperScript & " run --mode " & quoted form of modeArg & " --cli " & quoted form of ilsonCliPath & " --home " & quoted form of ilsonBoxHome & " --user-home " & quoted form of ilsonUserHome',
            "    try",
            "        return do shell script cmd",
            "    on error errMsg number errNum",
            "        if errNum is not -128 then",
            '            display alert "일손 실행 중 문제가 생겼습니다" message ("설치 진단이나 설정 메뉴에서 상태를 확인해 주세요." & linefeed & linefeed & errMsg) as warning buttons {"닫기"} default button "닫기"',
            "        end if",
            "    end try",
            "end run",
            "",
            "on pathExists(posixPath)",
            "    try",
            "        set fm to current application's NSFileManager's defaultManager()",
            "        return (fm's fileExistsAtPath:posixPath) as boolean",
            "    on error",
            "        return false",
            "    end try",
            "end pathExists",
            "",
            "on isExecutable(posixPath)",
            "    try",
            "        set fm to current application's NSFileManager's defaultManager()",
            "        return (fm's isExecutableFileAtPath:posixPath) as boolean",
            "    on error",
            "        return false",
            "    end try",
            "end isExecutable",
            "",
        ]
    )


def _norm_path(path_str: str) -> str:
    return unicodedata.normalize("NFC", os.path.realpath(path_str))


def _bundle_inventory(app_path: Path) -> list[str]:
    entries = []
    for path in app_path.rglob("*"):
        rel = unicodedata.normalize("NFC", str(path.relative_to(app_path)))
        entries.append(rel)
    return sorted(entries)


def _bundle_fingerprint(app_path: Path) -> dict | None:
    main_scpt = app_path / "Contents" / "Resources" / "Scripts" / "main.scpt"
    info_plist = app_path / "Contents" / "Info.plist"
    if not main_scpt.is_file() or main_scpt.is_symlink():
        return None
    if not info_plist.is_file() or info_plist.is_symlink():
        return None
    try:
        return {
            "main_scpt_sha256": sha256_file(main_scpt),
            "info_plist_sha256": sha256_file(info_plist),
            "bundle_files": _bundle_inventory(app_path),
        }
    except OSError:
        return None


def _read_state_meta(state_path: Path) -> dict | None:
    if not state_path.is_file() or state_path.is_symlink():
        return None
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("managed_by") != MANAGED_BY:
        return None
    return data


def _write_state_meta(state_path: Path, payload: dict) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    if state_path.is_symlink() or (state_path.exists() and not state_path.is_file()):
        raise LauncherError(f"런처 상태 파일 위치를 확인하세요: {state_path}")
    fd, tmp_name = tempfile.mkstemp(prefix=".mac-launcher-", dir=str(state_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_name, state_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _is_unmodified_managed_bundle(app_path: Path, state_meta: dict | None) -> bool:
    if not state_meta:
        return False
    recorded_path = state_meta.get("app_path")
    if not isinstance(recorded_path, str):
        return False
    if _norm_path(recorded_path) != _norm_path(str(app_path)):
        return False
    fp = _bundle_fingerprint(app_path)
    if not fp:
        return False
    return (
        fp["main_scpt_sha256"] == state_meta.get("main_scpt_sha256")
        and fp["info_plist_sha256"] == state_meta.get("info_plist_sha256")
        and fp["bundle_files"] == state_meta.get("bundle_files")
    )


def _run_tool(args: list[str], *, timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=timeout,
        env={"PATH": DEFAULT_SYSTEM_PATH, "LANG": "ko_KR.UTF-8"},
    )


def install_launcher(
    *,
    box_home: Path,
    cli_path: Path,
    user_home: Path,
    desktop_dir: Path | None = None,
    python_path: str | None = None,
    allow_sandbox: bool = False,
) -> dict:
    """Install or update Desktop `일손.app` safely without clobbering user files."""
    if sys.platform != "darwin":
        return {"status": "SKIPPED", "message": "macOS 전용 기능입니다."}

    box_abs = Path(validate_safe_abs_path(os.path.abspath(str(box_home)), "박스 경로"))
    cli_abs = Path(validate_safe_abs_path(os.path.realpath(str(cli_path)), "CLI 경로"))
    home_abs = Path(validate_safe_abs_path(os.path.abspath(str(user_home)), "홈 경로"))

    if box_abs.is_symlink() or (box_abs / "state").is_symlink():
        raise LauncherError(f"박스 또는 상태 폴더가 심링크라 아이콘을 만들지 않았습니다: {box_abs}")

    if not allow_sandbox and (is_sandbox_box(box_abs) or os.environ.get("ILSON_DRY_RUN") == "1"):
        return {
            "status": "SKIPPED",
            "message": "샌드박스/모의 실행에서는 바탕화면 아이콘을 생성하지 않습니다.",
        }

    desktop = desktop_dir if desktop_dir is not None else (home_abs / "Desktop")
    if desktop.is_symlink():
        raise LauncherError(f"바탕화면 경로가 심링크라 아이콘을 만들지 않았습니다: {desktop}")
    if desktop.exists() and not desktop.is_dir():
        raise LauncherError(f"바탕화면 경로가 폴더가 아닙니다: {desktop}")
    if not desktop.exists():
        return {
            "status": "SKIPPED",
            "message": f"바탕화면 폴더가 없어 아이콘 생성을 건너뛰었습니다 ({desktop})",
        }

    plain_conflict = desktop / PLAIN_CONFLICT_NAME
    if os.path.lexists(plain_conflict):
        return {
            "status": "PRESERVED",
            "app_path": str(desktop / APP_NAME),
            "message": f"바탕화면에 기존 '{PLAIN_CONFLICT_NAME}' 항목이 있어 덮어쓰지 않았습니다.",
        }

    app_path = desktop / APP_NAME
    state_path = box_abs / "state" / STATE_FILENAME
    state_meta = _read_state_meta(state_path)

    py_bin = resolve_python_path(python_path)
    helper_path = str(box_abs / "lib" / "mac_desktop_launcher.py")
    fallback_helper = str(cli_abs.parent / "template" / "lib" / "mac_desktop_launcher.py")

    script_source = build_applet_source(
        python_path=py_bin,
        helper_path=helper_path,
        fallback_helper_path=fallback_helper,
        cli_path=str(cli_abs),
        box_home=str(box_abs),
        user_home=str(home_abs),
    )
    config_sha256 = sha256_text(script_source)

    updating_existing = False
    if os.path.lexists(app_path):
        if app_path.is_symlink():
            return {
                "status": "PRESERVED",
                "app_path": str(app_path),
                "message": "바탕화면의 '일손.app' 심링크를 보존했습니다.",
            }
        if not app_path.is_dir():
            return {
                "status": "PRESERVED",
                "app_path": str(app_path),
                "message": "바탕화면의 기존 '일손.app' 파일을 보존했습니다.",
            }
        if not _is_unmodified_managed_bundle(app_path, state_meta):
            return {
                "status": "PRESERVED",
                "app_path": str(app_path),
                "message": "바탕화면의 기존 '일손.app'(또는 사용자 수정본)을 보존했습니다.",
            }
        if (
            state_meta.get("config_sha256") == config_sha256
            and state_meta.get("launcher_version") == LAUNCHER_VERSION
        ):
            return {
                "status": "UNCHANGED",
                "app_path": str(app_path),
                "message": str(app_path),
            }
        updating_existing = True

    if not os.path.isfile(OSACOMPILE) or not os.access(OSACOMPILE, os.X_OK):
        raise LauncherError("macOS 기본 도구 osacompile 을 찾지 못했습니다.")

    # Stage compile in a temporary directory first so an existing bundle is never broken.
    with tempfile.TemporaryDirectory(prefix="ilson-launcher-stage-") as stage_dir:
        stage_root = Path(stage_dir)
        src_file = stage_root / "ilson-launcher.applescript"
        stage_app = stage_root / APP_NAME
        src_file.write_text(script_source, encoding="utf-8")

        stage_res = _run_tool([OSACOMPILE, "-o", str(stage_app), str(src_file)])
        if stage_res.returncode != 0:
            detail = sanitize_output(stage_res.stderr or stage_res.stdout)
            raise LauncherError(f"런처 앱 컴파일에 실패했습니다. {detail}".strip())

        # Re-verify no concurrent file/symlink appeared right before writing to Desktop.
        if not updating_existing and (os.path.lexists(app_path) or os.path.lexists(plain_conflict)):
            return {
                "status": "PRESERVED",
                "app_path": str(app_path),
                "message": "바탕화면에 기존 '일손' 항목이 생겨 덮어쓰지 않았습니다.",
            }

        real_res = _run_tool([OSACOMPILE, "-o", str(app_path), str(src_file)])
        if real_res.returncode != 0:
            detail = sanitize_output(real_res.stderr or real_res.stdout)
            raise LauncherError(f"바탕화면 아이콘 생성에 실패했습니다. {detail}".strip())

    # Re-sign after in-place update so sealed bundle resources stay valid.
    if updating_existing and os.path.isfile(CODESIGN) and os.access(CODESIGN, os.X_OK):
        sign_res = _run_tool([CODESIGN, "--force", "--sign", "-", str(app_path)])
        if sign_res.returncode != 0:
            detail = sanitize_output(sign_res.stderr or sign_res.stdout)
            raise LauncherError(f"바탕화면 아이콘 서명 갱신에 실패했습니다. {detail}".strip())

    fp = _bundle_fingerprint(app_path)
    if not fp:
        raise LauncherError("생성된 바탕화면 아이콘 구성을 확인하지 못했습니다.")

    new_meta = {
        "managed_by": MANAGED_BY,
        "launcher_version": LAUNCHER_VERSION,
        "app_path": str(app_path),
        "box_home": str(box_abs),
        "cli_path": str(cli_abs),
        "config_sha256": config_sha256,
        **fp,
    }
    _write_state_meta(state_path, new_meta)

    return {
        "status": "UPDATED" if updating_existing else "CREATED",
        "app_path": str(app_path),
        "message": str(app_path),
    }


def build_cli_command(cli_path: Path, action: str, python_path: str | None = None) -> list[str]:
    """Return the fixed allowlisted CLI argv for an action (no shell, no arbitrary args)."""
    if action not in ALLOWED_ACTIONS or action == "onboard":
        raise LauncherError(f"허용되지 않은 CLI 동작입니다: {action}")
    cli_str = validate_safe_abs_path(str(cli_path), "CLI 경로")
    if os.access(cli_str, os.X_OK):
        prefix = [cli_str]
    else:
        first_line = ""
        try:
            with open(cli_str, "r", encoding="utf-8", errors="ignore") as handle:
                first_line = handle.readline()
        except OSError:
            pass
        if "python" in first_line:
            prefix = [resolve_python_path(python_path), "-B", cli_str]
        else:
            prefix = [BASH, cli_str]

    if action == "open":
        return prefix + ["open"]
    if action == "start":
        return prefix + ["start"]
    if action == "doctor":
        return prefix + ["doctor", "--install"]
    if action == "update":
        return prefix + ["update"]
    if action == "license":
        return prefix + ["license", "activate", "--stdin"]
    raise LauncherError(f"허용되지 않은 CLI 동작입니다: {action}")


def build_onboard_terminal_script(box_home: Path, claude_bin: str) -> str:
    """Build fixed AppleScript to open Terminal in the exact Box folder and run `claude /onboard`."""
    box_str = validate_safe_abs_path(str(box_home), "박스 경로")
    claude_str = validate_safe_abs_path(claude_bin, "Claude 경로")
    shell_cmd = f"cd {shlex.quote(box_str)} && {shlex.quote(claude_str)} /onboard"
    return "\n".join(
        [
            'tell application "Terminal"',
            "    activate",
            f"    do script {applescript_string(shell_cmd)}",
            "end tell",
        ]
    )


def build_menu_prompt(status: dict) -> str:
    box_txt = "준비됨" if status["box_ready"] else "설치 필요"
    ctx_txt = "완료" if status["context_ok"] else "필요"
    if status["is_sandbox"]:
        jobs_txt = "샌드박스"
    elif status["jobs_ok"]:
        jobs_txt = "실행 중"
    else:
        jobs_txt = "대기 중"
    lic_map = {"present": "등록됨", "needs_attention": "확인 필요", "missing": "미등록"}
    lic_txt = lic_map.get(status["license_hint"], "미등록")

    if status["ready_for_direct_open"]:
        return (
            "일손 설정 및 도구\n\n"
            f"• 박스: {box_txt} · 회사 소개: {ctx_txt} · 예약 업무: {jobs_txt} · 라이선스: {lic_txt}\n"
            "• 평소에는 바탕화면 '일손'을 누르면 바로 업무 화면이 열립니다.\n"
            "• 설정 재진입: Option 키를 누른 채 '일손' 열기 또는 ilson launcher\n\n"
            "원하는 작업을 선택하세요."
        )
    return (
        "일손 시작 안내 및 설정\n\n"
        f"• 박스: {box_txt} · 회사 소개: {ctx_txt} · 예약 업무: {jobs_txt} · 라이선스: {lic_txt}\n"
        "• 준비가 끝나면 바탕화면 '일손'을 누를 때 바로 업무 화면이 열립니다.\n"
        "• 창을 열기만 해서는 등록·예약·업데이트가 실행되지 않습니다.\n\n"
        "원하는 작업을 선택한 뒤 '실행'을 누르세요."
    )


def next_step_for_failure(action: str) -> str:
    hints = {
        "open": "다음 조치: '문제 해결 · 설치 진단'으로 상태를 확인하거나 잠시 후 다시 시도하세요.",
        "onboard": "다음 조치: Claude 설치 상태와 시스템 설정 > 자동화(Terminal) 권한을 확인한 뒤 다시 시도하세요.",
        "start": "다음 조치: 먼저 'Claude 로그인 · 회사 소개'를 완료한 뒤 다시 시도하세요.",
        "doctor": "다음 조치: 위 진단 내용을 확인하고 필요한 조치를 마친 뒤 다시 시도하세요.",
        "update": "다음 조치: 인터넷 연결과 라이선스 등록 상태를 확인한 뒤 다시 시도하세요.",
        "license": "다음 조치: 시리얼 번호 오타와 인터넷 연결을 확인한 뒤 다시 시도하세요.",
    }
    return hints.get(action, "다음 조치: 상태를 확인한 뒤 다시 시도하세요.")


def _extract_json_object(text: str) -> dict | None:
    if not text or "{" not in text:
        return None
    decoder = json.JSONDecoder()
    pos = 0
    while True:
        idx = text.find("{", pos)
        if idx == -1:
            return None
        try:
            obj, _ = decoder.raw_decode(text, idx)
        except ValueError:
            pos = idx + 1
            continue
        if isinstance(obj, dict):
            return obj
        pos = idx + 1


def _format_failure_item(item: object) -> str:
    if isinstance(item, dict):
        parts = []
        step = item.get("step") or item.get("name") or item.get("id")
        reason = item.get("message") or item.get("reason") or item.get("error") or item.get("code")
        if step:
            parts.append(str(step))
        if reason:
            parts.append(str(reason))
        if parts:
            return " - ".join(parts)
        return "세부 오류 기록 있음"
    if isinstance(item, str) and item.strip():
        return item.strip()
    return ""


def _describe_current_detection(current_raw: object) -> str:
    current = str(current_raw or "").strip().lower()
    if current in ("ok", "pass", "passed", "confirmed", "found", "ready", "available"):
        return "확인됨"
    if current in ("fail", "failed", "missing", "error"):
        return "찾지 못함"
    return "미확인"


def format_doctor_result(rc: int, output: str) -> tuple[str, str, str]:
    """Translate raw `ilson doctor --install` output into concise Korean UI copy.

    Returns `(kind, title, message)` where `kind` is one of `"ok"`, `"unrecorded"`, or `"error"`.
    """
    data = _extract_json_object(output)
    if data is None:
        if rc == 0:
            summary = sanitize_output(output) or "설치 진단에서 문제가 발견되지 않았습니다."
            return "ok", "설치 진단 결과", summary
        detail = sanitize_output(output) or "설치 진단에서 확인이 필요한 항목이 발견되었습니다."
        return "error", "설치 진단 실패", f"{detail}\n\n{next_step_for_failure('doctor')}"

    run_id = data.get("run_id")
    status = str(data.get("status") or "").strip().lower()
    log_status = str(data.get("log_status") or "").strip().lower()
    first_failure = data.get("first_failure")
    steps = data.get("steps") if isinstance(data.get("steps"), dict) else {}
    current_ko = _describe_current_detection(data.get("current"))
    vault_exists = data.get("vault_exists")

    failed_steps: list[str] = []
    for step_name, step_val in steps.items():
        if isinstance(step_val, dict):
            st_state = str(step_val.get("status") or step_val.get("result") or "").strip().lower()
            if st_state in ("fail", "failed", "error", "interrupted"):
                failed_steps.append(str(step_name))
        elif isinstance(step_val, str) and step_val.strip().lower() in ("fail", "failed", "error", "interrupted"):
            failed_steps.append(str(step_name))

    is_unrecorded = (
        rc != 0
        and not run_id
        and not first_failure
        and not failed_steps
        and not steps
        and log_status in ("ok", "missing", "not_found", "empty", "")
    )
    if is_unrecorded:
        info_lines = [
            "아직 기록된 설치 진단 내역이 없습니다.",
            f"• 현재 환경 ilson 명령: {current_ko}",
        ]
        if isinstance(vault_exists, bool):
            info_lines.append(f"• 일손 작업 폴더: {'확인됨' if vault_exists else '없음'}")
        head = sanitize_output("\n".join(info_lines))
        next_step = "다음 조치: 설치가 아직 끝나지 않았다면 초기 설정을 먼저 마친 뒤 다시 진단해 주세요."
        return "unrecorded", "설치 진단 기록 없음", f"{head}\n\n{next_step}"

    if rc == 0 and not first_failure and not failed_steps:
        info_lines = [
            "설치 진단 결과: 정상입니다.",
            f"• 현재 환경 ilson 명령: {current_ko}",
        ]
        if isinstance(vault_exists, bool):
            info_lines.append(f"• 일손 작업 폴더: {'확인됨' if vault_exists else '없음'}")
        info_lines.append("문제가 발견되지 않았습니다.")
        return "ok", "설치 진단 결과", sanitize_output("\n".join(info_lines))

    if log_status in ("corrupt", "invalid", "error"):
        headline = "설치 진단 기록을 읽지 못했습니다."
    elif status == "interrupted":
        headline = "설치 과정이 중간에 중단된 기록이 있습니다."
    else:
        headline = "설치 진단에서 문제가 발견되었습니다."

    err_lines = [headline]
    failure_text = _format_failure_item(first_failure)
    if failure_text:
        err_lines.append(f"• 주요 원인: {failure_text}")
    if failed_steps:
        err_lines.append(f"• 실패 항목: {', '.join(failed_steps[:5])}")
    err_lines.append(f"• 현재 환경 ilson 명령: {current_ko}")
    if isinstance(vault_exists, bool):
        err_lines.append(f"• 일손 작업 폴더: {'확인됨' if vault_exists else '없음'}")
    head = sanitize_output("\n".join(err_lines))
    return "error", "설치 진단 실패", f"{head}\n\n{next_step_for_failure('doctor')}"


class AppleScriptUI:
    """Native macOS dialog driver via `/usr/bin/osascript -` (stdin only, no System Events)."""

    def __init__(self, osascript_bin: str = OSASCRIPT):
        self.osascript_bin = osascript_bin

    def _run_script(self, script: str, *, timeout: int = 300) -> subprocess.CompletedProcess:
        return subprocess.run(
            [self.osascript_bin, "-"],
            input=script,
            capture_output=True,
            text=True,
            timeout=timeout,
            env={"PATH": DEFAULT_SYSTEM_PATH, "LANG": "ko_KR.UTF-8"},
        )

    @staticmethod
    def build_choose_menu_script(prompt: str, items: list[str], default_item: str) -> str:
        items_expr = "{" + ", ".join(applescript_string(item) for item in items) + "}"
        return "\n".join(
            [
                "tell current application to activate",
                f"set itemsList to {items_expr}",
                (
                    "set chosenItem to choose from list itemsList "
                    'with title "일손" '
                    f"with prompt {applescript_string(prompt)} "
                    f"default items {{{applescript_string(default_item)}}} "
                    'OK button name "실행" cancel button name "닫기"'
                ),
                "if chosenItem is false then",
                '    return ""',
                "else",
                "    return item 1 of chosenItem",
                "end if",
            ]
        )

    @staticmethod
    def build_dialog_script(
        title: str,
        message: str,
        buttons: list[str],
        default_button: str,
        cancel_button: str | None = None,
    ) -> str:
        btn_expr = "{" + ", ".join(applescript_string(btn) for btn in buttons) + "}"
        cancel_part = f" cancel button {applescript_string(cancel_button)}" if cancel_button else ""
        return "\n".join(
            [
                "tell current application to activate",
                "try",
                (
                    f"    set res to display dialog {applescript_string(message)} "
                    f"with title {applescript_string(title)} "
                    f"buttons {btn_expr} default button {applescript_string(default_button)}"
                    f"{cancel_part}"
                ),
                "    return button returned of res",
                "on error number -128",
                '    return ""',
                "end try",
            ]
        )

    @staticmethod
    def build_hidden_prompt_script(title: str, message: str, ok_label: str = "등록") -> str:
        return "\n".join(
            [
                "tell current application to activate",
                "try",
                (
                    f"    set res to display dialog {applescript_string(message)} "
                    'default answer "" with hidden answer '
                    f"with title {applescript_string(title)} "
                    f'buttons {{"취소", {applescript_string(ok_label)}}} '
                    f"default button {applescript_string(ok_label)} "
                    'cancel button "취소"'
                ),
                f"    if button returned of res is {applescript_string(ok_label)} then",
                '        return "OK:" & (text returned of res)',
                "    else",
                '        return "CANCEL"',
                "    end if",
                "on error number -128",
                '    return "CANCEL"',
                "end try",
            ]
        )

    def choose_action(self, status: dict) -> str | None:
        items = [ACTION_LABELS[key] for key in ALLOWED_ACTIONS]
        default_key = status.get("recommended_action", "open")
        default_label = ACTION_LABELS.get(default_key, ACTION_LABELS["open"])
        script = self.build_choose_menu_script(build_menu_prompt(status), items, default_label)
        res = self._run_script(script)
        if res.returncode != 0:
            return None
        chosen = res.stdout.strip()
        if not chosen:
            return None
        return LABEL_TO_ACTION.get(chosen)

    def confirm(self, title: str, message: str, ok_label: str) -> bool:
        script = self.build_dialog_script(
            title=title,
            message=message,
            buttons=["취소", ok_label],
            default_button=ok_label,
            cancel_button="취소",
        )
        res = self._run_script(script)
        return res.returncode == 0 and res.stdout.strip() == ok_label

    def prompt_hidden(self, title: str, message: str, ok_label: str = "등록") -> str | None:
        script = self.build_hidden_prompt_script(title=title, message=message, ok_label=ok_label)
        res = self._run_script(script)
        if res.returncode != 0:
            return None
        raw = res.stdout
        if raw.endswith("\n"):
            raw = raw[:-1]
        if not raw.startswith("OK:"):
            return None
        return raw[3:]

    def show_info(self, title: str, message: str, buttons: list[str], default_button: str) -> str:
        cancel_btn = "닫기" if "닫기" in buttons else None
        script = self.build_dialog_script(
            title=title,
            message=message,
            buttons=buttons,
            default_button=default_button,
            cancel_button=cancel_btn,
        )
        res = self._run_script(script)
        return res.stdout.strip() if res.returncode == 0 else ""

    def show_error(self, title: str, message: str, *, allow_settings: bool = False) -> str:
        secondary = "설정·도구 열기" if allow_settings else "메뉴로"
        buttons = ["닫기", secondary, "다시 시도"]
        script = self.build_dialog_script(
            title=title,
            message=message,
            buttons=buttons,
            default_button="다시 시도",
            cancel_button="닫기",
        )
        res = self._run_script(script)
        return res.stdout.strip() if res.returncode == 0 else "닫기"

    def open_terminal_onboard(self, box_home: Path, claude_bin: str) -> tuple[int, str]:
        script = build_onboard_terminal_script(box_home, claude_bin)
        res = self._run_script(script, timeout=30)
        combined = sanitize_output(res.stderr or res.stdout)
        return res.returncode, combined


class CommandRunner:
    """Runs fixed allowlisted CLI actions without shell=True or ambient PATH dependence."""

    def __init__(self, python_path: str | None = None):
        self.python_path = python_path

    def run_cli(
        self,
        cli_path: Path,
        box_home: Path,
        user_home: Path,
        action: str,
        *,
        stdin_text: str | None = None,
        timeout: int = 180,
    ) -> tuple[int, str]:
        argv = build_cli_command(cli_path, action, python_path=self.python_path)
        env = {
            "HOME": str(user_home),
            "ILSON_HOME": str(box_home),
            "PATH": build_command_path(user_home, cli_path),
            "LANG": "ko_KR.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        try:
            proc = subprocess.run(
                argv,
                input=stdin_text,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
            )
        except subprocess.TimeoutExpired:
            return 124, "실행 시간이 초과되었습니다."
        except OSError as exc:
            return 127, f"명령을 실행하지 못했습니다: {exc.strerror or exc}"

        redact = (stdin_text,) if stdin_text else ()
        combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part)
        max_len = 16384 if action == "doctor" else MAX_DIALOG_OUTPUT
        return proc.returncode, sanitize_output(combined, redact=redact, max_length=max_len)


class LauncherController:
    """Orchestrates direct launch vs settings menu and explicit user confirmations."""

    def __init__(
        self,
        *,
        box_home: Path,
        cli_path: Path,
        user_home: Path,
        ui: AppleScriptUI | None = None,
        runner: CommandRunner | None = None,
    ):
        self.box_home = Path(validate_safe_abs_path(os.path.abspath(str(box_home)), "박스 경로"))
        self.cli_path = Path(validate_safe_abs_path(os.path.abspath(str(cli_path)), "CLI 경로"))
        self.user_home = Path(validate_safe_abs_path(os.path.abspath(str(user_home)), "홈 경로"))
        self.ui = ui if ui is not None else AppleScriptUI()
        self.runner = runner if runner is not None else CommandRunner()

    def status(self) -> dict:
        return inspect_status(self.box_home, self.user_home, self.cli_path)

    def dry_run_plan(self, mode: str) -> dict:
        st = self.status()
        direct = mode == "launch" and st["ready_for_direct_open"]
        return {
            "mode": mode,
            "resolved_route": "direct_open" if direct else "settings_menu",
            "side_effects_on_open": "ilson open" if direct else "none",
            "cli_path": str(self.cli_path),
            "box_home": str(self.box_home),
            "user_home": str(self.user_home),
            "allowed_actions": list(ALLOWED_ACTIONS),
            "status": st,
        }

    def run(self, mode: str = "launch") -> int:
        if mode not in ("launch", "settings"):
            raise LauncherError(f"알 수 없는 실행 모드입니다: {mode}")

        st = self.status()
        if mode == "launch" and st["ready_for_direct_open"]:
            return self._run_direct_open()
        return self._run_menu_loop()

    def _run_direct_open(self) -> int:
        while True:
            rc, output = self.runner.run_cli(self.cli_path, self.box_home, self.user_home, "open")
            if rc == 0:
                return 0
            detail = output or "업무 화면을 열지 못했습니다."
            msg = f"{detail}\n\n{next_step_for_failure('open')}"
            choice = self.ui.show_error("일손 업무 화면 열기 실패", msg, allow_settings=True)
            if choice == "다시 시도":
                continue
            if choice == "설정·도구 열기":
                return self._run_menu_loop()
            return 0

    def _run_menu_loop(self) -> int:
        while True:
            st = self.status()
            action = self.ui.choose_action(st)
            if action is None:
                return 0
            if action not in ALLOWED_ACTIONS:
                continue
            should_continue = self._execute_menu_action(action, st)
            if not should_continue:
                return 0

    def _execute_menu_action(self, action: str, status: dict) -> bool:
        """Execute one user-chosen action. Returns True to return to menu, False to exit."""
        if action == "open":
            return self._handle_open()
        if action == "onboard":
            return self._handle_onboard(status)
        if action == "start":
            return self._handle_start()
        if action == "doctor":
            return self._handle_doctor()
        if action == "update":
            return self._handle_update()
        if action == "license":
            return self._handle_license()
        return True

    def _handle_open(self) -> bool:
        while True:
            rc, output = self.runner.run_cli(self.cli_path, self.box_home, self.user_home, "open")
            if rc == 0:
                return False
            detail = output or "업무 화면을 열지 못했습니다."
            choice = self.ui.show_error(
                "업무 화면 열기 실패",
                f"{detail}\n\n{next_step_for_failure('open')}",
                allow_settings=False,
            )
            if choice == "다시 시도":
                continue
            return choice == "메뉴로"

    def _handle_onboard(self, status: dict) -> bool:
        confirmed = self.ui.confirm(
            "Claude 로그인 · 회사 소개",
            "터미널을 열어 일손 폴더에서 claude /onboard 를 실행할까요?\n"
            "처음이면 화면 안내에 따라 Claude 로그인과 폴더 신뢰를 완료해 주세요.",
            "터미널로 열기",
        )
        if not confirmed:
            return True

        while True:
            claude_bin = resolve_claude_path(self.user_home, self.cli_path) or status.get("claude_path")
            if not claude_bin:
                choice = self.ui.show_error(
                    "Claude 실행 파일 없음",
                    "Claude 실행 파일을 찾지 못했습니다.\n\n"
                    "다음 조치: '문제 해결 · 설치 진단'으로 설치 상태를 확인한 뒤 다시 시도하세요.",
                    allow_settings=False,
                )
                if choice == "다시 시도":
                    continue
                return choice == "메뉴로"

            rc, output = self.ui.open_terminal_onboard(self.box_home, claude_bin)
            if rc == 0:
                choice = self.ui.show_info(
                    "터미널 열림",
                    "터미널에서 Claude 로그인·회사 소개를 열었습니다.\n"
                    "완료 후 메뉴에서 '예약 업무 시작'을 실행하세요.",
                    ["닫기", "메뉴로"],
                    "닫기",
                )
                return choice == "메뉴로"
            detail = output or "터미널을 열지 못했습니다."
            choice = self.ui.show_error(
                "터미널 열기 실패",
                f"{detail}\n\n{next_step_for_failure('onboard')}",
                allow_settings=False,
            )
            if choice == "다시 시도":
                continue
            return choice == "메뉴로"

    def _handle_start(self) -> bool:
        confirmed = self.ui.confirm(
            "예약 업무 시작",
            "예약 업무를 시작할까요?\nClaude 로그인과 회사 소개를 마친 뒤 실행해야 정상 작동합니다.",
            "시작",
        )
        if not confirmed:
            return True

        while True:
            rc, output = self.runner.run_cli(self.cli_path, self.box_home, self.user_home, "start")
            if rc == 0:
                choice = self.ui.show_info(
                    "예약 업무 시작 완료",
                    "예약 업무를 시작했습니다.\n"
                    "이제부터 바탕화면의 '일손' 아이콘을 누르면 바로 업무 화면이 열립니다.",
                    ["닫기", "업무 화면 열기"],
                    "업무 화면 열기",
                )
                if choice == "업무 화면 열기":
                    return self._handle_open()
                return False
            detail = output or "예약 업무를 시작하지 못했습니다."
            choice = self.ui.show_error(
                "예약 업무 시작 실패",
                f"{detail}\n\n{next_step_for_failure('start')}",
                allow_settings=False,
            )
            if choice == "다시 시도":
                continue
            return choice == "메뉴로"

    def _handle_doctor(self) -> bool:
        while True:
            rc, output = self.runner.run_cli(self.cli_path, self.box_home, self.user_home, "doctor")
            kind, title, message = format_doctor_result(rc, output)
            if kind == "ok":
                choice = self.ui.show_info(
                    title,
                    message,
                    ["닫기", "메뉴로"],
                    "메뉴로",
                )
                return choice == "메뉴로"
            if kind == "unrecorded":
                choice = self.ui.show_info(
                    title,
                    message,
                    ["닫기", "메뉴로", "다시 시도"],
                    "메뉴로",
                )
                if choice == "다시 시도":
                    continue
                return choice == "메뉴로"
            choice = self.ui.show_error(
                title,
                message,
                allow_settings=False,
            )
            if choice == "다시 시도":
                continue
            return choice == "메뉴로"

    def _handle_update(self) -> bool:
        confirmed = self.ui.confirm(
            "일손 업데이트",
            "일손을 최신 버전으로 업데이트할까요?\n인터넷 연결이 필요합니다.",
            "업데이트",
        )
        if not confirmed:
            return True

        while True:
            rc, output = self.runner.run_cli(self.cli_path, self.box_home, self.user_home, "update")
            if rc == 0:
                summary = output or "일손 업데이트가 완료되었습니다."
                choice = self.ui.show_info(
                    "업데이트 완료",
                    summary,
                    ["닫기", "메뉴로"],
                    "닫기",
                )
                return choice == "메뉴로"
            detail = output or "업데이트에 실패했습니다."
            choice = self.ui.show_error(
                "업데이트 실패",
                f"{detail}\n\n{next_step_for_failure('update')}",
                allow_settings=False,
            )
            if choice == "다시 시도":
                continue
            return choice == "메뉴로"

    def _handle_license(self) -> bool:
        while True:
            serial = self.ui.prompt_hidden(
                "일손 라이선스 등록",
                "시리얼 번호를 입력하세요.\n입력값은 화면에 표시되지 않으며 안전하게 전달됩니다.",
                ok_label="등록",
            )
            if serial is None:
                return True
            serial_clean = serial.strip()
            serial = ""
            if not serial_clean or any(ord(ch) < 32 or ord(ch) == 127 for ch in serial_clean):
                serial_clean = ""
                choice = self.ui.show_error(
                    "시리얼 입력 확인",
                    "올바른 한 줄 시리얼 번호를 입력해 주세요.\n\n다음 조치: 시리얼 번호를 다시 입력해 주세요.",
                    allow_settings=False,
                )
                if choice == "다시 시도":
                    continue
                return choice == "메뉴로"

            rc, output = self.runner.run_cli(
                self.cli_path,
                self.box_home,
                self.user_home,
                "license",
                stdin_text=serial_clean + "\n",
            )
            # Scrub raw serial reference immediately.
            serial_clean = ""
            if rc == 0:
                summary = output or "라이선스 등록이 완료되었습니다."
                choice = self.ui.show_info(
                    "라이선스 등록 완료",
                    summary,
                    ["닫기", "메뉴로"],
                    "메뉴로",
                )
                return choice == "메뉴로"
            detail = output or "라이선스 등록에 실패했습니다."
            choice = self.ui.show_error(
                "라이선스 등록 실패",
                f"{detail}\n\n{next_step_for_failure('license')}",
                allow_settings=False,
            )
            if choice == "다시 시도":
                continue
            return choice == "메뉴로"


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="일손 macOS 바탕화면 런처")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    for name in ("install", "status", "run"):
        sp = sub.add_parser(name)
        sp.add_argument("--home", default=os.environ.get("ILSON_HOME", str(Path.home() / "ilson")))
        sp.add_argument("--cli", default=str(Path.home() / ".ilson-cli" / "ilson"))
        sp.add_argument("--user-home", default=os.environ.get("HOME", str(Path.home())))
        if name == "install":
            sp.add_argument("--desktop", default=None)
            sp.add_argument("--python", default=None)
            sp.add_argument("--json", action="store_true")
        elif name == "status":
            sp.add_argument("--desktop", default=None)
            sp.add_argument("--json", action="store_true")
        elif name == "run":
            sp.add_argument("--mode", choices=("launch", "settings"), default="launch")
            sp.add_argument("--dry-run", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    box_home = Path(args.home)
    cli_path = Path(args.cli)
    user_home = Path(args.user_home)

    try:
        if args.subcommand == "install":
            desktop = Path(args.desktop) if args.desktop else None
            result = install_launcher(
                box_home=box_home,
                cli_path=cli_path,
                user_home=user_home,
                desktop_dir=desktop,
                python_path=args.python,
            )
            if args.json:
                print(json.dumps(result, ensure_ascii=False))
            else:
                print(f"{result['status']}:{result['message']}")
            return 0

        if args.subcommand == "status":
            desktop = Path(args.desktop) if args.desktop else (user_home / "Desktop")
            app_path = desktop / APP_NAME
            state_meta = _read_state_meta(box_home / "state" / STATE_FILENAME)
            info = {
                "app_path": str(app_path),
                "app_exists": os.path.lexists(app_path),
                "app_managed_unmodified": (
                    app_path.is_dir()
                    and not app_path.is_symlink()
                    and _is_unmodified_managed_bundle(app_path, state_meta)
                ),
                "readiness": inspect_status(box_home, user_home, cli_path),
            }
            if args.json:
                print(json.dumps(info, ensure_ascii=False, indent=2))
            else:
                ready = info["readiness"]["ready_for_direct_open"]
                print(f"바탕화면 아이콘: {'있음' if info['app_exists'] else '없음'} ({app_path})")
                print(f"준비 상태: {'준비 완료 (바로 업무 화면 열기)' if ready else '초기 설정 안내 모드'}")
                print("설정 재진입: Option 키를 누른 채 '일손' 열기 또는 ilson launcher")
            return 0

        if args.subcommand == "run":
            controller = LauncherController(
                box_home=box_home,
                cli_path=cli_path,
                user_home=user_home,
            )
            if args.dry_run or os.environ.get("ILSON_LAUNCHER_DRY_RUN") == "1":
                print(json.dumps(controller.dry_run_plan(args.mode), ensure_ascii=False))
                return 0
            return controller.run(mode=args.mode)
    except LauncherError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())

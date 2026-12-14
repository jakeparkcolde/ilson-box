"""Windows course desktop launcher controller (stdlib only, no tkinter required).

Responsibilities:
- Resolve installed Python (from python-path.txt) and lib/ilson.py by absolute path
  without relying on PATH or batch wrapper shell quoting.
- On first run (or --settings), open the native Windows Forms guide without
  auto-executing register/schedule/learn/update/open actions.
- Once ready, default launch directly runs `ilson open`; if that fails, opens
  the recovery/settings UI with clear Korean next steps and retry.
- Enforce a fixed allowlist of course-edition actions (no `start` scheduler).
- Pipe license serials exclusively via stdin to `license activate --stdin`
  without exposing them in argv, env vars, logs, or plaintext files.
"""
import argparse
import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys

SCHEMA_VERSION = 1
ALLOWED_ACTIONS = (
    'open',
    'open-local',
    'doctor-install',
    'update',
    'license-activate',
    'learn-enable',
)
MAX_SERIAL_BYTES = 513
MAX_ENCODED_CMD_CHARS = 30000
REPARSE_POINT_ATTR = 0x400


class LauncherError(Exception):
    """Structured user-facing error with Korean summary and next step."""

    def __init__(self, code, summary, next_step=''):
        super().__init__(summary)
        self.code = code
        self.summary = summary
        self.next_step = next_step


def _is_posix_system_link(path):
    if sys.platform != 'darwin':
        return False
    text = str(path)
    if text not in ('/var', '/tmp', '/etc'):
        return False
    try:
        return path.is_symlink() and os.readlink(path) in ('/private' + text, 'private' + text)
    except OSError:
        return False


def ensure_safe_path(path, *, must_exist=False, expect_file=False, expect_dir=False, check_parents=True):
    """Reject symlinks and Windows reparse points along managed paths."""
    target = Path(path)
    chain = [target] + list(target.parents) if check_parents else [target]
    for part in chain:
        if _is_posix_system_link(part):
            continue
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise LauncherError(
                'PATH_UNSAFE',
                '설치 경로를 안전하게 확인할 수 없습니다.',
                '설치 진단(doctor --install)을 실행하거나 설치기를 다시 실행해 주세요.',
            ) from exc
        if part.is_symlink() or (getattr(info, 'st_file_attributes', 0) & REPARSE_POINT_ATTR):
            raise LauncherError(
                'PATH_REDIRECTED',
                '보안을 위해 연결(심링크·바로가기) 경로는 실행하지 않습니다.',
                '정상 설치 폴더에서 다시 실행하거나 강사에게 확인해 주세요.',
            )
    if must_exist and not target.exists():
        raise LauncherError(
            'FILE_MISSING',
            '필요한 일손 설치 파일을 찾을 수 없습니다.',
            '설치기를 다시 실행하거나 설치 진단으로 상태를 확인해 주세요.',
        )
    if expect_file and target.exists() and not target.is_file():
        raise LauncherError(
            'NOT_A_FILE',
            '설치 파일 형식이 올바르지 않습니다.',
            '설치기를 다시 실행해 설치 상태를 점검해 주세요.',
        )
    if expect_dir and target.exists() and not target.is_dir():
        raise LauncherError(
            'NOT_A_DIR',
            '설치 폴더 형식이 올바르지 않습니다.',
            '설치기를 다시 실행해 설치 상태를 점검해 주세요.',
        )
    return target


def default_install_root():
    here = Path(__file__).resolve()
    if here.parent.name.lower() == 'launcher':
        return here.parent.parent
    local_app = os.environ.get('LOCALAPPDATA')
    if local_app:
        return Path(local_app) / 'ilson-course'
    return here.parent


def default_state_home():
    override = os.environ.get('ILSON_COURSE_STATE')
    if override:
        return Path(override)
    return Path.home() / '.ilson-course'


def launcher_state_path(state_home=None):
    base = Path(state_home) if state_home is not None else default_state_home()
    return base / 'state' / 'windows-launcher.json'


def read_launcher_state(state_home=None):
    path = launcher_state_path(state_home)
    if not path.exists():
        return {'schema': SCHEMA_VERSION, 'ready': False, 'ready_at': None}
    ensure_safe_path(path, must_exist=True, expect_file=True, check_parents=True)
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError):
        return {'schema': SCHEMA_VERSION, 'ready': False, 'ready_at': None}
    if not isinstance(data, dict):
        return {'schema': SCHEMA_VERSION, 'ready': False, 'ready_at': None}
    return {
        'schema': SCHEMA_VERSION,
        'ready': bool(data.get('ready', False)),
        'ready_at': data.get('ready_at') if isinstance(data.get('ready_at'), str) else None,
    }


def write_launcher_state(ready, state_home=None):
    path = launcher_state_path(state_home)
    ensure_safe_path(path.parent, check_parents=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    ensure_safe_path(path, expect_file=True, check_parents=False)
    payload = {
        'schema': SCHEMA_VERSION,
        'ready': bool(ready),
        'ready_at': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ') if ready else None,
    }
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    tmp = path.parent / ('.windows-launcher-' + str(os.getpid()) + '.tmp')
    ensure_safe_path(tmp, check_parents=False)
    with open(tmp, 'wb') as stream:
        stream.write(raw)
        stream.flush()
    os.replace(tmp, path)
    return payload


def is_license_file_present(state_home=None):
    """Passive local check only: never reads serial contents or touches network."""
    base = Path(state_home) if state_home is not None else default_state_home()
    serial_path = base / 'state' / 'license' / 'serial'
    try:
        if serial_path.is_symlink():
            return False
        info = serial_path.lstat()
        if getattr(info, 'st_file_attributes', 0) & REPARSE_POINT_ATTR:
            return False
        return serial_path.is_file() and info.st_size > 0
    except OSError:
        return False


def resolve_python_exe(install_root):
    root = Path(install_root)
    path_file = root / 'python-path.txt'
    ensure_safe_path(path_file, must_exist=True, expect_file=True, check_parents=True)
    try:
        raw = path_file.read_text(encoding='utf-8-sig')
    except (OSError, UnicodeDecodeError) as exc:
        raise LauncherError(
            'PYTHON_PATH_UNREADABLE',
            '설치된 Python 경로(python-path.txt)를 읽지 못했습니다.',
            '설치기를 다시 실행해 Python 설정을 복구해 주세요.',
        ) from exc
    selected = raw.strip()
    if not selected or any(ch in selected for ch in ('\x00', '\r', '\n')):
        raise LauncherError(
            'PYTHON_PATH_INVALID',
            '저장된 Python 경로 형식이 올바르지 않습니다.',
            '설치기를 다시 실행해 Python 경로를 다시 저장해 주세요.',
        )
    candidate = Path(selected)
    if not candidate.is_absolute():
        raise LauncherError(
            'PYTHON_PATH_RELATIVE',
            '저장된 Python 경로가 절대 경로가 아닙니다.',
            '설치기를 다시 실행해 Python 경로를 복구해 주세요.',
        )
    ensure_safe_path(candidate, must_exist=True, expect_file=True, check_parents=True)
    return candidate


def resolve_ilson_py(install_root):
    root = Path(install_root)
    script = root / 'lib' / 'ilson.py'
    ensure_safe_path(script, must_exist=True, expect_file=True, check_parents=True)
    return script


def resolve_ui_script(install_root):
    root = Path(install_root)
    for candidate in (root / 'launcher' / 'windows_launcher_ui.ps1', Path(__file__).resolve().parent / 'windows_launcher_ui.ps1'):
        if candidate.exists():
            ensure_safe_path(candidate, must_exist=True, expect_file=True, check_parents=True)
            return candidate
    raise LauncherError(
        'UI_SCRIPT_MISSING',
        '런처 화면 구성 파일(windows_launcher_ui.ps1)을 찾을 수 없습니다.',
        '설치기를 다시 실행해 런처 파일을 복구해 주세요.',
    )


def resolve_powershell_exe():
    if os.name == 'nt':
        sysroot = os.environ.get('SystemRoot') or r'C:\Windows'
        candidate = Path(sysroot) / 'System32' / 'WindowsPowerShell' / 'v1.0' / 'powershell.exe'
        if candidate.is_file():
            return str(candidate)
        return 'powershell.exe'
    return os.environ.get('ILSON_TEST_PWSH') or 'pwsh'


def build_action_command(action, install_root):
    """Build exact argv list for an allowlisted action using installed absolute paths."""
    if action not in ALLOWED_ACTIONS:
        raise LauncherError(
            'ACTION_NOT_ALLOWED',
            '허용되지 않은 동작입니다.',
            '화면의 정해진 버튼으로만 실행해 주세요.',
        )
    python_exe = resolve_python_exe(install_root)
    ilson_py = resolve_ilson_py(install_root)
    fixed_args = {
        'open': ['open'],
        'open-local': ['open', '--local'],
        'doctor-install': ['doctor', '--install'],
        'update': ['update'],
        'license-activate': ['license', 'activate', '--stdin'],
        'learn-enable': ['learn', 'enable'],
    }[action]
    return [str(python_exe), '-X', 'utf8', str(ilson_py)] + fixed_args


def _redact_secret(text, secret):
    if not text or not secret:
        return text
    redacted = text.replace(secret, '[REDACTED]')
    stripped = secret.strip()
    if stripped:
        redacted = redacted.replace(stripped, '[REDACTED]')
    return redacted


def _truncate_detail(stdout, stderr, limit=1600):
    parts = [part.strip() for part in (stdout, stderr) if part and part.strip()]
    joined = '\n'.join(parts)
    if len(joined) > limit:
        return joined[:limit] + '\n... (일부 생략)'
    return joined


def _failure_guidance(action, exit_code, detail):
    if action == 'open':
        return (
            '업무 화면을 열지 못했습니다.',
            '인터넷 연결과 기본 브라우저를 확인한 뒤 다시 시도하거나, "로컬 화면 열기" 또는 "설치 진단"을 실행해 주세요.',
        )
    if action == 'open-local':
        return (
            '로컬 화면을 열지 못했습니다.',
            '"설치 진단"으로 설치 상태를 확인한 뒤 다시 시도해 주세요.',
        )
    if action == 'doctor-install':
        return (
            '설치 진단에서 확인이 필요한 항목이 발견되었습니다.',
            '아래 진단 결과를 확인한 뒤 안내에 따라 조치하고 다시 시도해 주세요.',
        )
    if action == 'update':
        if 'PIN_REQUIRED' in detail:
            return (
                '현재 저장된 업데이트 버전 정보가 없습니다.',
                '강사가 안내한 공식 업데이트 기준이 준비되면 다시 실행해 주세요.',
            )
        return (
            '업데이트를 완료하지 못했습니다.',
            '인터넷 연결과 현재 설치 상태를 확인한 뒤 다시 시도하거나 "설치 진단"을 실행해 주세요.',
        )
    if action == 'license-activate':
        if 'SERVER_UNAVAILABLE' in detail:
            return (
                '라이선스 서버에 연결하지 못했습니다.',
                '인터넷 연결을 확인한 뒤 시리얼을 다시 입력해 주세요.',
            )
        if 'INVALID_SERIAL' in detail or 'EXPIRED' in detail:
            return (
                '시리얼을 확인하지 못했습니다.',
                '오타나 공백이 없는지 확인한 뒤 다시 입력해 주세요.',
            )
        return (
            '라이선스 등록을 완료하지 못했습니다.',
            '시리얼과 인터넷 연결을 확인한 뒤 다시 시도해 주세요.',
        )
    if action == 'learn-enable':
        return (
            '학습 기능 켜기를 완료하지 못했습니다.',
            '라이선스 등록 여부를 확인하고, 열린 확인 창에 "확인"을 입력한 뒤 다시 시도해 주세요.',
        )
    return (
        f'요청한 작업을 완료하지 못했습니다 (종료 코드 {exit_code}).',
        '상태를 확인한 뒤 다시 시도해 주세요.',
    )


def _success_summary(action):
    return {
        'open': '업무 화면을 브라우저에서 열었습니다.',
        'open-local': '로컬 업무 화면을 열었습니다.',
        'doctor-install': '설치 진단이 정상으로 확인되었습니다.',
        'update': '도우미 업데이트를 완료했습니다.',
        'license-activate': '라이선스를 등록했습니다.',
        'learn-enable': '학습 기능을 켰습니다.',
    }[action]


def run_action(
    action,
    install_root,
    *,
    state_home=None,
    serial=None,
    confirm_learn=False,
    timeout=120,
    runner=subprocess.run,
):
    """Execute one allowlisted course action safely without shell interpolation."""
    if action not in ALLOWED_ACTIONS:
        return {
            'ok': False,
            'action': action,
            'exit_code': 2,
            'summary': '허용되지 않은 동작입니다.',
            'next_step': '화면의 정해진 버튼으로만 실행해 주세요.',
            'detail': '',
        }

    if action == 'learn-enable' and not confirm_learn:
        return {
            'ok': False,
            'action': action,
            'exit_code': 2,
            'summary': '사용자 동의 확인이 필요합니다.',
            'next_step': '화면에서 안내를 확인하고 동의한 뒤 다시 시도해 주세요.',
            'detail': 'CONFIRM_REQUIRED',
        }

    try:
        cmd = build_action_command(action, install_root)
    except LauncherError as exc:
        return {
            'ok': False,
            'action': action,
            'exit_code': 1,
            'summary': exc.summary,
            'next_step': exc.next_step,
            'detail': exc.code,
        }

    env = dict(os.environ)
    if state_home is not None:
        env['ILSON_COURSE_STATE'] = str(state_home)
    env.setdefault('PYTHONUTF8', '1')

    no_window = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0
    new_console = getattr(subprocess, 'CREATE_NEW_CONSOLE', 0) if os.name == 'nt' else 0

    if action == 'license-activate':
        cleaned = (serial or '').strip()
        if not cleaned:
            return {
                'ok': False,
                'action': action,
                'exit_code': 2,
                'summary': '시리얼이 비어 있습니다.',
                'next_step': '시리얼을 붙여넣은 뒤 다시 시도해 주세요.',
                'detail': '',
            }
        if len(cleaned.encode('utf-8')) > MAX_SERIAL_BYTES or any(ch in cleaned for ch in ('\x00', '\r', '\n')):
            return {
                'ok': False,
                'action': action,
                'exit_code': 2,
                'summary': '시리얼 형식이 올바르지 않습니다.',
                'next_step': '한 줄의 정상 시리얼만 붙여넣은 뒤 다시 시도해 주세요.',
                'detail': '',
            }
        try:
            proc = runner(
                cmd,
                input=cleaned + '\n',
                text=True,
                encoding='utf-8',
                errors='replace',
                capture_output=True,
                env=env,
                shell=False,
                creationflags=no_window,
                timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {
                'ok': False,
                'action': action,
                'exit_code': 1,
                'summary': '라이선스 확인을 실행하지 못했습니다.',
                'next_step': '잠시 뒤 다시 시도하거나 설치 진단을 실행해 주세요.',
                'detail': type(exc).__name__,
            }
        out = _redact_secret(proc.stdout or '', cleaned)
        err = _redact_secret(proc.stderr or '', cleaned)
        detail = _truncate_detail(out, err)
        if proc.returncode == 0:
            return {
                'ok': True,
                'action': action,
                'exit_code': 0,
                'summary': _success_summary(action),
                'next_step': '',
                'detail': detail,
            }
        summary, next_step = _failure_guidance(action, proc.returncode, detail)
        return {
            'ok': False,
            'action': action,
            'exit_code': proc.returncode,
            'summary': summary,
            'next_step': next_step,
            'detail': detail,
        }

    if action == 'learn-enable':
        if not confirm_learn:
            return {
                'ok': False,
                'action': action,
                'exit_code': 2,
                'summary': '사용자 동의 확인이 필요합니다.',
                'next_step': '화면에서 안내를 확인하고 동의한 뒤 다시 시도해 주세요.',
                'detail': 'CONFIRM_REQUIRED',
            }
        if not is_license_file_present(state_home):
            return {
                'ok': False,
                'action': action,
                'exit_code': 1,
                'summary': '학습 기능을 켜려면 먼저 라이선스 등록이 필요합니다.',
                'next_step': '"라이선스 등록 (선택)"에서 시리얼을 등록한 뒤 다시 시도해 주세요.',
                'detail': 'LICENSE_REQUIRED',
            }
        # selflearn.py requires an interactive TTY for human typing of "확인".
        kwargs = {
            'env': env,
            'shell': False,
            'timeout': max(timeout, 300),
        }
        if os.name == 'nt':
            kwargs['creationflags'] = new_console
        else:
            kwargs['capture_output'] = True
            kwargs['text'] = True
            kwargs['encoding'] = 'utf-8'
            kwargs['errors'] = 'replace'
        try:
            proc = runner(cmd, **kwargs)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {
                'ok': False,
                'action': action,
                'exit_code': 1,
                'summary': '학습 기능 확인 창을 실행하지 못했습니다.',
                'next_step': '설치 진단으로 상태를 확인한 뒤 다시 시도해 주세요.',
                'detail': type(exc).__name__,
            }
        detail = _truncate_detail(getattr(proc, 'stdout', '') or '', getattr(proc, 'stderr', '') or '')
        if proc.returncode == 0:
            return {
                'ok': True,
                'action': action,
                'exit_code': 0,
                'summary': _success_summary(action),
                'next_step': '',
                'detail': detail,
            }
        summary, next_step = _failure_guidance(action, proc.returncode, detail)
        return {
            'ok': False,
            'action': action,
            'exit_code': proc.returncode,
            'summary': summary,
            'next_step': next_step,
            'detail': detail,
        }

    # Standard non-interactive course actions: open, open-local, doctor-install, update.
    try:
        proc = runner(
            cmd,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding='utf-8',
            errors='replace',
            capture_output=True,
            env=env,
            shell=False,
            creationflags=no_window,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            'ok': False,
            'action': action,
            'exit_code': 1,
            'summary': _failure_guidance(action, 1, '')[0],
            'next_step': '설치 진단으로 상태를 확인한 뒤 다시 시도해 주세요.',
            'detail': type(exc).__name__,
        }
    detail = _truncate_detail(proc.stdout or '', proc.stderr or '')
    if proc.returncode == 0:
        return {
            'ok': True,
            'action': action,
            'exit_code': 0,
            'summary': _success_summary(action),
            'next_step': '',
            'detail': detail,
        }
    summary, next_step = _failure_guidance(action, proc.returncode, detail)
    return {
        'ok': False,
        'action': action,
        'exit_code': proc.returncode,
        'summary': summary,
        'next_step': next_step,
        'detail': detail,
    }


def compact_ps_script(script_text):
    """Strip leading BOM, full-line comments, and leading indentation for compact -EncodedCommand."""
    text = script_text.lstrip('\ufeff')
    lines = []
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith('#'):
            continue
        lines.append(stripped)
    return '\n'.join(lines)


def encode_ui_script(ui_script):
    """Compact and UTF-16LE base64-encode a PowerShell UI script for -EncodedCommand."""
    try:
        raw_text = Path(ui_script).read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError) as exc:
        raise LauncherError(
            'UI_SCRIPT_UNREADABLE',
            '런처 화면 구성 파일(windows_launcher_ui.ps1)을 읽지 못했습니다.',
            '설치기를 다시 실행해 런처 파일을 복구해 주세요.',
        ) from exc
    script_text = compact_ps_script(raw_text)
    return base64.b64encode(script_text.encode('utf-16le')).decode('ascii')


def build_ui_launch_spec(install_root, *, state_home=None, mode='onboarding', initial_error='', initial_next_step=''):
    """Prepare PowerShell Windows Forms launch command with default host policy."""
    ui_script = resolve_ui_script(install_root)
    encoded = encode_ui_script(ui_script)
    if len(encoded) > MAX_ENCODED_CMD_CHARS:
        raise LauncherError(
            'UI_SCRIPT_TOO_LARGE',
            '런처 화면 스크립트 크기가 허용 범위를 초과했습니다.',
            '설치기를 최신 버전으로 다시 실행해 주세요.',
        )
    ps_exe = resolve_powershell_exe()
    state = read_launcher_state(state_home)
    icon_path = Path(install_root) / 'launcher' / 'ilson.ico'
    try:
        ui_python = str(resolve_python_exe(install_root))
    except LauncherError:
        ui_python = sys.executable
    env = dict(os.environ)
    env['ILSON_LAUNCHER_PY'] = str(Path(__file__).resolve())
    env['ILSON_INSTALL_ROOT'] = str(Path(install_root).resolve())
    env['ILSON_PYTHON_EXE'] = ui_python
    env['ILSON_LAUNCHER_MODE'] = mode
    env['ILSON_LAUNCHER_READY'] = '1' if state['ready'] else '0'
    env['ILSON_LAUNCHER_LICENSE_PRESENT'] = '1' if is_license_file_present(state_home) else '0'
    env['ILSON_LAUNCHER_INIT_ERROR'] = initial_error or ''
    env['ILSON_LAUNCHER_INIT_NEXT'] = initial_next_step or ''
    env['ILSON_LAUNCHER_ICON'] = str(icon_path) if icon_path.is_file() else ''
    if state_home is not None:
        env['ILSON_COURSE_STATE'] = str(state_home)
    cmd = [ps_exe, '-NoProfile', '-STA', '-WindowStyle', 'Hidden', '-EncodedCommand', encoded]
    return cmd, env


def launch_ui(install_root, *, state_home=None, mode='onboarding', initial_error='', initial_next_step='', runner=subprocess.run):
    cmd, env = build_ui_launch_spec(
        install_root,
        state_home=state_home,
        mode=mode,
        initial_error=initial_error,
        initial_next_step=initial_next_step,
    )
    no_window = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0
    proc = runner(
        cmd,
        stdin=subprocess.DEVNULL,
        env=env,
        shell=False,
        creationflags=no_window,
    )
    return proc.returncode


def probe_installation(install_root, state_home=None):
    """Harmless read-only probe for verification without network or side effects."""
    root = Path(install_root)
    info = {
        'schema': SCHEMA_VERSION,
        'install_root': str(root),
        'state_home': str(Path(state_home) if state_home is not None else default_state_home()),
        'allowed_actions': list(ALLOWED_ACTIONS),
        'ready': False,
        'license_file_present': False,
        'python_exe': None,
        'ilson_py': None,
        'ui_script': None,
        'ui_encoded_length': None,
        'errors': [],
    }
    try:
        info['ready'] = read_launcher_state(state_home)['ready']
    except LauncherError as exc:
        info['errors'].append(exc.code)
    info['license_file_present'] = is_license_file_present(state_home)
    try:
        info['python_exe'] = str(resolve_python_exe(root))
    except LauncherError as exc:
        info['errors'].append(exc.code)
    try:
        info['ilson_py'] = str(resolve_ilson_py(root))
    except LauncherError as exc:
        info['errors'].append(exc.code)
    try:
        ui = resolve_ui_script(root)
        info['ui_script'] = str(ui)
        encoded = encode_ui_script(ui)
        info['ui_encoded_length'] = len(encoded)
        if len(encoded) > MAX_ENCODED_CMD_CHARS:
            info['errors'].append('UI_SCRIPT_TOO_LARGE')
    except LauncherError as exc:
        info['errors'].append(exc.code)
    info['ok'] = len(info['errors']) == 0
    return info


def main(argv=None, *, ui_launcher=launch_ui, action_runner=run_action):
    parser = argparse.ArgumentParser(description='일손 Windows 바탕화면 런처')
    parser.add_argument('--install-root', default=None, help='설치 루트 경로 (기본: 로컬 설치 위치)')
    parser.add_argument('--state-home', default=None, help='상태 저장 홈 경로 (격리 시험용)')
    parser.add_argument('--settings', action='store_true', help='바로 열지 않고 설정·안내 창을 엽니다')
    parser.add_argument('--action', choices=ALLOWED_ACTIONS, default=None, help='허용된 고정 동작 1회 실행')
    parser.add_argument('--confirm-learn', action='store_true', help='학습 켜기 사용자 동의 확인 완료')
    parser.add_argument('--set-ready', choices=('true', 'false'), default=None, help='바로 열기 준비 상태 변경')
    parser.add_argument('--probe', action='store_true', help='무해한 읽기 전용 상태 점검 JSON 출력')
    parser.add_argument('--dry-run-action', choices=ALLOWED_ACTIONS, default=None, help='실행 없이 고정 명령 벡터만 출력')
    parser.add_argument('--json', action='store_true', help='JSON 형식으로 결과 출력')
    args = parser.parse_args(argv)

    install_root = Path(args.install_root) if args.install_root else default_install_root()
    state_home = Path(args.state_home) if args.state_home else default_state_home()

    if args.probe:
        report = probe_installation(install_root, state_home)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report['ok'] else 1

    if args.dry_run_action:
        try:
            cmd = build_action_command(args.dry_run_action, install_root)
            payload = {'ok': True, 'action': args.dry_run_action, 'command': cmd}
            print(json.dumps(payload, ensure_ascii=False))
            return 0
        except LauncherError as exc:
            payload = {'ok': False, 'action': args.dry_run_action, 'code': exc.code, 'summary': exc.summary}
            print(json.dumps(payload, ensure_ascii=False))
            return 1

    if args.set_ready is not None:
        try:
            state = write_launcher_state(args.set_ready == 'true', state_home)
            if args.json:
                print(json.dumps({'ok': True, 'ready': state['ready']}, ensure_ascii=False))
            return 0
        except LauncherError as exc:
            if args.json:
                print(json.dumps({'ok': False, 'summary': exc.summary, 'next_step': exc.next_step}, ensure_ascii=False))
            else:
                print(exc.summary, file=sys.stderr)
            return 1

    if args.action is not None:
        serial = None
        if args.action == 'license-activate':
            raw = sys.stdin.buffer.read(MAX_SERIAL_BYTES + 1)
            if len(raw) > MAX_SERIAL_BYTES:
                res = {
                    'ok': False,
                    'action': args.action,
                    'exit_code': 2,
                    'summary': '시리얼 길이가 너무 깁니다.',
                    'next_step': '정상 시리얼만 붙여넣은 뒤 다시 시도해 주세요.',
                    'detail': '',
                }
                print(json.dumps(res, ensure_ascii=False) if args.json else res['summary'])
                return 2
            serial = raw.decode('utf-8', errors='replace')
        res = action_runner(
            args.action,
            install_root,
            state_home=state_home,
            serial=serial,
            confirm_learn=args.confirm_learn,
        )
        if args.json:
            print(json.dumps(res, ensure_ascii=False))
        else:
            print(res['summary'])
            if res.get('next_step'):
                print(res['next_step'])
        return 0 if res['ok'] else (res['exit_code'] or 1)

    # Interactive entry: desktop icon (default) or Start Menu settings (--settings).
    try:
        state = read_launcher_state(state_home)
    except LauncherError as exc:
        state = {'ready': False, 'ready_at': None}
        return ui_launcher(
            install_root,
            state_home=state_home,
            mode='settings',
            initial_error=exc.summary,
            initial_next_step=exc.next_step,
        )

    if args.settings or not state['ready']:
        mode = 'settings' if args.settings else 'onboarding'
        return ui_launcher(install_root, state_home=state_home, mode=mode)

    # Ready state: launch `ilson open` directly without showing the setup window.
    result = action_runner('open', install_root, state_home=state_home)
    if result['ok']:
        return 0

    # Fast-open failed: surface the native UI with clear next steps and retry.
    return ui_launcher(
        install_root,
        state_home=state_home,
        mode='recovery',
        initial_error=result['summary'],
        initial_next_step=result.get('next_step', ''),
    )


if __name__ == '__main__':
    sys.exit(main())

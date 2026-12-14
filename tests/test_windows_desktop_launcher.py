"""Offline tests for the Windows course desktop launcher and install-windows.ps1 integration."""
import base64
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from pwsh_support import assert_install_result, find_pwsh, offline_env, offline_installer_source, run_pwsh

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / 'course/install-windows.ps1'
LAUNCHER_PY = ROOT / 'course/windows_launcher.py'
LAUNCHER_UI = ROOT / 'course/windows_launcher_ui.ps1'
LAUNCHER_INSTALL = ROOT / 'course/windows_launcher_install.ps1'
LAUNCHER_ICO = ROOT / 'course/windows_launcher.ico'
SYNC_TOOL = ROOT / 'tools/sync_windows_launcher.py'


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_scratch(prefix='ilson-win-launcher-'):
    return Path(tempfile.mkdtemp(prefix=prefix)).resolve()


class StaticAndSyncTests(unittest.TestCase):
    def test_installer_is_ascii_synced_and_has_no_execution_policy_bypass(self):
        source = INSTALLER.read_text(encoding='ascii')
        self.assertTrue(source.endswith('Main\n'))
        proc = subprocess.run(
            [sys.executable, '-B', str(SYNC_TOOL), '--check'],
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

        for path in (LAUNCHER_PY, LAUNCHER_UI, LAUNCHER_INSTALL):
            text = path.read_text(encoding='utf-8')
            self.assertNotIn('ExecutionPolicy', text, str(path))
            self.assertNotIn('Set-ExecutionPolicy', text, str(path))
            self.assertNotIn('os.chmod', text, str(path))
            self.assertNotIn('ilson.cmd', text, str(path))

        # UI enforces masked input, stdin BaseStream pipe (PS 5.1 safe), and no scheduled `start`.
        ui_text = LAUNCHER_UI.read_text(encoding='utf-8')
        self.assertIn('UseSystemPasswordChar = $true', ui_text)
        self.assertIn('StandardInput.BaseStream.Write', ui_text)
        self.assertNotIn('StandardInputEncoding', ui_text)
        self.assertNotIn("'start'", ui_text)

        # ICO is a valid 32x32 32-bit Windows ICO matching embedded base64.
        ico_bytes = LAUNCHER_ICO.read_bytes()
        reserved, kind, count = struct.unpack('<HHH', ico_bytes[:6])
        self.assertEqual((reserved, kind, count), (0, 1, 1))
        w, h, _, _, planes, bpp, size, offset = struct.unpack('<BBBBHHII', ico_bytes[6:22])
        self.assertEqual((w, h, planes, bpp, offset), (32, 32, 1, 32, 22))
        self.assertEqual(len(ico_bytes), offset + size)
        match = re.search(r"^\$script:CourseLauncherIco='([A-Za-z0-9+/=]+)'$", source, re.M)
        self.assertIsNotNone(match)
        self.assertEqual(base64.b64decode(match.group(1)), ico_bytes)

    def test_ps1_files_and_compacted_ui_parse_cleanly_and_fit_command_limit(self):
        pwsh = find_pwsh()
        if not pwsh:
            self.skipTest('pwsh required for PS1 AST parse check')
        mod = load_module('win_launcher_size_check', LAUNCHER_PY)
        compacted = mod.compact_ps_script(LAUNCHER_UI.read_text(encoding='utf-8'))
        encoded = base64.b64encode(compacted.encode('utf-16le')).decode('ascii')
        self.assertLess(len(encoded), mod.MAX_ENCODED_CMD_CHARS)

        scratch = make_scratch('ilson-ps-parse-')
        compacted_file = scratch / 'compacted_ui.ps1'
        compacted_file.write_text(compacted, encoding='utf-8')
        checker = scratch / 'parse_check.ps1'
        checker.write_text(r'''
param([string[]]$Paths)
foreach ($p in $Paths) {
    $errs = $null; $toks = $null
    $null = [System.Management.Automation.Language.Parser]::ParseFile($p, [ref]$toks, [ref]$errs)
    if ($errs.Count -gt 0) {
        Write-Error ($p + ': ' + ($errs[0].Message))
        exit 1
    }
    Write-Output ('OK ' + $p)
}
''', encoding='ascii')
        proc = run_pwsh(
            pwsh, checker,
            str(INSTALLER), str(LAUNCHER_INSTALL), str(LAUNCHER_UI), str(compacted_file),
            env=dict(os.environ),
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


class LauncherControllerTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_module('win_launcher_ctrl_test', LAUNCHER_PY)
        self.scratch = make_scratch('ilson-launcher-ctrl-')
        # Include Korean, spaces, and single quotes in paths to verify quoting safety.
        self.root = self.scratch / "한글 경로 '테스트' box" / 'ilson-course'
        self.lib = self.root / 'lib'
        self.launcher_dir = self.root / 'launcher'
        self.state_home = self.scratch / "상태 홈 '격리'"
        self.lib.mkdir(parents=True)
        self.launcher_dir.mkdir(parents=True)
        self.log_file = self.scratch / 'stub-calls.jsonl'
        self.stub_ilson = self.lib / 'ilson.py'
        self.stub_ilson.write_text(r'''
import json, os, sys
from pathlib import Path

log_path = Path(os.environ['ILSON_STUB_LOG'])
stdin_data = ''
if '--stdin' in sys.argv[1:]:
    stdin_data = sys.stdin.read()
entry = {
    'argv': sys.argv[1:],
    'stdin': stdin_data,
    'state_env': os.environ.get('ILSON_COURSE_STATE', ''),
    'has_secret_in_env': any('SYNTH-SECRET' in v for v in os.environ.values()),
}
with log_path.open('a', encoding='utf-8') as f:
    f.write(json.dumps(entry, ensure_ascii=False) + '\n')

fail_action = os.environ.get('ILSON_STUB_FAIL', '')
if fail_action and sys.argv[1:][:1] == [fail_action]:
    if os.environ.get('ILSON_STUB_ECHO_STDIN') == '1' and stdin_data:
        print('echoed: ' + stdin_data.strip(), file=sys.stderr)
    print('stub failed for ' + fail_action, file=sys.stderr)
    sys.exit(int(os.environ.get('ILSON_STUB_EXIT', '1')))
if os.environ.get('ILSON_STUB_ECHO_STDIN') == '1' and stdin_data:
    print('activated with ' + stdin_data.strip())
else:
    print('ok:' + ' '.join(sys.argv[1:]))
''', encoding='utf-8')
        self.py_exe = str(Path(sys.executable).resolve())
        (self.root / 'python-path.txt').write_text(self.py_exe + '\n', encoding='utf-8')
        (self.launcher_dir / 'ilson_launcher.py').write_bytes(LAUNCHER_PY.read_bytes())
        (self.launcher_dir / 'windows_launcher_ui.ps1').write_bytes(LAUNCHER_UI.read_bytes())
        (self.launcher_dir / 'ilson.ico').write_bytes(LAUNCHER_ICO.read_bytes())

    def read_stub_calls(self):
        if not self.log_file.exists():
            return []
        return [json.loads(line) for line in self.log_file.read_text(encoding='utf-8').splitlines() if line]

    def test_first_run_opens_onboarding_without_running_any_action(self):
        ui_calls = []
        action_calls = []

        def fake_ui(root, **kwargs):
            ui_calls.append((Path(root), kwargs))
            return 0

        def fake_action(action, root, **kwargs):
            action_calls.append((action, Path(root), kwargs))
            return {'ok': True, 'action': action, 'exit_code': 0, 'summary': 'ok', 'next_step': '', 'detail': ''}

        rc = self.mod.main(
            ['--install-root', str(self.root), '--state-home', str(self.state_home)],
            ui_launcher=fake_ui,
            action_runner=fake_action,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(action_calls, [])
        self.assertEqual(len(ui_calls), 1)
        self.assertEqual(ui_calls[0][1]['mode'], 'onboarding')
        self.assertFalse(self.mod.launcher_state_path(self.state_home).exists())

    def test_ready_state_runs_open_directly_and_settings_reenters_ui(self):
        self.mod.write_launcher_state(True, self.state_home)
        ui_calls = []

        def fake_ui(root, **kwargs):
            ui_calls.append(kwargs)
            return 0

        with mock.patch.dict(os.environ, {'ILSON_STUB_LOG': str(self.log_file), 'PATH': ''}):
            rc = self.mod.main(
                ['--install-root', str(self.root), '--state-home', str(self.state_home)],
                ui_launcher=fake_ui,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(ui_calls, [])
        calls = self.read_stub_calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['argv'], ['open'])

        # --settings always opens UI even when ready=True, without running open.
        rc_settings = self.mod.main(
            ['--install-root', str(self.root), '--state-home', str(self.state_home), '--settings'],
            ui_launcher=fake_ui,
        )
        self.assertEqual(rc_settings, 0)
        self.assertEqual(len(ui_calls), 1)
        self.assertEqual(ui_calls[0]['mode'], 'settings')
        self.assertEqual(len(self.read_stub_calls()), 1)

    def test_ready_open_failure_opens_recovery_ui(self):
        self.mod.write_launcher_state(True, self.state_home)
        ui_calls = []

        def fake_ui(root, **kwargs):
            ui_calls.append(kwargs)
            return 0

        with mock.patch.dict(os.environ, {'ILSON_STUB_LOG': str(self.log_file), 'ILSON_STUB_FAIL': 'open'}):
            rc = self.mod.main(
                ['--install-root', str(self.root), '--state-home', str(self.state_home)],
                ui_launcher=fake_ui,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(len(ui_calls), 1)
        self.assertEqual(ui_calls[0]['mode'], 'recovery')
        self.assertIn('업무 화면', ui_calls[0]['initial_error'])
        self.assertTrue(ui_calls[0]['initial_next_step'])

    def test_license_serial_uses_stdin_pipe_only_and_never_leaks(self):
        secret = 'SYNTH-SECRET-SERIAL-9999-TEST'
        env = dict(
            os.environ,
            ILSON_STUB_LOG=str(self.log_file),
            ILSON_STUB_ECHO_STDIN='1',
            PATH='',
        )
        proc = subprocess.run(
            [
                sys.executable, '-B', str(self.launcher_dir / 'ilson_launcher.py'),
                '--install-root', str(self.root),
                '--state-home', str(self.state_home),
                '--action', 'license-activate', '--json',
            ],
            input=secret + '\n',
            text=True, encoding='utf-8', capture_output=True, env=env, timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        data = json.loads(proc.stdout)
        self.assertTrue(data['ok'])
        self.assertNotIn(secret, proc.stdout)
        self.assertNotIn(secret, proc.stderr)
        self.assertIn('[REDACTED]', data['detail'])
        calls = self.read_stub_calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['argv'], ['license', 'activate', '--stdin'])
        self.assertEqual(calls[0]['stdin'].strip(), secret)
        self.assertFalse(calls[0]['has_secret_in_env'])

    def test_allowed_actions_only_no_start_and_no_forced_paid_first_run(self):
        self.assertNotIn('start', self.mod.ALLOWED_ACTIONS)
        res_bad = self.mod.run_action('start', self.root, state_home=self.state_home)
        self.assertFalse(res_bad['ok'])
        res_shell = self.mod.run_action('open && whoami', self.root, state_home=self.state_home)
        self.assertFalse(res_shell['ok'])

        # Without any license file, open / open-local / doctor-install / update all work.
        with mock.patch.dict(os.environ, {'ILSON_STUB_LOG': str(self.log_file), 'PATH': ''}):
            for action, expected_argv in (
                ('open', ['open']),
                ('open-local', ['open', '--local']),
                ('doctor-install', ['doctor', '--install']),
                ('update', ['update']),
            ):
                res = self.mod.run_action(action, self.root, state_home=self.state_home)
                self.assertTrue(res['ok'], res)
                self.assertEqual(self.read_stub_calls()[-1]['argv'], expected_argv)

    def test_learn_enable_requires_explicit_confirm_and_license(self):
        with mock.patch.dict(os.environ, {'ILSON_STUB_LOG': str(self.log_file)}):
            r_no_confirm = self.mod.run_action('learn-enable', self.root, state_home=self.state_home, confirm_learn=False)
            self.assertFalse(r_no_confirm['ok'])
            self.assertEqual(r_no_confirm['detail'], 'CONFIRM_REQUIRED')

            r_no_lic = self.mod.run_action('learn-enable', self.root, state_home=self.state_home, confirm_learn=True)
            self.assertFalse(r_no_lic['ok'])
            self.assertEqual(r_no_lic['detail'], 'LICENSE_REQUIRED')
            self.assertEqual(self.read_stub_calls(), [])

            lic_dir = self.state_home / 'state' / 'license'
            lic_dir.mkdir(parents=True)
            (lic_dir / 'serial').write_text('SYNTH-PLACEHOLDER', encoding='utf-8')
            r_ok = self.mod.run_action('learn-enable', self.root, state_home=self.state_home, confirm_learn=True)
            self.assertTrue(r_ok['ok'], r_ok)
            self.assertEqual(self.read_stub_calls()[-1]['argv'], ['learn', 'enable'])

    def test_probe_dry_run_ui_spec_and_symlink_rejection(self):
        # --probe is read-only and harmless.
        buf = io.StringIO()
        with mock.patch('sys.stdout', buf):
            rc = self.mod.main(['--install-root', str(self.root), '--state-home', str(self.state_home), '--probe'])
        self.assertEqual(rc, 0)
        probe = json.loads(buf.getvalue())
        self.assertTrue(probe['ok'])
        self.assertFalse(probe['ready'])
        self.assertFalse(self.state_home.exists())

        # --dry-run-action outputs command vector without executing stub.
        buf2 = io.StringIO()
        with mock.patch('sys.stdout', buf2):
            rc2 = self.mod.main(['--install-root', str(self.root), '--dry-run-action', 'open'])
        self.assertEqual(rc2, 0)
        dry = json.loads(buf2.getvalue())
        self.assertEqual(dry['command'], [self.py_exe, '-X', 'utf8', str(self.stub_ilson), 'open'])
        self.assertEqual(self.read_stub_calls(), [])

        # UI launch spec uses -NoProfile -STA -WindowStyle Hidden -EncodedCommand without ExecutionPolicy.
        cmd, env = self.mod.build_ui_launch_spec(self.root, state_home=self.state_home, mode='onboarding')
        self.assertIn('-NoProfile', cmd)
        self.assertIn('-STA', cmd)
        self.assertIn('-WindowStyle', cmd)
        self.assertIn('Hidden', cmd)
        self.assertIn('-EncodedCommand', cmd)
        self.assertFalse(any('ExecutionPolicy' in part for part in cmd))
        self.assertEqual(env['ILSON_LAUNCHER_MODE'], 'onboarding')

        # Symlink at python-path.txt is refused.
        link_root = self.scratch / 'symlink-root'
        (link_root / 'lib').mkdir(parents=True)
        (link_root / 'lib' / 'ilson.py').write_text('pass\n', encoding='utf-8')
        real_txt = self.scratch / 'real-python-path.txt'
        real_txt.write_text(sys.executable, encoding='utf-8')
        os.symlink(real_txt, link_root / 'python-path.txt')
        res = self.mod.run_action('open', link_root, state_home=self.state_home)
        self.assertFalse(res['ok'])
        self.assertEqual(res['detail'], 'PATH_REDIRECTED')


class PowerShellLauncherInstallTests(unittest.TestCase):
    MOCK_WRITER = r'''
$mockWriter = {
    param($Spec)
    $utf8 = New-Object Text.UTF8Encoding($false)
    [IO.File]::WriteAllText($Spec.Path, ($Spec | ConvertTo-Json -Compress), $utf8)
}
'''

    def _run_embedded_install(self, script_body, home):
        pwsh = find_pwsh()
        if not pwsh:
            self.skipTest('pwsh required for PowerShell launcher tests')
        source = INSTALLER.read_text(encoding='ascii')
        block = source.split('# COURSE_LAUNCHER_BEGIN\n', 1)[1].split('\n# COURSE_LAUNCHER_END', 1)[0]
        runner = home / 'run_launcher_install.ps1'
        runner.write_text(block + '\n' + self.MOCK_WRITER + '\n' + script_body + '\n', encoding='utf-8')
        return run_pwsh(pwsh, runner, env=offline_env(home))

    def test_isolated_install_idempotency_korean_paths_and_pythonw_selection(self):
        home = make_scratch('ilson-ps-launcher-')
        base = home / "사용자 '한글' 폴더"
        install_root = base / 'ilson-course'
        desktop = base / 'Desktop'
        programs = base / 'Start Menu Programs'
        py_dir = base / 'py bin'
        for d in (install_root, desktop, programs, py_dir):
            d.mkdir(parents=True)
        py_exe = py_dir / 'python.exe'
        pyw_exe = py_dir / 'pythonw.exe'
        py_exe.write_text('stub py', encoding='utf-8')
        pyw_exe.write_text('stub pyw', encoding='utf-8')
        (install_root / 'python-path.txt').write_text(str(py_exe), encoding='utf-8')

        body = f'''
$r1 = Install-IlsonWindowsLauncher -InstallRoot "{install_root}" -DesktopDir "{desktop}" -StartMenuProgramsDir "{programs}" -AllowNonWindowsMock -ShortcutWriter $mockWriter
$r2 = Install-IlsonWindowsLauncher -InstallRoot "{install_root}" -DesktopDir "{desktop}" -StartMenuProgramsDir "{programs}" -AllowNonWindowsMock -ShortcutWriter $mockWriter
Write-Output ("R1=" + ($r1 | ConvertTo-Json -Compress -Depth 5))
Write-Output ("R2=" + ($r2 | ConvertTo-Json -Compress -Depth 5))
'''
        proc = self._run_embedded_install(body, home)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        r1 = json.loads(next(l[3:] for l in proc.stdout.splitlines() if l.startswith('R1=')))
        r2 = json.loads(next(l[3:] for l in proc.stdout.splitlines() if l.startswith('R2=')))

        self.assertEqual(r1['Status'], 'Ready')
        self.assertEqual(r1['Shortcuts']['desktop_open'], 'Created')
        self.assertEqual(r1['Shortcuts']['start_open'], 'Created')
        self.assertEqual(r1['Shortcuts']['start_settings'], 'Created')
        # Reinstall is idempotent: zero duplicates and UpToDate.
        self.assertEqual(r2['Shortcuts']['desktop_open'], 'UpToDate')
        self.assertEqual(r2['Shortcuts']['start_open'], 'UpToDate')
        self.assertEqual(r2['Shortcuts']['start_settings'], 'UpToDate')

        # Exactly 1 icon on Desktop ('일손.lnk') and Start Menu ('일손/일손.lnk', '일손/일손 설정.lnk').
        desktop_files = [p.name for p in desktop.iterdir()]
        self.assertEqual(desktop_files, ['일손.lnk'])
        start_files = sorted(p.name for p in (programs / '일손').iterdir())
        self.assertEqual(start_files, ['일손 설정.lnk', '일손.lnk'])

        desk_spec = json.loads((desktop / '일손.lnk').read_text(encoding='utf-8'))
        settings_spec = json.loads((programs / '일손' / '일손 설정.lnk').read_text(encoding='utf-8'))
        self.assertEqual(desk_spec['TargetPath'], str(pyw_exe))
        self.assertEqual(desk_spec['WindowStyle'], 1)
        self.assertIn('ilson_launcher.py', desk_spec['Arguments'])
        self.assertNotIn('--settings', desk_spec['Arguments'])
        self.assertIn('--settings', settings_spec['Arguments'])
        self.assertTrue(desk_spec['IconLocation'].endswith('ilson.ico,0'))

        # Verify installed launcher files match readable sources byte-for-byte.
        self.assertEqual((install_root / 'launcher/ilson_launcher.py').read_bytes(), LAUNCHER_PY.read_bytes())
        self.assertEqual((install_root / 'launcher/windows_launcher_ui.ps1').read_bytes(), LAUNCHER_UI.read_bytes())
        self.assertEqual((install_root / 'launcher/ilson.ico').read_bytes(), LAUNCHER_ICO.read_bytes())

    def test_reinstall_updates_unmodified_shortcut_on_python_change_but_preserves_user_edit(self):
        pwsh = find_pwsh()
        if not pwsh:
            self.skipTest('pwsh required for standalone install script test')
        home = make_scratch('ilson-ps-reinstall-')
        install_root = home / 'ilson-course'
        desktop = home / 'Desktop'
        programs = home / 'Programs'
        py1_dir = home / 'py1'
        py2_dir = home / 'py2'
        for d in (install_root, desktop, programs, py1_dir, py2_dir):
            d.mkdir(parents=True)
        py1 = py1_dir / 'python.exe'
        py2 = py2_dir / 'python.exe'
        py1.write_text('py1', encoding='utf-8')
        py2.write_text('py2', encoding='utf-8')
        (install_root / 'python-path.txt').write_text(str(py1), encoding='utf-8')

        # Dot-source standalone course/windows_launcher_install.ps1 directly (same way Windows lead can isolate-test).
        runner = home / 'standalone.ps1'
        runner.write_text(
            f'. "{LAUNCHER_INSTALL}"\n' + self.MOCK_WRITER + f'''
$r1 = Install-IlsonWindowsLauncher -InstallRoot "{install_root}" -DesktopDir "{desktop}" -StartMenuProgramsDir "{programs}" -AllowNonWindowsMock -ShortcutWriter $mockWriter
Write-Output ("R1=" + ($r1 | ConvertTo-Json -Compress -Depth 5))

# User modifies desktop shortcut -> must be preserved; Start Menu shortcuts stay unmodified -> updated on py2.
$utf8 = New-Object Text.UTF8Encoding($false)
[IO.File]::WriteAllText("{desktop / '일손.lnk'}", "user-edited-lnk", $utf8)
[IO.File]::WriteAllText("{install_root / 'python-path.txt'}", "{py2}", $utf8)

$r2 = Install-IlsonWindowsLauncher -InstallRoot "{install_root}" -DesktopDir "{desktop}" -StartMenuProgramsDir "{programs}" -AllowNonWindowsMock -ShortcutWriter $mockWriter
Write-Output ("R2=" + ($r2 | ConvertTo-Json -Compress -Depth 5))
''',
            encoding='utf-8',
        )
        proc = run_pwsh(pwsh, runner, env=offline_env(home))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        r1 = json.loads(next(l[3:] for l in proc.stdout.splitlines() if l.startswith('R1=')))
        r2 = json.loads(next(l[3:] for l in proc.stdout.splitlines() if l.startswith('R2=')))

        self.assertEqual(r1['Status'], 'Ready')
        self.assertEqual(r2['Status'], 'Preserved')
        self.assertEqual(r2['Shortcuts']['desktop_open'], 'PreservedUserModified')
        self.assertEqual(r2['Shortcuts']['start_open'], 'Updated')
        self.assertEqual(r2['Shortcuts']['start_settings'], 'Updated')
        self.assertEqual((desktop / '일손.lnk').read_text(encoding='utf-8'), 'user-edited-lnk')
        # Without pythonw.exe, target falls back to python.exe with WindowStyle=7 (minimized).
        start_spec = json.loads((programs / '일손' / '일손.lnk').read_text(encoding='utf-8'))
        self.assertEqual(start_spec['TargetPath'], str(py2))
        self.assertEqual(start_spec['WindowStyle'], 7)

    def test_preserves_user_edits_foreign_files_symlinks_and_handles_failure_gracefully(self):
        home = make_scratch('ilson-ps-protect-')
        install_root = home / 'ilson-course'
        desktop = home / 'Desktop'
        programs = home / 'Programs'
        py_dir = home / 'py-only'
        for d in (install_root, desktop, programs, py_dir):
            d.mkdir(parents=True)
        # No pythonw.exe here -> must fall back to python.exe with WindowStyle=7.
        py_exe = py_dir / 'python.exe'
        py_exe.write_text('stub py', encoding='utf-8')
        (install_root / 'python-path.txt').write_text(str(py_exe), encoding='utf-8')

        # Pre-existing user file on Desktop named 일손.lnk and symlink at Programs/일손.
        (desktop / '일손.lnk').write_text('my custom shortcut', encoding='utf-8')
        decoy = home / 'decoy-dir'
        decoy.mkdir()
        os.symlink(decoy, programs / '일손')

        body = f'''
$r1 = Install-IlsonWindowsLauncher -InstallRoot "{install_root}" -DesktopDir "{desktop}" -StartMenuProgramsDir "{programs}" -AllowNonWindowsMock -ShortcutWriter $mockWriter
Write-Output ("R1=" + ($r1 | ConvertTo-Json -Compress -Depth 5))

$failDesktop = "{home / 'DesktopFail'}"
$failPrograms = "{home / 'ProgramsFail'}"
[IO.Directory]::CreateDirectory($failDesktop) | Out-Null
[IO.Directory]::CreateDirectory($failPrograms) | Out-Null
$boom = {{ param($Spec) throw 'COM_UNAVAILABLE' }}
$rFail = Install-IlsonWindowsLauncher -InstallRoot "{install_root}" -DesktopDir $failDesktop -StartMenuProgramsDir $failPrograms -AllowNonWindowsMock -ShortcutWriter $boom
Write-Output ("RFAIL=" + ($rFail | ConvertTo-Json -Compress -Depth 5))

$rDry = Install-IlsonWindowsLauncher -InstallRoot "{home / 'dry-root'}" -DesktopDir "{home / 'dry-desk'}" -StartMenuProgramsDir "{home / 'dry-prog'}" -DryRun -AllowNonWindowsMock -ShortcutWriter $mockWriter
Write-Output ("RDRY=" + ($rDry | ConvertTo-Json -Compress -Depth 5))

$rSkip = Install-IlsonWindowsLauncher -InstallRoot "{home / 'skip-root'}" -DesktopDir "{home / 'skip-desk'}" -StartMenuProgramsDir "{home / 'skip-prog'}"
Write-Output ("RSKIP=" + ($rSkip | ConvertTo-Json -Compress -Depth 5))
'''
        proc = self._run_embedded_install(body, home)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        r1 = json.loads(next(l[3:] for l in proc.stdout.splitlines() if l.startswith('R1=')))
        r_fail = json.loads(next(l[6:] for l in proc.stdout.splitlines() if l.startswith('RFAIL=')))
        r_dry = json.loads(next(l[5:] for l in proc.stdout.splitlines() if l.startswith('RDRY=')))
        r_skip = json.loads(next(l[6:] for l in proc.stdout.splitlines() if l.startswith('RSKIP=')))

        self.assertEqual(r1['Status'], 'Preserved')
        self.assertEqual(r1['Shortcuts']['desktop_open'], 'PreservedUserModified')
        self.assertEqual(r1['Shortcuts']['start_open'], 'PreservedExisting')
        self.assertEqual((desktop / '일손.lnk').read_text(encoding='utf-8'), 'my custom shortcut')
        self.assertTrue((programs / '일손').is_symlink())
        self.assertEqual(list(decoy.iterdir()), [])

        # Shortcut writer error must NOT throw; returns Partial with Korean guidance.
        self.assertEqual(r_fail['Status'], 'Partial')
        self.assertEqual(r_fail['Shortcuts']['desktop_open'], 'Failed')
        self.assertIn('기존 설치는 정상', r_fail['Message'])

        # DryRun and non-Windows default call write nothing.
        self.assertEqual(r_dry['Status'], 'Planned')
        self.assertFalse((home / 'dry-root').exists())
        self.assertEqual(r_skip['Status'], 'SkippedNonWindows')
        self.assertFalse((home / 'skip-root').exists())

    def test_current_process_path_does_not_duplicate_bin_regression(self):
        pwsh = find_pwsh()
        if not pwsh:
            self.skipTest('pwsh required for PATH dedup regression test')
        source = offline_installer_source()
        mocks = r'''
function Get-CimInstance { param($ClassName) if ($ClassName -eq 'Win32_OperatingSystem') { [pscustomobject]@{ BuildNumber='26300'; ProductType=1; Caption='test Windows' } } else { [pscustomobject]@{ SystemType='x64-based PC' } } }
function Get-PSDrive { param($Name) [pscustomobject]@{Free=10GB} }
function Find-Claude { [pscustomobject]@{ Source='/usr/bin/true' } }
function Find-Herdr { '/fake/herdr-app.exe' }
function Get-HerdrCourseVersion { '0.1.15' }
function Get-Command {
    [CmdletBinding()] param([string]$Name)
    if ($Name -eq 'python.exe') { return [pscustomobject]@{Source=$env:ILSON_TEST_PYTHON} }
    return $null
}
function New-TestClient {
    $client = [pscustomobject]@{}
    $client | Add-Member ScriptMethod DownloadData { param($url) return ,([Text.Encoding]::UTF8.GetBytes('fixture')) }
    $client | Add-Member ScriptMethod Dispose { }
    return $client
}
'''
        home = make_scratch('ilson-path-dedup-')
        kit = home / 'kit'
        kit.mkdir()
        obs = home / 'Programs/obsidian/Obsidian.exe'
        obs.parent.mkdir(parents=True)
        obs.write_text('fixture', encoding='utf-8')
        runner = home / 'runner.ps1'
        runner.write_text(source[:-5] + '\n' + mocks + r'''
$script:IlsonInstallerFileMode = $false
$expectedBin = Join-Path (Join-Path $env:LOCALAPPDATA 'ilson-course') 'bin'
# Pre-seed current process Path with trailing slash to test case/slash-insensitive dedup.
$env:Path = $env:Path + ';' + $expectedBin + '\'
Main
Main
$matches = @($env:Path -split ';' | Where-Object { $_.Trim().TrimEnd('\') -ieq $expectedBin.TrimEnd('\') })
Write-Output ('BIN_COUNT=' + $matches.Count)
''', encoding='ascii')
        env = offline_env(home, ILSON_COURSE_DRY_RUN='0', ILSON_TEST_PYTHON=sys.executable)
        proc = run_pwsh(pwsh, runner, '-KitPath', kit, env=env)
        assert_install_result(self, proc, home, file_mode=False)
        self.assertIn('BIN_COUNT=1', proc.stdout, proc.stdout + proc.stderr)


if __name__ == '__main__':
    unittest.main()

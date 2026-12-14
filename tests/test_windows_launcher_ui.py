"""Synthetic offline regression tests for the Windows launcher UI and BOM/responsiveness fixes."""
import base64
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest

from pwsh_support import find_pwsh, offline_env, run_pwsh

ROOT = Path(__file__).resolve().parents[1]
LAUNCHER_PY = ROOT / 'course/windows_launcher.py'
LAUNCHER_UI = ROOT / 'course/windows_launcher_ui.ps1'


def load_launcher_module(name='win_launcher_ui_test'):
    spec = importlib.util.spec_from_file_location(name, LAUNCHER_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_scratch(prefix='ilson-win-ui-'):
    return Path(tempfile.mkdtemp(prefix=prefix)).resolve()


class BomAndEncodingConsistencyTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_launcher_module('win_launcher_bom_test')
        self.scratch = make_scratch('ilson-bom-')
        self.root = self.scratch / 'ilson-course'
        self.lib = self.root / 'lib'
        self.launcher_dir = self.root / 'launcher'
        self.state_home = self.scratch / 'state-home'
        self.lib.mkdir(parents=True)
        self.launcher_dir.mkdir(parents=True)
        (self.lib / 'ilson.py').write_text('print("ok")\n', encoding='utf-8')
        (self.root / 'python-path.txt').write_text(str(Path(sys.executable).resolve()) + '\n', encoding='utf-8')

    def test_compact_ps_script_strips_leading_bom_before_comment_and_code(self):
        with_comment_bom = "\ufeff# comment line\r\n  $ErrorActionPreference = 'Stop'\r\n\r\n  # second\r\n  Write-Output 'ok'\r\n"
        self.assertEqual(
            self.mod.compact_ps_script(with_comment_bom),
            "$ErrorActionPreference = 'Stop'\nWrite-Output 'ok'",
        )
        multi_bom_code = "\ufeff\ufeff$x = 1\n$y = 2\n"
        self.assertEqual(self.mod.compact_ps_script(multi_bom_code), "$x = 1\n$y = 2")

    def test_real_ui_script_encoded_command_has_no_bom_and_matches_probe(self):
        ui_dst = self.launcher_dir / 'windows_launcher_ui.ps1'
        ui_dst.write_bytes(LAUNCHER_UI.read_bytes())

        cmd, _ = self.mod.build_ui_launch_spec(self.root, state_home=self.state_home, mode='onboarding')
        encoded = cmd[cmd.index('-EncodedCommand') + 1]
        decoded = base64.b64decode(encoded).decode('utf-16le')

        self.assertFalse(decoded.startswith('\ufeff'))
        self.assertNotIn('\ufeff', decoded)
        self.assertTrue(decoded.startswith("$ErrorActionPreference = 'Stop'"))
        self.assertLessEqual(len(encoded), self.mod.MAX_ENCODED_CMD_CHARS)

        probe = self.mod.probe_installation(self.root, state_home=self.state_home)
        self.assertTrue(probe['ok'], probe)
        self.assertEqual(probe['ui_encoded_length'], len(encoded))

        # Identical encoded command whether the UI script on disk has UTF-8 BOM or not.
        ui_nobom = ui_dst.read_text(encoding='utf-8-sig')
        ui_dst.write_text(ui_nobom, encoding='utf-8')
        cmd_nobom, _ = self.mod.build_ui_launch_spec(self.root, state_home=self.state_home, mode='onboarding')
        encoded_nobom = cmd_nobom[cmd_nobom.index('-EncodedCommand') + 1]
        probe_nobom = self.mod.probe_installation(self.root, state_home=self.state_home)
        self.assertEqual(encoded, encoded_nobom)
        self.assertEqual(probe_nobom['ui_encoded_length'], len(encoded_nobom))

    def test_oversized_ui_script_rejected_consistently_by_launch_and_probe(self):
        ui_dst = self.launcher_dir / 'windows_launcher_ui.ps1'
        big_line = "$x = '" + ('a' * 12000) + "'\n"
        ui_dst.write_text('\ufeff# oversized\n' + big_line, encoding='utf-8')

        with self.assertRaises(self.mod.LauncherError) as ctx:
            self.mod.build_ui_launch_spec(self.root, state_home=self.state_home)
        self.assertEqual(ctx.exception.code, 'UI_SCRIPT_TOO_LARGE')

        probe = self.mod.probe_installation(self.root, state_home=self.state_home)
        self.assertFalse(probe['ok'])
        self.assertIn('UI_SCRIPT_TOO_LARGE', probe['errors'])
        self.assertGreater(probe['ui_encoded_length'], self.mod.MAX_ENCODED_CMD_CHARS)


class UiStaticSafetyAndCompatTests(unittest.TestCase):
    def test_ui_script_preserves_safety_boundaries_and_responsiveness_guards(self):
        text = LAUNCHER_UI.read_text(encoding='utf-8-sig')

        # Async stdout & stderr with interval WaitForExit and DoEvents pump.
        self.assertIn('$p.StandardOutput.ReadToEndAsync()', text)
        self.assertIn('$p.StandardError.ReadToEndAsync()', text)
        self.assertIn('$p.WaitForExit(50)', text)
        self.assertIn('[Windows.Forms.Application]::DoEvents()', text)
        self.assertIn('$outTask.IsCompleted -and $errTask.IsCompleted', text)

        # Re-entry, duplicate click, and close-while-busy protection + visible progress indicator.
        self.assertIn('if ($script:busy) { return }', text)
        self.assertIn('$form.Add_FormClosing', text)
        self.assertIn('$e.Cancel = $true', text)
        self.assertIn('ProgressBar', text)
        self.assertIn("Marquee", text)
        self.assertIn('$closeAfter = $true', text)
        self.assertIn('if ($closeAfter) { $form.Close() }', text)

        # Forbidden: forced kill / cancellation, auto-consent, policy bypass, PS7-only StandardInputEncoding.
        self.assertNotIn('.Kill(', text)
        self.assertNotIn('Stop-Process', text)
        self.assertNotIn('ExecutionPolicy', text)
        self.assertNotIn('StandardInputEncoding', text)
        self.assertNotIn("'start'", text)

        # Existing flows preserved: masked serial prompt, BaseStream stdin pipe, array clear, consent prompts.
        self.assertIn('UseSystemPasswordChar = $true', text)
        self.assertIn('StandardInput.BaseStream.Write', text)
        self.assertIn('[Array]::Clear($b, 0, $b.Length)', text)
        self.assertIn("Ask-Yes '학습 켜기 확인'", text)
        self.assertIn("Ask-Yes '업데이트 확인'", text)
        self.assertIn("'--confirm-learn'", text)

    def test_encoded_ui_ast_parses_cleanly_in_pwsh(self):
        pwsh = find_pwsh()
        if not pwsh:
            self.skipTest('pwsh required for AST verification')
        mod = load_launcher_module('win_launcher_ast_test')
        scratch = make_scratch('ilson-ui-ast-')
        encoded = mod.encode_ui_script(LAUNCHER_UI)
        decoded = base64.b64decode(encoded).decode('utf-16le')
        decoded_file = scratch / 'decoded_ui.ps1'
        decoded_file.write_text(decoded, encoding='utf-8')

        checker = scratch / 'check_ast.ps1'
        checker.write_text(r'''
param([string]$Path)
$errs = $null; $toks = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Path, [ref]$toks, [ref]$errs)
if ($errs.Count -gt 0) {
    Write-Error ($errs[0].Message)
    exit 1
}
$funcs = @($ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $true) | ForEach-Object { $_.Name })
Write-Output ('FUNCS=' + ($funcs -join ','))
''', encoding='ascii')
        proc = run_pwsh(pwsh, checker, str(decoded_file), env=dict(os.environ))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        funcs_line = next(l for l in proc.stdout.splitlines() if l.startswith('FUNCS='))
        for required_fn in ('Quote-Arg', 'Pump-Ui', 'Invoke-Helper', 'Set-Busy', 'Run-Act'):
            self.assertIn(required_fn, funcs_line)


class InvokeHelperAsyncRuntimeTests(unittest.TestCase):
    def _build_harness(self, scratch):
        stub_launcher = scratch / 'stub_launcher.py'
        stub_launcher.write_text(r'''
import json, os, sys, time

args = sys.argv[1:]
mode = args[-1] if args else ''
if mode == 'slow-heavy':
    # Write > 80KB to stderr and chunked stdout while sleeping to test non-deadlocking async pump.
    sys.stderr.write(('E' * 4096 + '\n') * 22)
    sys.stderr.flush()
    time.sleep(0.35)
    print(json.dumps({'ok': True, 'exit_code': 0, 'summary': '진단 완료', 'next_step': '', 'detail': 'large-ok'}, ensure_ascii=False))
    sys.exit(0)
if mode == 'secret-pipe':
    secret = sys.stdin.read().strip()
    in_argv = any(secret and secret in a for a in args)
    in_env = any(secret and secret in v for v in os.environ.values())
    print(json.dumps({
        'ok': (secret == 'SYNTH-UI-SERIAL-4242' and not in_argv and not in_env),
        'exit_code': 0,
        'summary': '라이선스 확인됨',
        'next_step': '',
        'detail': 'stdin_len=' + str(len(secret)),
    }, ensure_ascii=False))
    sys.exit(0)
if mode == 'plain-fail':
    time.sleep(0.15)
    sys.stderr.write('plain stderr detail\n')
    sys.exit(3)
print(json.dumps({'ok': True, 'exit_code': 0, 'summary': 'ok', 'next_step': '', 'detail': ''}))
''', encoding='utf-8')
        return stub_launcher

    def test_invoke_helper_pumps_ui_events_without_deadlock_and_pipes_secret(self):
        pwsh = find_pwsh()
        if not pwsh:
            self.skipTest('pwsh required for Invoke-Helper runtime test')
        scratch = make_scratch('ilson-invoke-helper-')
        stub_launcher = self._build_harness(scratch)
        runner = scratch / 'test_invoke_helper.ps1'
        runner.write_text(
            f'''
$ErrorActionPreference = 'Stop'
$errs = $null; $toks = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile("{LAUNCHER_UI}", [ref]$toks, [ref]$errs)
if ($errs.Count -gt 0) {{ throw $errs[0].Message }}
foreach ($fnName in @('Quote-Arg', 'Fail', 'Invoke-Helper')) {{
    $fnAst = $ast.Find({{ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq $fnName }}, $true)
    if ($null -eq $fnAst) {{ throw ("Missing function: " + $fnName) }}
    . ([scriptblock]::Create($fnAst.Extent.Text))
}}

$utf8 = New-Object Text.UTF8Encoding($false)
$pyExe = "{Path(sys.executable).resolve()}"
$launcherPy = "{stub_launcher}"
$installRoot = "{scratch}"
$script:pumpCount = 0
function Pump-Ui {{ $script:pumpCount++ }}

$script:pumpCount = 0
$rSlow = Invoke-Helper @('slow-heavy')
$slowPumps = $script:pumpCount

$script:pumpCount = 0
$rSec = Invoke-Helper @('secret-pipe') 'SYNTH-UI-SERIAL-4242'

$script:pumpCount = 0
$rFail = Invoke-Helper @('plain-fail')
$failPumps = $script:pumpCount

$out = [pscustomobject]@{{
    slow = $rSlow
    slow_pumps = $slowPumps
    sec = $rSec
    fail = $rFail
    fail_pumps = $failPumps
}}
Write-Output ('RESULT=' + ($out | ConvertTo-Json -Compress -Depth 5))
''',
            encoding='utf-8',
        )
        proc = run_pwsh(pwsh, runner, env=offline_env(scratch))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        line = next(l[7:] for l in proc.stdout.splitlines() if l.startswith('RESULT='))
        data = json.loads(line)

        self.assertTrue(data['slow']['ok'], data['slow'])
        self.assertEqual(data['slow']['detail'], 'large-ok')
        self.assertGreaterEqual(data['slow_pumps'], 3, data)

        self.assertTrue(data['sec']['ok'], data['sec'])
        self.assertNotIn('SYNTH-UI-SERIAL-4242', line)

        self.assertFalse(data['fail']['ok'], data['fail'])
        self.assertEqual(data['fail']['exit_code'], 3)
        self.assertIn('plain stderr detail', data['fail']['detail'])
        self.assertGreaterEqual(data['fail_pumps'], 1, data)


class LearnInvocationUnchangedTests(unittest.TestCase):
    def test_learn_enable_python_invocation_remains_unchanged(self):
        mod = load_launcher_module('win_launcher_learn_test')
        scratch = make_scratch('ilson-learn-check-')
        root = scratch / 'ilson-course'
        (root / 'lib').mkdir(parents=True)
        (root / 'lib' / 'ilson.py').write_text('pass\n', encoding='utf-8')
        (root / 'python-path.txt').write_text(str(Path(sys.executable).resolve()) + '\n', encoding='utf-8')
        state_home = scratch / 'state-home'
        (state_home / 'state' / 'license').mkdir(parents=True)
        (state_home / 'state' / 'license' / 'serial').write_text('SYNTH-LIC', encoding='utf-8')

        captured = {}

        def fake_runner(cmd, **kwargs):
            captured['cmd'] = cmd
            captured['kwargs'] = kwargs
            return type('Proc', (), {'returncode': 0, 'stdout': 'ok', 'stderr': ''})()

        res = mod.run_action('learn-enable', root, state_home=state_home, confirm_learn=True, runner=fake_runner)
        self.assertTrue(res['ok'], res)
        self.assertEqual(captured['cmd'][-2:], ['learn', 'enable'])
        self.assertNotIn('stdin', captured['kwargs'])


if __name__ == '__main__':
    unittest.main()

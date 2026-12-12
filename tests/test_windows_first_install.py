"""Offline first-install stages. Run directly with Python; ILSON_TEST_PWSH selects the host."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


INSTALLER = Path(__file__).resolve().parents[1] / 'course/install-windows.ps1'
SHELL = os.environ.get('ILSON_TEST_PWSH') or shutil.which(
    'powershell.exe' if os.name == 'nt' else 'pwsh')
SOURCE = INSTALLER.read_text(encoding='ascii').split('function Main {', 1)[1]


def stage(start, end):
    return SOURCE[SOURCE.index(start):SOURCE.index(end)]


CLAUDE = stage("Start-IlsonStep 'tools.claude'", "Start-IlsonStep 'apps.herdr'")
# Substitute registry reads only. The fixture never reads or changes a user's PATH.
CLAUDE = CLAUDE.replace("[Environment]::GetEnvironmentVariable('Path','Machine')",
                        '$env:FIXTURE_MACHINE_PATH').replace(
    "[Environment]::GetEnvironmentVariable('Path','User')", '$env:FIXTURE_USER_PATH')
OBSIDIAN = stage('$obsUrl =', "Start-IlsonStep 'kit.prepare'")

COMMON = r"""
$ErrorActionPreference = 'Stop'
$DryRun = $false
$statuses = @{}
function K($text) { $text }
function Start-IlsonStep($step) { $script:DiagActive = $step }
function Stop-IlsonStep($step, $result, $reason, $required, $code) {
    $script:DiagActive = $null
    Write-Output ("event=$step,$result,$reason,$code")
}
"""

CLAUDE_FIXTURE = r"""
$script:DiagUtf8 = [Text.Encoding]::UTF8
$env:Path = 'course-session'
$env:FIXTURE_MACHINE_PATH = 'machine-tools'
$env:FIXTURE_USER_PATH = 'MACHINE-TOOLS;user-tools'
function Get-IlsonDownload {
    $source = @'
$env:Path += ';vendor-session'
'@ + [Environment]::NewLine + $env:FIXTURE_END
    return ,([Text.Encoding]::UTF8.GetBytes($source))
}
function Find-Claude {
    if (($env:Path -split ';') -contains $env:FIXTURE_LOCATION) {
        return [pscustomobject]@{ Source='fixture-cli' }
    }
}
function Invoke-IlsonCourseNative($exe, $arguments) {
    if ($exe -ne 'fixture-cli' -or ($arguments -join ' ') -ne '--version') { throw 'bad probe' }
    if ($env:FIXTURE_PROBE -eq 'throw') { throw 'fixture probe detail' }
    return [pscustomobject]@{ ExitCode=[int]$env:FIXTURE_PROBE; Output=@('fixture version') }
}
"""

OBSIDIAN_FIXTURE = r"""
function Get-IlsonDownload { }
function Get-Process { }
function Get-FileHash { [pscustomobject]@{ Hash='B0F60C75A12F96D54CB16B9FC32919966F2EBF029D9AF75D67A19BA6555E1DA0' } }
function Get-AuthenticodeSignature { [pscustomobject]@{ Status='Valid' } }
function Start-Process {
    if ($env:FIXTURE_EXE) {
        $exe = Join-Path $env:LOCALAPPDATA $env:FIXTURE_EXE
        [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($exe)) | Out-Null
        [IO.File]::WriteAllText($exe, 'fixture')
    }
    return [pscustomobject]@{ ExitCode=[int]$env:FIXTURE_EXIT }
}
"""


@unittest.skipUnless(SHELL, 'Windows PowerShell 5.1 or pwsh required')
class FirstInstallTests(unittest.TestCase):
    def run_stage(self, body, **values):
        # Keep the isolated files for inspection, including on the Windows test device.
        root = Path(tempfile.mkdtemp(prefix='ilson-first-install-')).resolve()
        script = root / 'fixture.ps1'
        script.write_text(COMMON + '\nfunction Run-Stage {\n' + body +
                          "\n}\nRun-Stage\nWrite-Output 'next-stage'\n", encoding='ascii')
        env = {key: os.environ[key] for key in
               ('SystemRoot', 'WINDIR', 'ComSpec', 'PATHEXT', 'OS', 'LANG', 'DOTNET_EnableDiagnostics')
               if key in os.environ}
        env.update(dict.fromkeys(('HOME', 'USERPROFILE', 'LOCALAPPDATA', 'APPDATA', 'TEMP',
                                  'TMP', 'TMPDIR', 'XDG_CACHE_HOME', 'XDG_CONFIG_HOME',
                                  'XDG_DATA_HOME', 'XDG_STATE_HOME'), str(root)))
        env.update(ProgramFiles=str(root / 'Program Files'), FIXTURE_SCRIPT=str(script),
                   PATH=os.defpath, POWERSHELL_TELEMETRY_OPTOUT='1', POWERSHELL_UPDATECHECK='Off',
                   ILSON_NO_TELEMETRY='1', **values)
        proc = subprocess.run(
            [SHELL, '-NoLogo', '-NoProfile', '-NonInteractive', '-Command',
             '& ([ScriptBlock]::Create([IO.File]::ReadAllText($env:FIXTURE_SCRIPT)))'],
            env=env, cwd=root, stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
        lines = proc.stdout.decode('ascii', errors='replace').splitlines()
        self.assertEqual(proc.returncode, 0, lines)
        self.assertIn('next-stage', lines)
        return lines

    def claude(self, ending, location, probe=0):
        return self.run_stage(CLAUDE_FIXTURE + CLAUDE + '\nWrite-Output ("path=" + $env:Path)\n',
                              FIXTURE_END=ending, FIXTURE_LOCATION=location, FIXTURE_PROBE=str(probe))

    def test_vendor_exit_zero_returns_to_course_and_finds_persisted_cli(self):
        lines = self.claude('exit 0', 'user-tools')
        self.assertIn('event=tools.claude.execute,ok,OK,0', lines)
        self.assertTrue(any(line.startswith('event=tools.claude,ok,') for line in lines))

    def test_vendor_exit_failure_is_recorded_and_other_stages_can_continue(self):
        lines = self.claude('exit 7', 'user-tools')
        self.assertIn('event=tools.claude.execute,failed,EXECUTE_FAILED,7', lines)
        self.assertIn('event=tools.claude,failed,EXECUTE_FAILED,', lines)

    def test_vendor_exception_stays_an_execution_failure(self):
        lines = self.claude("throw 'VERIFY_FAILED'", 'user-tools')
        self.assertIn('event=tools.claude.execute,failed,EXECUTE_FAILED,', lines)
        self.assertIn('event=tools.claude,failed,EXECUTE_FAILED,', lines)

    def test_refresh_keeps_process_only_paths_and_adds_persisted_paths_once(self):
        lines = self.claude('return', 'vendor-session')
        self.assertIn('path=course-session;vendor-session;machine-tools;user-tools', lines)
        self.assertTrue(any(line.startswith('event=tools.claude,ok,') for line in lines))

    def test_newly_discovered_cli_must_pass_the_version_probe(self):
        lines = self.claude('return', 'user-tools', probe=8)
        self.assertIn('event=tools.claude.execute,ok,OK,0', lines)
        self.assertIn('event=tools.claude,failed,VERIFY_FAILED,', lines)

    def test_existing_cli_must_pass_the_version_probe(self):
        lines = self.claude('return', 'course-session', probe=8)
        self.assertIn('event=tools.claude,failed,VERIFY_FAILED,', lines)
        self.assertFalse(any(line.startswith('event=tools.claude.execute,') for line in lines))

    def test_cli_probe_exception_is_suppressed_and_recorded_as_verification_failure(self):
        for location in ('course-session', 'user-tools'):
            with self.subTest(location=location):
                lines = self.claude('return', location, probe='throw')
                self.assertIn('event=tools.claude,failed,VERIFY_FAILED,', lines)
                self.assertIn('Claude: DETAIL_SUPPRESSED', lines)
                self.assertNotIn('fixture probe detail', '\n'.join(lines))

    def test_cli_missing_after_vendor_success_is_a_verification_failure(self):
        lines = self.claude('return', 'missing')
        self.assertIn('event=tools.claude.execute,ok,OK,0', lines)
        self.assertIn('event=tools.claude,failed,VERIFY_FAILED,', lines)

    def obsidian(self, relative=None, exit_code=0):
        return self.run_stage(OBSIDIAN_FIXTURE + OBSIDIAN,
                              FIXTURE_EXE=relative or '', FIXTURE_EXIT=str(exit_code))

    def test_fresh_obsidian_accepts_each_existing_install_location(self):
        for path in ('Programs/obsidian/Obsidian.exe', 'Obsidian/Obsidian.exe',
                     'Program Files/Obsidian/Obsidian.exe'):
            with self.subTest(path=path):
                lines = self.obsidian(path)
                self.assertIn('event=tools.vendor.execute,ok,OK,0', lines)
                self.assertTrue(any(line.startswith('event=apps.obsidian,ok,') for line in lines), lines)

    def test_obsidian_requires_both_native_success_and_an_installed_file(self):
        for path, code in ((None, 0), ('Programs/obsidian/Obsidian.exe', 7)):
            with self.subTest(path=path, code=code):
                self.assertIn('event=apps.obsidian,failed,VERIFY_FAILED,', self.obsidian(path, code))


if __name__ == '__main__':
    unittest.main()

"""Exercise the Mac installer's PATH stage and the first command in a fresh zsh."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
HOME_LINE = 'export PATH="$HOME/.local/bin:$PATH"'
PROBE = """
case ${commands[claude]-} in
    "$HOME/.local/bin/claude"|'') ;;
    *) print -u2 'unexpected host claude'; exit 126 ;;
esac
command claude first-launch-fixture
"""


@unittest.skipUnless(sys.platform == "darwin", "Mac install requires macOS")
class MacFirstLaunchTests(unittest.TestCase):
    def setUp(self):
        # Keep each synthetic home when collecting an install incident report.
        evidence = os.environ.get("ILSON_TEST_ARTIFACT_DIR")
        if evidence:
            self.home = Path(tempfile.mkdtemp(prefix="first-launch-", dir=evidence))
        else:
            temp = tempfile.TemporaryDirectory(prefix="first-launch-")
            self.addCleanup(temp.cleanup)
            self.home = Path(temp.name)
        self.bin = self.home / ".local/bin"
        self.bin.mkdir(parents=True)
        self.env = {
            "HOME": str(self.home), "ZDOTDIR": str(self.home), "SHELL": "/bin/zsh",
            "PATH": SYSTEM_PATH, "TMPDIR": str(self.home),
            "ILSON_NO_TELEMETRY": "1", "PYTHONDONTWRITEBYTECODE": "1",
        }
        # Run the shipped persistence stage with its real default BIN_DIR. Skip
        # the downloader, app setup, and CLI replacement outside this stage.
        source = (ROOT / "install.sh").read_text()
        _, start = source.split("\ndiag_step_start path.persist\n", 1)
        stage, _ = start.split("\ndiag_skip verify.current ", 1)
        _, start = source.split("\ndiag_quote() {", 1)
        quote_body, _ = start.split("\n}", 1)
        bin_setting = next(line for line in source.splitlines() if line.startswith("BIN_DIR="))
        self.stage = self.home / "install-path.sh"
        self.stage.write_text("\n".join((
            "emulate -R sh", "set -eu", "say() { :; }", "ok() { :; }",
            'diag_step_end() { printf "%s\\n" "$3"; }',
            "diag_quote() {" + quote_body + "\n}", bin_setting, stage,
        )))

    def install_path(self):
        result = subprocess.run(
            ["/bin/zsh", "-df", str(self.stage)], cwd=self.home, env=self.env,
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        # install.sh persists PATH before ilson setup installs or reuses Claude.
        claude = self.bin / "claude"
        if not claude.exists():
            claude.symlink_to("/bin/echo")
        return result

    def launch(self, flags="-lc", probe=PROBE):
        return subprocess.run(
            ["/bin/zsh", flags, probe], cwd=self.home, env=self.env,
            capture_output=True, text=True, timeout=10,
        )

    def assert_login_works(self):
        result = self.launch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "first-launch-fixture")

    def test_default_first_login_and_repeat(self):
        self.install_path()
        self.assert_login_works()
        profiles = [self.home / name for name in (".zprofile", ".zshrc")]
        first = [profile.read_bytes() for profile in profiles]
        self.install_path()
        self.assert_login_works()
        self.assertEqual([profile.read_bytes() for profile in profiles], first)
        self.assertFalse((self.home / ".zshenv").exists())
        # Herdr core's minimal environment, without login startup files.
        plain = self.launch("-c")
        self.assertEqual(plain.returncode, 127)
        self.assertIn("command not found: claude", plain.stderr)

    def test_earlier_registration_overwritten_by_user_path(self):
        profile = self.home / ".zprofile"
        original = "# previous registration\n" + HOME_LINE + '\nexport PATH="/usr/bin:/bin"\n'
        profile.write_text(original)
        self.install_path()
        self.assert_login_works()
        first = profile.read_bytes()
        self.assertTrue(first.startswith(original.encode()))
        self.install_path()
        self.assert_login_works()
        self.assertEqual(profile.read_bytes(), first)
        self.assertFalse((self.home / ".zshenv").exists())

    def test_literal_reset_with_inline_comment_and_quoted_hash(self):
        profile = self.home / ".zprofile"
        original = HOME_LINE + '\nexport PATH="/usr/bin:/bin:/tmp/local # tools"  # local tools\n'
        profile.write_text(original)
        self.install_path()
        self.assert_login_works()
        result = self.launch(probe='print -r -- "$PATH"')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('/tmp/local # tools', result.stdout)
        first = profile.read_bytes()
        self.assertTrue(first.startswith(original.encode()))
        self.install_path()
        self.assert_login_works()
        self.assertEqual(profile.read_bytes(), first)

    def test_literal_reset_with_inline_comment(self):
        profile = self.home / ".zprofile"
        original = HOME_LINE + '\nexport PATH="/usr/bin:/bin"  # local tools\n'
        profile.write_text(original)
        self.install_path()
        self.assert_login_works()
        first = profile.read_bytes()
        self.assertTrue(first.startswith(original.encode()))
        self.install_path()
        self.assert_login_works()
        self.assertEqual(profile.read_bytes(), first)

    def test_later_path_extension_preserves_working_profile(self):
        profile = self.home / ".zprofile"
        original = HOME_LINE + '\nexport PATH="$HOME/student-tools:${PATH}"\n'
        profile.write_text(original)
        self.install_path()
        self.assert_login_works()
        self.assertEqual(profile.read_text(), original)

    def test_conditional_reset_restores_only_when_needed(self):
        profile = self.home / ".zprofile"
        profile.write_text(HOME_LINE + "\n" + """if [[ -n ${STUDENT_SESSION:-} ]]; then
    PATH=/usr/bin:/bin
fi
""")
        self.install_path()
        # Exercise both branches of the same installed profile. Count the
        # directory as well as running the fixture to catch duplicate entries.
        check = PROBE + '\nfor dir in "${path[@]}"; do [[ $dir != "$HOME/.local/bin" ]] || print present; done'
        for session in ("", "course"):
            with self.subTest(session=session):
                self.env["STUDENT_SESSION"] = session
                result = self.launch(probe=check)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines(), ["first-launch-fixture", "present"])

    def test_linked_user_profile_is_preserved(self):
        target = self.home / "student-profile"
        original = HOME_LINE + "\nPATH='/usr/bin:/bin'\n"
        target.write_text(original)
        profile = self.home / ".zprofile"
        profile.symlink_to(target)
        result = self.install_path()
        self.assertTrue(profile.is_symlink())
        self.assertEqual(target.read_text(), original)
        self.assertIn("PATH_MANUAL", result.stdout)


if __name__ == "__main__":
    unittest.main()

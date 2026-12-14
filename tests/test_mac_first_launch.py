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
for cmd in ilson claude; do
    case ${commands[$cmd]-} in
        "$HOME/.local/bin/$cmd"|'') ;;
        *) print -u2 "unexpected host $cmd"; exit 126 ;;
    esac
done
command ilson first-launch-ilson
command claude first-launch-claude
"""
EXPECTED_OUTPUT = ["first-launch-ilson", "first-launch-claude"]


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

    def install_path(self, env=None, home=None):
        run_env = self.env if env is None else env
        run_home = self.home if home is None else home
        run_bin = run_home / ".local/bin"
        run_bin.mkdir(parents=True, exist_ok=True)
        result = subprocess.run(
            ["/bin/zsh", "-df", str(self.stage)], cwd=run_home, env=run_env,
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        # install.sh links ilson before path.persist and ilson setup installs or reuses Claude.
        for name in ("ilson", "claude"):
            cmd = run_bin / name
            if not cmd.exists():
                cmd.symlink_to("/bin/echo")
        return result

    def launch(self, flags="-lc", probe=PROBE, env=None, home=None):
        run_env = self.env if env is None else env
        run_home = self.home if home is None else home
        return subprocess.run(
            ["/bin/zsh", flags, probe], cwd=run_home, env=run_env,
            capture_output=True, text=True, timeout=10,
        )

    def assert_login_works(self, env=None, home=None):
        result = self.launch("-lc", env=env, home=home)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), EXPECTED_OUTPUT)

    def assert_all_zsh_modes_work(self, env=None, home=None):
        for flags in ("-c", "-lc", "-ic", "-lic"):
            with self.subTest(flags=flags):
                result = self.launch(flags, env=env, home=home)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines(), EXPECTED_OUTPUT)

    def test_default_first_login_and_repeat(self):
        self.install_path()
        self.assert_all_zsh_modes_work()
        profiles = [self.home / name for name in (".zprofile", ".zshrc", ".zshenv")]
        first = [profile.read_bytes() for profile in profiles]
        self.install_path()
        self.assert_all_zsh_modes_work()
        self.assertEqual([profile.read_bytes() for profile in profiles], first)
        # Non-interactive non-login zsh (Herdr hc exec minimal environment) must not duplicate BIN_DIR.
        count_probe = 'for dir in "${path[@]}"; do [[ $dir != "$HOME/.local/bin" ]] || print present; done'
        for flags in ("-c", "-lc", "-ic"):
            with self.subTest(count_flags=flags):
                res = self.launch(flags, probe=count_probe)
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(res.stdout.splitlines(), ["present"])

    def test_earlier_registration_overwritten_by_user_path(self):
        profile = self.home / ".zprofile"
        original = "# previous registration\n" + HOME_LINE + '\nexport PATH="/usr/bin:/bin"\n'
        profile.write_text(original)
        self.install_path()
        self.assert_login_works()
        plain = self.launch("-c")
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertEqual(plain.stdout.splitlines(), EXPECTED_OUTPUT)
        first = profile.read_bytes()
        first_zshenv = (self.home / ".zshenv").read_bytes()
        self.assertTrue(first.startswith(original.encode()))
        self.install_path()
        self.assert_login_works()
        self.assertEqual(profile.read_bytes(), first)
        self.assertEqual((self.home / ".zshenv").read_bytes(), first_zshenv)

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
        # directory as well as running the fixtures to catch duplicate entries.
        check = PROBE + '\nfor dir in "${path[@]}"; do [[ $dir != "$HOME/.local/bin" ]] || print present; done'
        for session in ("", "course"):
            with self.subTest(session=session):
                self.env["STUDENT_SESSION"] = session
                result = self.launch(probe=check)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines(), EXPECTED_OUTPUT + ["present"])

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

    def test_existing_zshenv_content_and_path_priority_are_preserved(self):
        priority_bin = self.home / "priority-bin"
        priority_bin.mkdir()
        (priority_bin / "priority-tool").symlink_to("/bin/echo")
        (self.bin / "priority-tool").symlink_to("/usr/bin/false")
        zshenv = self.home / ".zshenv"
        original = 'export USER_ZSHENV_MARKER=kept\nexport PATH="$HOME/priority-bin:$PATH"\nsetopt nounset errexit\n'
        zshenv.write_text(original)
        self.install_path()
        first = zshenv.read_bytes()
        self.assertTrue(first.startswith(original.encode()))
        self.install_path()
        self.assertEqual(zshenv.read_bytes(), first)
        probe = PROBE + '\nprint -r -- "$USER_ZSHENV_MARKER"\ncommand priority-tool priority-won'
        res = self.launch("-c", probe=probe)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.splitlines(), EXPECTED_OUTPUT + ["kept", "priority-won"])
        # Login and interactive shells must remain quiet and succeed under nounset/errexit.
        self.assert_all_zsh_modes_work()
        # Caller-provided PATH priority must also beat ~/.local/bin in zsh -c.
        caller_bin = self.home / "caller-bin"
        caller_bin.mkdir()
        (caller_bin / "caller-tool").symlink_to("/bin/echo")
        (self.bin / "caller-tool").symlink_to("/usr/bin/false")
        caller_env = dict(self.env, PATH=f"{caller_bin}:{SYSTEM_PATH}")
        res = self.launch("-c", probe=PROBE + '\ncommand caller-tool caller-won', env=caller_env)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.splitlines(), EXPECTED_OUTPUT + ["caller-won"])

    def test_zshenv_exact_path_boundaries_and_empty_path(self):
        self.install_path()
        # Lookalike prefix/suffix directories must not fool the boundary check.
        lookalike = f"{SYSTEM_PATH}:{self.bin}2:/tmp{self.bin}"
        env = dict(self.env, PATH=lookalike)
        res = self.launch("-c", probe=PROBE + '\nprint -r -- "$PATH"', env=env)
        self.assertEqual(res.returncode, 0, res.stderr)
        lines = res.stdout.splitlines()
        self.assertEqual(lines[:2], EXPECTED_OUTPUT)
        self.assertEqual(lines[2], f"{lookalike}:{self.bin}")
        # Already present in the middle of PATH: do not duplicate or reorder.
        existing = f"/usr/bin:{self.bin}:/bin"
        res = self.launch("-c", probe='print -r -- "$PATH"', env=dict(self.env, PATH=existing))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), existing)
        # Empty PATH: no leading colon (which would mean current directory).
        res = self.launch("-c", probe='print -r -- "$PATH"', env=dict(self.env, PATH=""))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), str(self.bin))

    def test_zshenv_literal_reset_and_existing_registration(self):
        # 1. Existing registration followed by literal reset with inline comment.
        zshenv = self.home / ".zshenv"
        original = HOME_LINE + '\nexport PATH="/usr/bin:/bin"  # reset\n'
        zshenv.write_text(original)
        self.install_path()
        first = zshenv.read_bytes()
        self.assertTrue(first.startswith(original.encode()))
        plain = self.launch("-c")
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertEqual(plain.stdout.splitlines(), EXPECTED_OUTPUT)
        self.install_path()
        self.assertEqual(zshenv.read_bytes(), first)

        # 2. Working user registration: original prefix preserved, PATH order
        # unchanged, no duplicate bin entry, and reinstall is byte-identical.
        working = HOME_LINE + '\nexport PATH="$HOME/more:$PATH"\n'
        zshenv.write_text(working)
        self.install_path()
        first_working = zshenv.read_bytes()
        self.assertTrue(first_working.startswith(working.encode()))
        self.install_path()
        self.assertEqual(zshenv.read_bytes(), first_working)
        plain = self.launch("-c", probe=PROBE + '\nprint -r -- "$PATH"')
        self.assertEqual(plain.returncode, 0, plain.stderr)
        lines = plain.stdout.splitlines()
        self.assertEqual(lines[:2], EXPECTED_OUTPUT)
        expected_path = f"{self.home / 'more'}:{self.bin}:{SYSTEM_PATH}"
        self.assertEqual(lines[2], expected_path)
        self.assertEqual(lines[2].split(":").count(str(self.bin)), 1)

        # 3. Indented login-only registration does not satisfy non-login zsh -c.
        login_only = 'if [[ -o login ]]; then\n    ' + HOME_LINE + '\nfi\n'
        zshenv.write_text(login_only)
        self.install_path()
        first_login = zshenv.read_bytes()
        self.assertTrue(first_login.startswith(login_only.encode()))
        self.install_path()
        self.assertEqual(zshenv.read_bytes(), first_login)
        plain = self.launch("-c")
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertEqual(plain.stdout.splitlines(), EXPECTED_OUTPUT)

        # 4. Unindented login-only block (case A) does not satisfy non-login zsh -c.
        no_indent_login = 'if [[ -o login ]]; then\n' + HOME_LINE + '\nfi\n'
        zshenv.write_text(no_indent_login)
        self.install_path()
        first_no_indent = zshenv.read_bytes()
        self.assertTrue(first_no_indent.startswith(no_indent_login.encode()))
        self.install_path()
        self.assertEqual(zshenv.read_bytes(), first_no_indent)
        plain = self.launch("-c")
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertEqual(plain.stdout.splitlines(), EXPECTED_OUTPUT)

        # 5. Dynamic PATH reset using $HOME (case B) drops ~/.local/bin before guard.
        dynamic_reset = HOME_LINE + '\nexport PATH="$HOME/bin:/usr/bin:/bin:/usr/sbin:/sbin"\n'
        zshenv.write_text(dynamic_reset)
        self.install_path()
        first_dynamic = zshenv.read_bytes()
        self.assertTrue(first_dynamic.startswith(dynamic_reset.encode()))
        self.install_path()
        self.assertEqual(zshenv.read_bytes(), first_dynamic)
        plain = self.launch("-c")
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertEqual(plain.stdout.splitlines(), EXPECTED_OUTPUT)

    def test_home_with_spaces_quotes_and_glob_chars(self):
        special_home = self.home / "space user's [home]"
        special_home.mkdir()
        special_env = dict(self.env, HOME=str(special_home), ZDOTDIR=str(special_home), TMPDIR=str(special_home))
        self.install_path(env=special_env, home=special_home)
        self.assert_all_zsh_modes_work(env=special_env, home=special_home)
        profiles = [special_home / name for name in (".zprofile", ".zshrc", ".zshenv")]
        first = [p.read_bytes() for p in profiles]
        self.install_path(env=special_env, home=special_home)
        self.assertEqual([p.read_bytes() for p in profiles], first)
        # Ensure glob brackets in HOME do not match a character-class path lookalike.
        fake_glob_match = str(self.home / "space user's h/.local/bin")
        res = self.launch("-c", env=dict(special_env, PATH=f"{SYSTEM_PATH}:{fake_glob_match}"), home=special_home)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.splitlines(), EXPECTED_OUTPUT)

    def test_zshenv_symlink_dir_readonly_and_custom_zdotdir_are_safe(self):
        # 1. Valid symlink: never followed or overwritten.
        target = self.home / "managed-zshenv"
        target.write_text("# managed\n")
        zshenv = self.home / ".zshenv"
        zshenv.symlink_to(target)
        res = self.install_path()
        self.assertTrue(zshenv.is_symlink())
        self.assertEqual(target.read_text(), "# managed\n")
        self.assertIn("PATH_MANUAL", res.stdout)

        # 2. Broken symlink: never creates missing target.
        broken_home = self.home / "broken-home"
        broken_home.mkdir()
        missing = broken_home / "missing-zshenv"
        (broken_home / ".zshenv").symlink_to(missing)
        broken_env = dict(self.env, HOME=str(broken_home), ZDOTDIR=str(broken_home))
        res = self.install_path(env=broken_env, home=broken_home)
        self.assertTrue((broken_home / ".zshenv").is_symlink())
        self.assertFalse(missing.exists())
        self.assertIn("PATH_MANUAL", res.stdout)

        # 3. Directory named .zshenv: never overwritten.
        dir_home = self.home / "dir-home"
        dir_home.mkdir()
        (dir_home / ".zshenv").mkdir()
        dir_env = dict(self.env, HOME=str(dir_home), ZDOTDIR=str(dir_home))
        res = self.install_path(env=dir_env, home=dir_home)
        self.assertTrue((dir_home / ".zshenv").is_dir())
        self.assertEqual(list((dir_home / ".zshenv").iterdir()), [])
        self.assertIn("PATH_MANUAL", res.stdout)

        # 4. Read-only and unreadable .zshenv: preserved and reported as manual.
        if os.geteuid() != 0:
            ro_home = self.home / "ro-home"
            ro_home.mkdir()
            ro_file = ro_home / ".zshenv"
            fd = os.open(ro_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o400)
            try:
                os.write(fd, b"# readonly\n")
            finally:
                os.close(fd)
            ro_env = dict(self.env, HOME=str(ro_home), ZDOTDIR=str(ro_home))
            res = self.install_path(env=ro_env, home=ro_home)
            self.assertEqual(ro_file.read_text(), "# readonly\n")
            self.assertIn("PATH_MANUAL", res.stdout)

            unreadable_home = self.home / "unreadable-home"
            unreadable_home.mkdir()
            unreadable_file = unreadable_home / ".zshenv"
            payload = b"# writeonly\n"
            fd = os.open(unreadable_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o200)
            try:
                os.write(fd, payload)
            finally:
                os.close(fd)
            unreadable_env = dict(self.env, HOME=str(unreadable_home), ZDOTDIR=str(unreadable_home))
            res = self.install_path(env=unreadable_env, home=unreadable_home)
            self.assertEqual(os.path.getsize(unreadable_file), len(payload))
            self.assertIn("PATH_MANUAL", res.stdout)

        # 5. Different ZDOTDIR: do not touch either ZDOTDIR/.zshenv or HOME/.zshenv.
        zdot_home = self.home / "zdot-home"
        zdot_dir = self.home / "custom-zdotdir"
        zdot_home.mkdir()
        zdot_dir.mkdir()
        (zdot_dir / ".zshenv").write_text("# custom zdotdir\n")
        zdot_env = dict(self.env, HOME=str(zdot_home), ZDOTDIR=str(zdot_dir))
        res = self.install_path(env=zdot_env, home=zdot_home)
        self.assertEqual((zdot_dir / ".zshenv").read_text(), "# custom zdotdir\n")
        self.assertFalse((zdot_home / ".zshenv").exists())
        self.assertIn("PATH_MANUAL", res.stdout)

        # 6. ZDOTDIR unset (real macOS / Herdr default) and trailing-slash HOME match install normally.
        unset_home = self.home / "unset-zdot-home"
        unset_home.mkdir()
        unset_env = {k: v for k, v in self.env.items() if k != "ZDOTDIR"}
        unset_env["HOME"] = str(unset_home)
        res = self.install_path(env=unset_env, home=unset_home)
        self.assertIn("OK", res.stdout)
        self.assertNotIn("PATH_MANUAL", res.stdout)
        self.assert_all_zsh_modes_work(env=unset_env, home=unset_home)

        slash_home = self.home / "slash-home"
        slash_home.mkdir()
        slash_env = dict(self.env, HOME=str(slash_home), ZDOTDIR=str(slash_home) + "/")
        res = self.install_path(env=slash_env, home=slash_home)
        self.assertIn("OK", res.stdout)
        self.assertNotIn("PATH_MANUAL", res.stdout)
        self.assertTrue((slash_home / ".zshenv").is_file())

    def test_installer_does_not_execute_user_profiles(self):
        marker = self.home / "profile-executed"
        payload = f'print -r -- ran > "{marker}"\nexit 99\n'
        for name in (".zshenv", ".zprofile", ".zshrc"):
            (self.home / name).write_text(payload)
        self.install_path()
        self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main()

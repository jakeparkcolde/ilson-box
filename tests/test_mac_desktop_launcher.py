"""Offline regression tests for the macOS desktop launcher (`일손.app`).

Uses synthetic temporary HOME directories only; never touches real user HOME,
never performs network calls, never executes real Claude or real services,
and never modifies file permission bits via permission-changing APIs.
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unicodedata
import unittest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "mac_desktop_launcher", ROOT / "template" / "lib" / "mac_desktop_launcher.py"
)
mdl = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(mdl)


def write_exec_script(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o700)
    try:
        os.write(fd, content.encode("utf-8"))
    finally:
        os.close(fd)
    return path


class FakeUI:
    """Deterministic in-memory stand-in for AppleScriptUI."""

    def __init__(
        self,
        *,
        menu_choices=None,
        confirms=None,
        hidden_inputs=None,
        info_choices=None,
        error_choices=None,
        terminal_results=None,
    ):
        self.menu_choices = list(menu_choices or [])
        self.confirms = list(confirms or [])
        self.hidden_inputs = list(hidden_inputs or [])
        self.info_choices = list(info_choices or [])
        self.error_choices = list(error_choices or [])
        self.terminal_results = list(terminal_results or [(0, "")])
        self.events = []

    def choose_action(self, status):
        self.events.append(("choose_action", dict(status)))
        return self.menu_choices.pop(0) if self.menu_choices else None

    def confirm(self, title, message, ok_label):
        self.events.append(("confirm", title, message, ok_label))
        return self.confirms.pop(0) if self.confirms else False

    def prompt_hidden(self, title, message, ok_label="등록"):
        self.events.append(("prompt_hidden", title, message, ok_label))
        return self.hidden_inputs.pop(0) if self.hidden_inputs else None

    def show_info(self, title, message, buttons, default_button):
        self.events.append(("show_info", title, message, list(buttons), default_button))
        return self.info_choices.pop(0) if self.info_choices else "닫기"

    def show_error(self, title, message, *, allow_settings=False):
        self.events.append(("show_error", title, message, allow_settings))
        return self.error_choices.pop(0) if self.error_choices else "닫기"

    def open_terminal_onboard(self, box_home, claude_bin):
        script = mdl.build_onboard_terminal_script(box_home, claude_bin)
        self.events.append(("open_terminal_onboard", str(box_home), claude_bin, script))
        return self.terminal_results.pop(0) if self.terminal_results else (0, "")


class RecordingRunner:
    """Records fixed CLI invocations without running external tools."""

    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.calls = []

    def run_cli(self, cli_path, box_home, user_home, action, *, stdin_text=None, timeout=180):
        self.calls.append(
            {
                "cli_path": str(cli_path),
                "box_home": str(box_home),
                "user_home": str(user_home),
                "action": action,
                "stdin_present": stdin_text is not None,
            }
        )
        if self.responses:
            return self.responses.pop(0)
        return 0, f"ok:{action}"


@unittest.skipUnless(sys.platform == "darwin", "Mac launcher tests require macOS")
class MacDesktopLauncherTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="ilson-mac-launcher-test-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)

    def _prepare_box(self, home: Path, box: Path, *, ready: bool = False):
        (home / "Desktop").mkdir(parents=True, exist_ok=True)
        (box / "lib").mkdir(parents=True, exist_ok=True)
        (box / "state").mkdir(parents=True, exist_ok=True)
        (box / "vault").mkdir(parents=True, exist_ok=True)
        (box / "lib" / "mac_desktop_launcher.py").write_text(
            (ROOT / "template" / "lib" / "mac_desktop_launcher.py").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        (box / "CLAUDE.md").write_text("# box\n", encoding="utf-8")
        (box / "lib" / "web-admin.py").write_text("# mock\n", encoding="utf-8")
        if ready:
            (box / "vault" / "CONTEXT.md").write_text("- 회사명: 시험 주식회사\n", encoding="utf-8")
            (box / "state" / "setup-complete").write_text("ok\n", encoding="utf-8")
            (home / ".claude.json").write_text(
                json.dumps({"projects": {str(box): {"hasTrustDialogAccepted": True}}}),
                encoding="utf-8",
            )
        else:
            (box / "vault" / "CONTEXT.md").write_text("- 회사명: (인터뷰에서 채움)\n", encoding="utf-8")
            (box / "state" / "setup-pending").write_text("pending\n", encoding="utf-8")
        cli = home / ".ilson-cli" / "ilson"
        if not cli.exists():
            write_exec_script(cli, "#!/bin/bash\necho mock-cli\n")
        return cli

    def test_install_creates_single_signed_app_with_special_paths_and_runs_without_path(self):
        home = self.base / '사용자\'s "공백" 홈'
        box = home / "커스텀 일손's Box"
        cli = self._prepare_box(home, box, ready=False)
        desktop = home / "Desktop"

        res = mdl.install_launcher(box_home=box, cli_path=cli, user_home=home)
        self.assertEqual(res["status"], "CREATED")
        entries = sorted(unicodedata.normalize("NFC", p.name) for p in desktop.iterdir())
        self.assertEqual(entries, ["일손.app"])

        app = desktop / "일손.app"
        self.assertTrue((app / "Contents" / "MacOS" / "applet").is_file())
        self.assertTrue((app / "Contents" / "Resources" / "Scripts" / "main.scpt").is_file())

        verify = subprocess.run(
            ["/usr/bin/codesign", "--verify", "--deep", "--strict", str(app)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(verify.returncode, 0, verify.stderr)

        # Execute the real compiled applet script with completely empty PATH and dry-run flag.
        run_not_ready = subprocess.run(
            ["/usr/bin/osascript", str(app / "Contents" / "Resources" / "Scripts" / "main.scpt")],
            capture_output=True,
            text=True,
            timeout=15,
            env={"PATH": "", "ILSON_LAUNCHER_DRY_RUN": "1"},
        )
        self.assertEqual(run_not_ready.returncode, 0, run_not_ready.stderr)
        plan1 = json.loads(run_not_ready.stdout.strip())
        self.assertEqual(plan1["mode"], "launch")
        self.assertEqual(plan1["resolved_route"], "settings_menu")
        self.assertEqual(plan1["side_effects_on_open"], "none")
        self.assertEqual(plan1["box_home"], str(box))
        self.assertEqual(plan1["user_home"], str(home))
        self.assertEqual(plan1["cli_path"], os.path.realpath(str(cli)))

        # Mark box ready and verify the same compiled applet switches to direct `ilson open`.
        (box / "vault" / "CONTEXT.md").write_text("- 회사명: 콜드바이트 시험\n", encoding="utf-8")
        (box / "state" / "setup-pending").unlink()
        (box / "state" / "setup-complete").write_text("ok\n", encoding="utf-8")

        run_ready = subprocess.run(
            ["/usr/bin/osascript", str(app / "Contents" / "Resources" / "Scripts" / "main.scpt")],
            capture_output=True,
            text=True,
            timeout=15,
            env={"PATH": "", "ILSON_LAUNCHER_DRY_RUN": "1"},
        )
        self.assertEqual(run_ready.returncode, 0, run_ready.stderr)
        plan2 = json.loads(run_ready.stdout.strip())
        self.assertEqual(plan2["resolved_route"], "direct_open")
        self.assertEqual(plan2["side_effects_on_open"], "ilson open")
        self.assertTrue(plan2["status"]["ready_for_direct_open"])

    def test_reinstall_is_idempotent_and_upgrades_unmodified_bundle_cleanly(self):
        home = self.base / "reinstall-home"
        box = home / "ilson"
        cli1 = self._prepare_box(home, box, ready=False)
        desktop = home / "Desktop"

        first = mdl.install_launcher(box_home=box, cli_path=cli1, user_home=home)
        self.assertEqual(first["status"], "CREATED")
        scpt = desktop / "일손.app" / "Contents" / "Resources" / "Scripts" / "main.scpt"
        first_bytes = scpt.read_bytes()

        second = mdl.install_launcher(box_home=box, cli_path=cli1, user_home=home)
        self.assertEqual(second["status"], "UNCHANGED")
        self.assertEqual(scpt.read_bytes(), first_bytes)
        self.assertEqual([unicodedata.normalize("NFC", p.name) for p in desktop.iterdir()], ["일손.app"])

        # Change CLI path -> unmodified managed bundle upgrades in place and stays validly signed.
        cli2 = write_exec_script(home / ".ilson-cli-v2" / "ilson", "#!/bin/bash\necho v2\n")
        upgraded = mdl.install_launcher(box_home=box, cli_path=cli2, user_home=home)
        self.assertEqual(upgraded["status"], "UPDATED")
        self.assertEqual([unicodedata.normalize("NFC", p.name) for p in desktop.iterdir()], ["일손.app"])

        verify = subprocess.run(
            ["/usr/bin/codesign", "--verify", "--deep", "--strict", str(desktop / "일손.app")],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(verify.returncode, 0, verify.stderr)

        probe = subprocess.run(
            ["/usr/bin/osascript", str(scpt)],
            capture_output=True,
            text=True,
            timeout=15,
            env={"PATH": "", "ILSON_LAUNCHER_DRY_RUN": "1"},
        )
        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertEqual(json.loads(probe.stdout.strip())["cli_path"], os.path.realpath(str(cli2)))

    def test_preserves_same_name_file_symlink_foreign_app_and_user_modified_app(self):
        # 1. Plain file named '일손'
        h1 = self.base / "c1"
        cli1 = self._prepare_box(h1, h1 / "ilson")
        (h1 / "Desktop" / "일손").write_text("user note", encoding="utf-8")
        r1 = mdl.install_launcher(box_home=h1 / "ilson", cli_path=cli1, user_home=h1)
        self.assertEqual(r1["status"], "PRESERVED")
        self.assertEqual((h1 / "Desktop" / "일손").read_text(encoding="utf-8"), "user note")
        self.assertFalse((h1 / "Desktop" / "일손.app").exists())

        # 2. Broken symlink named '일손'
        h2 = self.base / "c2"
        cli2 = self._prepare_box(h2, h2 / "ilson")
        (h2 / "Desktop" / "일손").symlink_to(h2 / "missing-target")
        r2 = mdl.install_launcher(box_home=h2 / "ilson", cli_path=cli2, user_home=h2)
        self.assertEqual(r2["status"], "PRESERVED")
        self.assertTrue((h2 / "Desktop" / "일손").is_symlink())
        self.assertFalse((h2 / "Desktop" / "일손.app").exists())

        # 3. Regular file named '일손.app'
        h3 = self.base / "c3"
        cli3 = self._prepare_box(h3, h3 / "ilson")
        (h3 / "Desktop" / "일손.app").write_text("not a bundle", encoding="utf-8")
        r3 = mdl.install_launcher(box_home=h3 / "ilson", cli_path=cli3, user_home=h3)
        self.assertEqual(r3["status"], "PRESERVED")
        self.assertEqual((h3 / "Desktop" / "일손.app").read_text(encoding="utf-8"), "not a bundle")

        # 4. Symlink named '일손.app'
        h4 = self.base / "c4"
        cli4 = self._prepare_box(h4, h4 / "ilson")
        target_dir = h4 / "real-app"
        target_dir.mkdir()
        (h4 / "Desktop" / "일손.app").symlink_to(target_dir)
        r4 = mdl.install_launcher(box_home=h4 / "ilson", cli_path=cli4, user_home=h4)
        self.assertEqual(r4["status"], "PRESERVED")
        self.assertTrue((h4 / "Desktop" / "일손.app").is_symlink())
        self.assertEqual(list(target_dir.iterdir()), [])

        # 5. Foreign directory named '일손.app'
        h5 = self.base / "c5"
        cli5 = self._prepare_box(h5, h5 / "ilson")
        foreign = h5 / "Desktop" / "일손.app"
        foreign.mkdir()
        (foreign / "keep.txt").write_text("foreign", encoding="utf-8")
        r5 = mdl.install_launcher(box_home=h5 / "ilson", cli_path=cli5, user_home=h5)
        self.assertEqual(r5["status"], "PRESERVED")
        self.assertEqual((foreign / "keep.txt").read_text(encoding="utf-8"), "foreign")

        # 6. Managed '일손.app' subsequently modified by user -> preserved on reinstall
        h6 = self.base / "c6"
        cli6 = self._prepare_box(h6, h6 / "ilson")
        self.assertEqual(mdl.install_launcher(box_home=h6 / "ilson", cli_path=cli6, user_home=h6)["status"], "CREATED")
        custom_file = h6 / "Desktop" / "일손.app" / "Contents" / "Resources" / "user-custom.txt"
        custom_file.write_text("custom icon note", encoding="utf-8")
        cli6_new = write_exec_script(h6 / ".ilson-cli-new" / "ilson", "#!/bin/bash\necho new\n")
        r6 = mdl.install_launcher(box_home=h6 / "ilson", cli_path=cli6_new, user_home=h6)
        self.assertEqual(r6["status"], "PRESERVED")
        self.assertEqual(custom_file.read_text(encoding="utf-8"), "custom icon note")

    def test_sandbox_cli_only_and_dry_run_never_touch_desktop(self):
        for flag in ("--dry-run", "--cli-only", "--sandbox"):
            with self.subTest(flag=flag):
                home = self.base / f"inst-{flag.strip('-')}"
                desktop = home / "Desktop"
                desktop.mkdir(parents=True)
                box = home / "ilson"
                bin_dir = home / ".local" / "bin"
                bin_dir.mkdir(parents=True)
                env = dict(
                    os.environ,
                    HOME=str(home),
                    ZDOTDIR=str(home),
                    TMPDIR=str(home),
                    ILSON_HOME=str(box),
                    ILSON_SRC=str(ROOT),
                    ILSON_CLI_DIR=str(home / ".ilson-cli"),
                    ILSON_BIN_DIR=str(bin_dir),
                    ILSON_NO_TELEMETRY="1",
                    PYTHONDONTWRITEBYTECODE="1",
                )
                r = subprocess.run(
                    ["sh", str(ROOT / "install.sh"), flag],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(list(desktop.iterdir()), [], f"{flag} must not write Desktop")
                if flag == "--sandbox":
                    self.assertTrue((box / "일손 열기.command").is_file())
                    self.assertTrue((box / "lib" / "mac_desktop_launcher.py").is_file())
                    # `ilson launcher --install` must also refuse on a sandbox box.
                    r_inst = subprocess.run(
                        [str(bin_dir / "ilson"), "launcher", "--install"],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    self.assertNotEqual(r_inst.returncode, 0)
                    self.assertIn("샌드박스", r_inst.stdout + r_inst.stderr)
                    self.assertEqual(list(desktop.iterdir()), [])
                    # `ilson launcher --dry-run` works offline without a license.
                    r_dry = subprocess.run(
                        [str(bin_dir / "ilson"), "launcher", "--dry-run"],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    self.assertEqual(r_dry.returncode, 0, r_dry.stdout + r_dry.stderr)
                    self.assertEqual(json.loads(r_dry.stdout.strip())["mode"], "settings")

    def test_real_setup_path_creates_desktop_icon_and_icon_failure_does_not_fail_setup(self):
        functions = (ROOT / "ilson").read_text(encoding="utf-8").split('cmd="${1:-}"')[0]

        # 1. Normal real setup creates Desktop/일손.app and preserves 일손 열기.command.
        h_ok = self.base / "setup-real-ok"
        (h_ok / "Desktop").mkdir(parents=True)
        box_ok = h_ok / "ilson"
        harness_ok = h_ok / "run-ok.sh"
        harness_ok.write_text(
            functions
            + "\n"
            + f'SELF="{ROOT / "ilson"}"; SELF_DIR="{ROOT}"; TEMPLATE="{ROOT / "template"}";\n'
            + "diag_verify() { return 0; };\n"
            + "setup_tools() { return 0; };\n"
            + "setup_web_admin() { return 0; };\n"
            + "setup_telegram() { return 0; };\n"
            + "check_remote() { REMOTE_STATE=connected; return 0; };\n"
            + "claude_logged_in() { return 1; };\n"
            + "setup\n",
            encoding="utf-8",
        )
        summary_ok = h_ok / "summary-ok.tsv"
        summary_ok.write_text("", encoding="utf-8")
        env_ok = dict(
            os.environ,
            HOME=str(h_ok),
            ILSON_HOME=str(box_ok),
            ILSON_INSTALL_SUMMARY=str(summary_ok),
            ILSON_CHECK_TIMEOUT="1",
            PYTHONDONTWRITEBYTECODE="1",
        )
        r_ok = subprocess.run(["/bin/bash", str(harness_ok)], env=env_ok, capture_output=True, text=True, timeout=30)
        self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)
        self.assertEqual([unicodedata.normalize("NFC", p.name) for p in (h_ok / "Desktop").iterdir()], ["일손.app"])
        self.assertTrue((box_ok / "일손 열기.command").is_file())
        self.assertIn("바탕화면 '일손' 아이콘", r_ok.stdout)
        self.assertIn("바탕화면의 '일손' 아이콘으로도", r_ok.stdout)

        # 2. Icon creation failure (Desktop is a symlink) warns clearly, does NOT fail setup,
        # and does NOT advise opening the desktop icon.
        h_fail = self.base / "setup-real-fail-icon"
        h_fail.mkdir(parents=True)
        real_desk = h_fail / "real-desk"
        real_desk.mkdir()
        (h_fail / "Desktop").symlink_to(real_desk)
        box_fail = h_fail / "ilson"
        harness_fail = h_fail / "run-fail.sh"
        harness_fail.write_text(
            functions
            + "\n"
            + f'SELF="{ROOT / "ilson"}"; SELF_DIR="{ROOT}"; TEMPLATE="{ROOT / "template"}";\n'
            + "diag_verify() { return 0; };\n"
            + "setup_tools() { return 0; };\n"
            + "setup_web_admin() { return 0; };\n"
            + "setup_telegram() { return 0; };\n"
            + "check_remote() { REMOTE_STATE=connected; return 0; };\n"
            + "claude_logged_in() { return 1; };\n"
            + "setup\n",
            encoding="utf-8",
        )
        summary_fail = h_fail / "summary-fail.tsv"
        summary_fail.write_text("", encoding="utf-8")
        env_fail = dict(
            os.environ,
            HOME=str(h_fail),
            ILSON_HOME=str(box_fail),
            ILSON_INSTALL_SUMMARY=str(summary_fail),
            ILSON_CHECK_TIMEOUT="1",
            PYTHONDONTWRITEBYTECODE="1",
        )
        r_fail = subprocess.run(["/bin/bash", str(harness_fail)], env=env_fail, capture_output=True, text=True, timeout=30)
        self.assertEqual(r_fail.returncode, 0, r_fail.stdout + r_fail.stderr)
        self.assertIn("바탕화면 '일손' 아이콘 생성 실패", r_fail.stdout)
        self.assertNotIn("바탕화면의 '일손' 아이콘으로도", r_fail.stdout)
        self.assertIn("ilson launcher", r_fail.stdout)
        self.assertEqual(list(real_desk.iterdir()), [])
        self.assertTrue((box_fail / "일손 열기.command").is_file())

        # 3. Existing same-name file preserved (PRESERVED) warns clearly and does NOT advise opening it.
        h_pres = self.base / "setup-real-preserved-icon"
        (h_pres / "Desktop").mkdir(parents=True)
        existing = h_pres / "Desktop" / "일손.app"
        existing.write_text("user-personal-file", encoding="utf-8")
        box_pres = h_pres / "ilson"
        harness_pres = h_pres / "run-pres.sh"
        harness_pres.write_text(
            functions
            + "\n"
            + f'SELF="{ROOT / "ilson"}"; SELF_DIR="{ROOT}"; TEMPLATE="{ROOT / "template"}";\n'
            + "diag_verify() { return 0; };\n"
            + "setup_tools() { return 0; };\n"
            + "setup_web_admin() { return 0; };\n"
            + "setup_telegram() { return 0; };\n"
            + "check_remote() { REMOTE_STATE=connected; return 0; };\n"
            + "claude_logged_in() { return 1; };\n"
            + "setup\n",
            encoding="utf-8",
        )
        summary_pres = h_pres / "summary-pres.tsv"
        summary_pres.write_text("", encoding="utf-8")
        env_pres = dict(
            os.environ,
            HOME=str(h_pres),
            ILSON_HOME=str(box_pres),
            ILSON_INSTALL_SUMMARY=str(summary_pres),
            ILSON_CHECK_TIMEOUT="1",
            PYTHONDONTWRITEBYTECODE="1",
        )
        r_pres = subprocess.run(["/bin/bash", str(harness_pres)], env=env_pres, capture_output=True, text=True, timeout=30)
        self.assertEqual(r_pres.returncode, 0, r_pres.stdout + r_pres.stderr)
        self.assertIn("바탕화면 '일손' 아이콘 보존", r_pres.stdout)
        self.assertNotIn("바탕화면의 '일손' 아이콘으로도", r_pres.stdout)
        self.assertIn("ilson launcher", r_pres.stdout)
        self.assertEqual(existing.read_text(encoding="utf-8"), "user-personal-file")

        # 4. install.sh end guidance uses ILSON_INSTALL_SUMMARY success record only.
        install_sh = (ROOT / "install.sh").read_text(encoding="utf-8")
        tail_idx = install_sh.index('if [ -z "$PASS_SANDBOX" ] && awk')
        tail_snippet = install_sh[tail_idx:].split("\nawk -F", 1)[0]
        for label, sfile, expect_desktop in [
            ("ok", summary_ok, True),
            ("fail", summary_fail, False),
            ("preserved", summary_pres, False),
        ]:
            r_sh = subprocess.run(
                ["/bin/sh", "-c", f'PASS_SANDBOX=""; ILSON_INSTALL_SUMMARY="$1"\n{tail_snippet}', "sh", str(sfile)],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(r_sh.returncode, 0, f"{label}: {r_sh.stdout}{r_sh.stderr}")
            if expect_desktop:
                self.assertIn("바탕화면 시작: '일손' 아이콘 더블클릭", r_sh.stdout, label)
            else:
                self.assertNotIn("바탕화면 시작: '일손' 아이콘 더블클릭", r_sh.stdout, label)
                self.assertIn("ilson launcher", r_sh.stdout, label)

    def test_first_run_menu_open_and_cancel_performs_zero_side_effects(self):
        home = self.base / "first-run"
        box = home / "ilson"
        cli = self._prepare_box(home, box, ready=False)
        ui = FakeUI(menu_choices=[None])
        runner = RecordingRunner()
        ctrl = mdl.LauncherController(box_home=box, cli_path=cli, user_home=home, ui=ui, runner=runner)

        self.assertEqual(ctrl.run(mode="launch"), 0)
        self.assertEqual(runner.calls, [])
        self.assertEqual([e[0] for e in ui.events], ["choose_action"])

    def test_ready_state_runs_open_directly_and_settings_mode_reenters_menu(self):
        home = self.base / "ready-run"
        box = home / "ilson"
        cli = self._prepare_box(home, box, ready=True)

        # Direct open succeeds immediately without showing menu.
        ui1 = FakeUI()
        runner1 = RecordingRunner([(0, "opened")])
        ctrl1 = mdl.LauncherController(box_home=box, cli_path=cli, user_home=home, ui=ui1, runner=runner1)
        self.assertEqual(ctrl1.run(mode="launch"), 0)
        self.assertEqual([c["action"] for c in runner1.calls], ["open"])
        self.assertEqual(ui1.events, [])

        # Option-click / `--mode settings` re-enters settings menu even when ready.
        ui2 = FakeUI(menu_choices=[None])
        runner2 = RecordingRunner()
        ctrl2 = mdl.LauncherController(box_home=box, cli_path=cli, user_home=home, ui=ui2, runner=runner2)
        self.assertEqual(ctrl2.run(mode="settings"), 0)
        self.assertEqual(runner2.calls, [])
        self.assertEqual([e[0] for e in ui2.events], ["choose_action"])

        # Direct open fails -> retry succeeds.
        ui3 = FakeUI(error_choices=["다시 시도"])
        runner3 = RecordingRunner([(1, "포트 준비 중"), (0, "opened")])
        ctrl3 = mdl.LauncherController(box_home=box, cli_path=cli, user_home=home, ui=ui3, runner=runner3)
        self.assertEqual(ctrl3.run(mode="launch"), 0)
        self.assertEqual([c["action"] for c in runner3.calls], ["open", "open"])
        self.assertEqual(ui3.events[0][0], "show_error")
        self.assertIn("다음 조치:", ui3.events[0][2])
        self.assertTrue(ui3.events[0][3])

        # Direct open fails -> user clicks "설정·도구 열기" -> enters menu.
        ui4 = FakeUI(error_choices=["설정·도구 열기"], menu_choices=["doctor", None], info_choices=["닫기"])
        runner4 = RecordingRunner([(1, "open failed"), (0, "doctor ok")])
        ctrl4 = mdl.LauncherController(box_home=box, cli_path=cli, user_home=home, ui=ui4, runner=runner4)
        self.assertEqual(ctrl4.run(mode="launch"), 0)
        self.assertEqual([c["action"] for c in runner4.calls], ["open", "doctor"])

    def test_state_changing_actions_require_confirmation_and_support_retry(self):
        home = self.base / "confirm-home"
        box = home / "일손's Box"
        cli = self._prepare_box(home, box, ready=False)
        claude = write_exec_script(home / ".local" / "bin" / "claude", "#!/bin/sh\necho fake-claude\n")

        # Cancel all state-changing actions -> zero executions.
        ui_cancel = FakeUI(
            menu_choices=["onboard", "start", "update", "license", None],
            confirms=[False, False, False],
            hidden_inputs=[None],
        )
        runner_cancel = RecordingRunner()
        ctrl_cancel = mdl.LauncherController(
            box_home=box, cli_path=cli, user_home=home, ui=ui_cancel, runner=runner_cancel
        )
        self.assertEqual(ctrl_cancel.run(mode="launch"), 0)
        self.assertEqual(runner_cancel.calls, [])
        self.assertFalse(any(e[0] == "open_terminal_onboard" for e in ui_cancel.events))

        # Confirm onboard, start (fail then retry -> open), doctor, update.
        ui_ok = FakeUI(
            menu_choices=["onboard", "doctor", "update", "start"],
            confirms=[True, True, True],
            info_choices=["메뉴로", "메뉴로", "메뉴로", "업무 화면 열기"],
            error_choices=["다시 시도"],
            terminal_results=[(0, "")],
        )
        runner_ok = RecordingRunner(
            [
                (0, "doctor ok"),
                (0, "update ok"),
                (1, "회사 정보가 비어 있습니다"),
                (0, "예약 업무 시작"),
                (0, "opened"),
            ]
        )
        ctrl_ok = mdl.LauncherController(
            box_home=box, cli_path=cli, user_home=home, ui=ui_ok, runner=runner_ok
        )
        self.assertEqual(ctrl_ok.run(mode="launch"), 0)
        self.assertEqual([c["action"] for c in runner_ok.calls], ["doctor", "update", "start", "start", "open"])

        term_events = [e for e in ui_ok.events if e[0] == "open_terminal_onboard"]
        self.assertEqual(len(term_events), 1)
        _, ev_box, ev_claude, ev_script = term_events[0]
        self.assertEqual(ev_box, str(box))
        self.assertEqual(ev_claude, str(claude))
        self.assertIn("/onboard", ev_script)
        self.assertIn('tell application "Terminal"', ev_script)

    def test_license_serial_uses_masked_prompt_and_stdin_pipe_only_without_leak(self):
        home = self.base / "lic-home"
        box = home / "ilson"
        self._prepare_box(home, box, ready=False)
        capture = self.base / "lic-capture.json"
        fake_secret = "SYNTH-TEST-SERIAL-9999-SECRET"

        # Fake CLI captures argv, env, stdin, and intentionally echoes the serial on stderr
        # to verify redaction before any UI dialog is shown.
        fake_cli = write_exec_script(
            home / ".ilson-cli" / "ilson-mock",
            "#!" + sys.executable + "\n"
            "import json, os, sys\n"
            f"cap = {repr(str(capture))}\n"
            "stdin_data = sys.stdin.read()\n"
            "with open(cap, 'w', encoding='utf-8') as f:\n"
            "    json.dump({'argv': sys.argv[1:], 'env': dict(os.environ), 'stdin': stdin_data}, f)\n"
            "sys.stderr.write('라이선스 확인 필요: INVALID_SERIAL ' + stdin_data.strip() + '\\n')\n"
            "sys.exit(1)\n",
        )

        # Verify AppleScript masked prompt uses hidden answer and contains no secret.
        hidden_script = mdl.AppleScriptUI.build_hidden_prompt_script("일손 라이선스 등록", "시리얼 번호를 입력하세요.")
        self.assertIn('default answer "" with hidden answer', hidden_script)
        self.assertNotIn(fake_secret, hidden_script)

        ui = FakeUI(menu_choices=["license", None], hidden_inputs=[fake_secret], error_choices=["닫기"])
        ctrl = mdl.LauncherController(
            box_home=box,
            cli_path=fake_cli,
            user_home=home,
            ui=ui,
            runner=mdl.CommandRunner(),
        )
        self.assertEqual(ctrl.run(mode="launch"), 0)

        recorded = json.loads(capture.read_text(encoding="utf-8"))
        self.assertEqual(recorded["argv"], ["license", "activate", "--stdin"])
        self.assertEqual(recorded["stdin"], fake_secret + "\n")
        self.assertNotIn(fake_secret, json.dumps(recorded["argv"]))
        self.assertNotIn(fake_secret, json.dumps(recorded["env"]))

        # Verify error dialog redacted the echoed secret.
        err_events = [e for e in ui.events if e[0] == "show_error"]
        self.assertEqual(len(err_events), 1)
        self.assertNotIn(fake_secret, err_events[0][2])
        self.assertIn("[REDACTED]", err_events[0][2])

        # Verify no file under home or box contains the synthetic serial.
        for path in home.rglob("*"):
            if path.is_file() and not path.is_symlink():
                self.assertNotIn(fake_secret, path.read_text(encoding="utf-8", errors="ignore"))

    def test_allowlist_path_guards_and_applescript_compilation(self):
        home = self.base / "sec-home"
        box = home / "box $(touch pwn); echo 'hi'"
        cli = self._prepare_box(home, box, ready=False)

        with self.assertRaises(mdl.LauncherError):
            mdl.build_cli_command(cli, "shell")
        with self.assertRaises(mdl.LauncherError):
            mdl.build_cli_command(cli, "onboard")
        with self.assertRaises(mdl.LauncherError):
            mdl.validate_safe_abs_path("relative/path")
        with self.assertRaises(mdl.LauncherError):
            mdl.validate_safe_abs_path("/tmp/bad\nline")

        onboard_script = mdl.build_onboard_terminal_script(box, "/opt/homebrew/bin/claude")
        self.assertIn("/opt/homebrew/bin/claude /onboard", onboard_script)
        self.assertNotIn("System Events", onboard_script)

        # Compile all generated AppleScript templates with real osacompile (syntax check only).
        scripts = {
            "menu": mdl.AppleScriptUI.build_choose_menu_script(
                mdl.build_menu_prompt(mdl.inspect_status(box, home, cli)),
                list(mdl.ACTION_LABELS.values()),
                mdl.ACTION_LABELS["onboard"],
            ),
            "dialog": mdl.AppleScriptUI.build_dialog_script(
                "제목", "메시지 \"인용\" \\경로\n다음 줄", ["닫기", "메뉴로", "다시 시도"], "다시 시도", "닫기"
            ),
            "hidden": mdl.AppleScriptUI.build_hidden_prompt_script("라이선스", "시리얼 번호를 입력하세요."),
            "onboard": onboard_script,
            "applet": mdl.build_applet_source(
                python_path=mdl.resolve_python_path(),
                helper_path=str(box / "lib" / "mac_desktop_launcher.py"),
                fallback_helper_path=str(cli.parent / "template" / "lib" / "mac_desktop_launcher.py"),
                cli_path=str(cli),
                box_home=str(box),
                user_home=str(home),
            ),
        }
        for name, src in scripts.items():
            with self.subTest(script=name):
                self.assertNotIn("System Events", src)
                src_path = self.base / f"{name}.applescript"
                out_path = self.base / f"{name}.scpt"
                src_path.write_text(src, encoding="utf-8")
                res = subprocess.run(
                    ["/usr/bin/osacompile", "-o", str(out_path), str(src_path)],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(res.returncode, 0, res.stderr)

    def test_direct_open_failure_close_returns_zero_and_unhandled_error_returns_nonzero(self):
        home = self.base / "direct-close-home"
        box = home / "ilson"
        cli = self._prepare_box(home, box, ready=True)

        # Already-notified direct-open failure closed with "닫기" returns 0 so main.scpt does not alert twice.
        ui_close = FakeUI(error_choices=["닫기"])
        runner_close = RecordingRunner([(1, "일시적 포트 오류")])
        ctrl_close = mdl.LauncherController(
            box_home=box, cli_path=cli, user_home=home, ui=ui_close, runner=runner_close
        )
        self.assertEqual(ctrl_close.run(mode="launch"), 0)
        self.assertEqual([e[0] for e in ui_close.events], ["show_error"])

        # Unhandled LauncherError still returns non-zero so main.scpt reports genuine failures.
        rc_unhandled = mdl.main(
            ["run", "--dry-run", "--home", "/tmp/bad\npath", "--cli", str(cli), "--user-home", str(home)]
        )
        self.assertNotEqual(rc_unhandled, 0)

    def test_python_path_avoids_cellar_and_applet_checks_homebrew_before_system(self):
        resolved = mdl.resolve_python_path()
        self.assertNotIn("/Cellar/", resolved)
        self.assertNotIn("/Frameworks/Python.framework/", resolved)
        if os.path.isfile("/opt/homebrew/bin/python3") and os.access("/opt/homebrew/bin/python3", os.X_OK):
            self.assertEqual(resolved, "/opt/homebrew/bin/python3")

        custom_py = write_exec_script(self.base / "custom-bin" / "python3", "#!/bin/sh\nexit 0\n")
        self.assertEqual(mdl.resolve_python_path(str(custom_py)), str(custom_py))

        home = self.base / "py-fallback-home"
        box = home / "ilson"
        cli = self._prepare_box(home, box, ready=False)

        # Even if built with /usr/bin/python3, applet runtime checks Homebrew paths before /usr/bin/python3.
        sys_src = mdl.build_applet_source(
            python_path="/usr/bin/python3",
            helper_path=str(box / "lib" / "mac_desktop_launcher.py"),
            fallback_helper_path=str(cli.parent / "template" / "lib" / "mac_desktop_launcher.py"),
            cli_path=str(cli),
            box_home=str(box),
            user_home=str(home),
        )
        hb_arm_pos = sys_src.find('"/opt/homebrew/bin/python3"')
        hb_intel_pos = sys_src.find('"/usr/local/bin/python3"')
        sys_pos = sys_src.find('"/usr/bin/python3"', hb_arm_pos)
        self.assertTrue(0 <= hb_arm_pos < hb_intel_pos < sys_pos)

        # If preferred Python disappears (e.g. removed Cellar path), compiled applet falls back to Homebrew and runs.
        stale_src = mdl.build_applet_source(
            python_path="/nonexistent/Cellar/python@3.15/3.15.2/bin/python3.15",
            helper_path=str(box / "lib" / "mac_desktop_launcher.py"),
            fallback_helper_path=str(cli.parent / "template" / "lib" / "mac_desktop_launcher.py"),
            cli_path=str(cli),
            box_home=str(box),
            user_home=str(home),
        )
        src_path = self.base / "stale-py.applescript"
        scpt_path = self.base / "stale-py.scpt"
        src_path.write_text(stale_src, encoding="utf-8")
        comp = subprocess.run(
            ["/usr/bin/osacompile", "-o", str(scpt_path), str(src_path)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(comp.returncode, 0, comp.stderr)
        run_res = subprocess.run(
            ["/usr/bin/osascript", str(scpt_path)],
            capture_output=True,
            text=True,
            timeout=15,
            env={"PATH": "", "ILSON_LAUNCHER_DRY_RUN": "1"},
        )
        self.assertEqual(run_res.returncode, 0, run_res.stderr)
        self.assertEqual(json.loads(run_res.stdout.strip())["resolved_route"], "settings_menu")

    def test_doctor_path_and_korean_formatting_distinguish_unrecorded_vs_failure(self):
        home = self.base / "doctor-home"
        box = home / "ilson"
        cli = self._prepare_box(home, box, ready=False)
        local_bin = home / ".local" / "bin"
        local_bin.mkdir(parents=True, exist_ok=True)
        write_exec_script(local_bin / "ilson", "#!/bin/bash\necho ok\n")

        cmd_path = mdl.build_command_path(home, cli)
        parts = cmd_path.split(":")
        self.assertIn(str(local_bin), parts)
        self.assertIn(str(cli.parent), parts)
        self.assertIn("/opt/homebrew/bin", parts)
        self.assertIn("/usr/local/bin", parts)
        self.assertIn("/usr/bin", parts)

        # Symlinked user .local/bin must be skipped for PATH safety.
        sym_home = self.base / "sym-home"
        (sym_home / ".local").mkdir(parents=True, exist_ok=True)
        real_bin = self.base / "outside-bin"
        real_bin.mkdir(parents=True, exist_ok=True)
        (sym_home / ".local" / "bin").symlink_to(real_bin)
        sym_path_parts = mdl.build_command_path(sym_home, cli).split(":")
        self.assertNotIn(str(sym_home / ".local" / "bin"), sym_path_parts)

        # Real offline doctor --install against empty synthetic home -> unrecorded, no raw JSON shown.
        rc_real, out_real = mdl.CommandRunner().run_cli(ROOT / "ilson", box, home, "doctor")
        kind_real, title_real, msg_real = mdl.format_doctor_result(rc_real, out_real)
        self.assertEqual(kind_real, "unrecorded")
        self.assertEqual(title_real, "설치 진단 기록 없음")
        self.assertNotIn('"run_id"', msg_real)
        self.assertNotIn("{", msg_real)
        self.assertIn("다음 조치:", msg_real)

        # Explicit failure JSON -> classified as error, no raw JSON, shows Korean cause and next step.
        fail_payload = (
            "일손 설치 점검 · full-mac · ILSON-DIAG-1\n"
            + json.dumps(
                {
                    "run_id": "20261214-001",
                    "status": "failed",
                    "log_status": "ok",
                    "exit_code": 1,
                    "first_failure": {"step": "claude", "message": "로그인 확인 필요"},
                    "current": "ok",
                    "vault_exists": True,
                    "steps": {"claude": {"status": "failed"}},
                },
                ensure_ascii=False,
            )
        )
        kind_fail, title_fail, msg_fail = mdl.format_doctor_result(1, fail_payload)
        self.assertEqual(kind_fail, "error")
        self.assertEqual(title_fail, "설치 진단 실패")
        self.assertNotIn('"run_id"', msg_fail)
        self.assertNotIn("{", msg_fail)
        self.assertIn("claude - 로그인 확인 필요", msg_fail)
        self.assertIn("다음 조치:", msg_fail)

        # Success JSON -> classified as ok, no raw JSON.
        ok_payload = json.dumps(
            {
                "run_id": "20261214-002",
                "status": "pass",
                "log_status": "ok",
                "exit_code": 0,
                "first_failure": None,
                "current": "ok",
                "vault_exists": True,
                "steps": {"cli": {"status": "pass"}},
            },
            ensure_ascii=False,
        )
        kind_ok, title_ok, msg_ok = mdl.format_doctor_result(0, ok_payload)
        self.assertEqual(kind_ok, "ok")
        self.assertEqual(title_ok, "설치 진단 결과")
        self.assertNotIn("{", msg_ok)
        self.assertIn("정상", msg_ok)

        # Controller distinguishes unrecorded (show_info) vs failure (show_error).
        ui = FakeUI(
            menu_choices=["doctor", "doctor", None],
            info_choices=["메뉴로"],
            error_choices=["메뉴로"],
        )
        runner = RecordingRunner([(rc_real, out_real), (1, fail_payload)])
        ctrl = mdl.LauncherController(box_home=box, cli_path=cli, user_home=home, ui=ui, runner=runner)
        self.assertEqual(ctrl.run(mode="launch"), 0)
        info_events = [e for e in ui.events if e[0] == "show_info"]
        err_events = [e for e in ui.events if e[0] == "show_error"]
        self.assertEqual(len(info_events), 1)
        self.assertEqual(info_events[0][1], "설치 진단 기록 없음")
        self.assertEqual(len(err_events), 1)
        self.assertEqual(err_events[0][1], "설치 진단 실패")

    def test_menu_labels_are_concise_without_cli_command_strings(self):
        self.assertEqual(set(mdl.ACTION_LABELS.keys()), set(mdl.ALLOWED_ACTIONS))
        self.assertEqual(len(mdl.LABEL_TO_ACTION), len(mdl.ALLOWED_ACTIONS))
        for label in mdl.ACTION_LABELS.values():
            self.assertNotIn("ilson ", label)
            self.assertNotIn("doctor --install", label)
            self.assertNotIn("(", label)
            self.assertNotIn(")", label)


if __name__ == "__main__":
    unittest.main()

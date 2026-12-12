"""Integration tests for the ECC 1-4 Harness port into ilson-box (macOS + Windows)."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
HARNESS_DIR = ROOT / "tools" / "ecc-harness"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _isolated_env(home: Path, **extra: str) -> dict:
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env["ILSON_HOME"] = str(home / "ilson")
    env["ILSON_COURSE_STATE"] = str(home / ".ilson-course")
    env["ILSON_COURSE_VAULT"] = str(home / "vault")
    env["ECC_INSTINCT_ROOT"] = str(home / "instincts")
    env["ECC_CHECKPOINT_ROOT"] = str(home / "checkpoints")
    env["ECC_CONFIG_PATH"] = str(home / "ecc-config.json")
    env.pop("ECC_HOOK_PROFILE", None)
    env.pop("ECC_DISABLED_HOOKS", None)
    env.update(extra)
    return env


class TestEccHarnessIlsonCliIntegration(unittest.TestCase):
    def test_full_mac_ilson_cli_forwards_help_and_safe_commands(self) -> None:
        ilson_bin = ROOT / "ilson"
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            env = _isolated_env(home)

            # Top-level usage includes ECC subcommands without dropping existing lines
            res_usage = subprocess.run(
                ["bash", str(ilson_bin), "--help"],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(res_usage.returncode, 0, res_usage.stderr)
            for token in ("setup", "doctor", "cloud", "shield", "instinct", "eval", "hooks"):
                self.assertIn(token, res_usage.stdout)

            # Subcommand --help forwards to each ECC script's own argparse help
            for subcmd, marker in (
                ("shield", "scan"),
                ("instinct", "record"),
                ("eval", "validate"),
                ("hooks", "--dry-run"),
            ):
                with self.subTest(subcmd=subcmd):
                    res = subprocess.run(
                        ["bash", str(ilson_bin), subcmd, "--help"],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                    self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                    self.assertIn(marker, res.stdout)

            # ./ilson eval validate works on both built-in suites
            for suite_name in ("ecc_harness_smoke.eval.json", "skill_quality_template.eval.json"):
                res_val = subprocess.run(
                    ["bash", str(ilson_bin), "eval", "validate", str(HARNESS_DIR / "evals" / suite_name)],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(res_val.returncode, 0, res_val.stdout + res_val.stderr)

            # ./ilson hooks with no args defaults safely to --status (0 writes, never creates ~/.claude/settings.json)
            res_hooks_default = subprocess.run(
                ["bash", str(ilson_bin), "hooks"],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(res_hooks_default.returncode, 0, res_hooks_default.stdout + res_hooks_default.stderr)
            self.assertFalse((home / ".claude" / "settings.json").exists())

            # ./ilson hooks --dry-run uses isolated temp settings and performs 0 writes
            settings_path = home / "isolated-settings.json"
            settings_path.write_text('{"hooks": {}}\n', encoding="utf-8")
            res_hooks_dry = subprocess.run(
                [
                    "bash",
                    str(ilson_bin),
                    "hooks",
                    "--dry-run",
                    "--settings",
                    str(settings_path),
                    "--harness-dir",
                    str(HARNESS_DIR),
                    "--json",
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(res_hooks_dry.returncode, 0, res_hooks_dry.stdout + res_hooks_dry.stderr)
            dry_data = json.loads(res_hooks_dry.stdout)
            self.assertEqual(dry_data["writes"], 0)
            self.assertEqual(settings_path.read_text(encoding="utf-8"), '{"hooks": {}}\n')

            # ./ilson shield scan (read-only) & ./ilson instinct status work without license
            proj = home / "proj"
            proj.mkdir()
            (proj / "CLAUDE.md").write_text("# Safe rules\n", encoding="utf-8")
            res_scan = subprocess.run(
                [
                    "bash",
                    str(ilson_bin),
                    "shield",
                    "scan",
                    "--no-default-discovery",
                    "--project-dir",
                    str(proj),
                    "--format",
                    "json",
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(res_scan.returncode, 0, res_scan.stdout + res_scan.stderr)
            self.assertEqual(json.loads(res_scan.stdout)["schema_version"], 1)

            res_inst = subprocess.run(
                ["bash", str(ilson_bin), "instinct", "status", "--cwd", str(proj), "--json"],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(res_inst.returncode, 0, res_inst.stdout + res_inst.stderr)
            self.assertIn("project", json.loads(res_inst.stdout))


class TestEccHarnessCourseIntegration(unittest.TestCase):
    def test_course_ilson_routing_repo_fallback_and_installed_bundle(self) -> None:
        pack = _load_module("ecc_test_pack_course", ROOT / "course/pack_course.py")
        payload = _load_module("ecc_test_install_payload", ROOT / "course/install_payload.py")

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            env = _isolated_env(home)

            # 1. Direct repo checkout course/ilson.py fallback to tools/ecc-harness/
            for subcmd, marker in (
                ("shield", "scan"),
                ("instinct", "record"),
                ("eval", "validate"),
                ("hooks", "--dry-run"),
            ):
                with self.subTest(mode="repo", subcmd=subcmd):
                    res = subprocess.run(
                        [sys.executable, "-X", "utf8", str(ROOT / "course/ilson.py"), subcmd, "--help"],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                    self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                    self.assertIn(marker, res.stdout)

            # 2. Installed course bundle resolves lib/ecc_harness/<script>.py self-contained
            bundle_root = home / "course-install"
            lib_dir = bundle_root / "lib"
            lib_dir.mkdir(parents=True)
            files = pack.build_files()
            payload.install(lib_dir, files)

            self.assertTrue((lib_dir / "ecc_harness" / "shield.py").is_file())
            self.assertTrue((lib_dir / "ecc_harness" / "evals" / "ecc_harness_smoke.eval.json").is_file())

            installed_cli = lib_dir / "ilson.py"
            res_val = subprocess.run(
                [
                    sys.executable,
                    "-X",
                    "utf8",
                    str(installed_cli),
                    "eval",
                    "validate",
                    str(lib_dir / "ecc_harness" / "evals" / "ecc_harness_smoke.eval.json"),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(res_val.returncode, 0, res_val.stdout + res_val.stderr)

            # Default `hooks` in installed course bundle -> --status (0 writes)
            res_hooks = subprocess.run(
                [sys.executable, "-X", "utf8", str(installed_cli), "hooks"],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(res_hooks.returncode, 0, res_hooks.stdout + res_hooks.stderr)
            self.assertFalse((home / ".claude" / "settings.json").exists())

            # Course shield scan works without license
            proj = home / "course-proj"
            proj.mkdir()
            (proj / "CLAUDE.md").write_text("# Course safe rules\n", encoding="utf-8")
            res_shield = subprocess.run(
                [
                    sys.executable,
                    "-X",
                    "utf8",
                    str(installed_cli),
                    "shield",
                    "scan",
                    "--no-default-discovery",
                    "--project-dir",
                    str(proj),
                    "--format",
                    "json",
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(res_shield.returncode, 0, res_shield.stdout + res_shield.stderr)
            self.assertEqual(json.loads(res_shield.stdout)["schema_version"], 1)


class TestEccHarnessUpdateAllowlistAndPublicSafety(unittest.TestCase):
    def test_update_py_allowlist_positive_and_negative_cases(self) -> None:
        updater = _load_module("ecc_test_updater", ROOT / "tools/update.py")

        allowed_paths = (
            "tools/ecc-harness/__init__.py",
            "tools/ecc-harness/redact.py",
            "tools/ecc-harness/profiles.py",
            "tools/ecc-harness/shield.py",
            "tools/ecc-harness/instinct.py",
            "tools/ecc-harness/context_gate.py",
            "tools/ecc-harness/install_hooks.py",
            "tools/ecc-harness/eval_harness.py",
            "tools/ecc-harness/README.md",
            "tools/ecc-harness/evals/ecc_harness_smoke.eval.json",
            "tools/ecc-harness/evals/skill_quality_template.eval.json",
        )
        for path in allowed_paths:
            with self.subTest(allowed=path):
                self.assertTrue(updater.allowed("cli", path))
                self.assertFalse(updater.allowed("box", path))

        blocked_paths = (
            "tools/ecc-harness/test_ecc_harness.py",
            "tools/ecc-harness/test_anything.py",
            "tools/ecc-harness/evals/evil.py",
            "tools/ecc-harness/evals/sub/a.json",
            "tools/ecc-harness/sub/module.py",
            "tools/ecc-harness/../update.py",
            "tools/ecc-harness/.env",
            "tools/ecc-harness/.env.local",
            "tools/ecc-harness/settings.json",
            "tools/ecc-harness/settings.local.json",
            "tools/ecc-harness/state/x.py",
            "tools/ecc-harness/vault/x.py",
            "tools/ecc-harness/shell.sh",
            "tools/ecc-harness\\shield.py",
            "/tools/ecc-harness/shield.py",
        )
        for path in blocked_paths:
            with self.subTest(blocked=path):
                self.assertFalse(updater.allowed("cli", path))
                self.assertFalse(updater.allowed("box", path))

    def test_shipped_ecc_files_pass_check_public_hard_and_soft_patterns(self) -> None:
        cp = _load_module("ecc_test_check_public", ROOT / "tools/check_public.py")
        updater = _load_module("ecc_test_updater_cp", ROOT / "tools/update.py")
        shipped = [
            p
            for p in sorted(HARNESS_DIR.rglob("*"))
            if p.is_file() and updater.allowed("cli", p.relative_to(ROOT).as_posix())
        ]
        self.assertEqual(len(shipped), 11)
        for path in shipped:
            data = path.read_bytes()
            rel = path.relative_to(ROOT).as_posix()
            self.assertEqual(cp.hits(cp.HARD, data), [], f"HARD pattern hit in {rel}")
            self.assertEqual(cp.hits(cp.SOFT, data), [], f"SOFT pattern hit in {rel}")


class TestEccHarnessEvalSuites(unittest.TestCase):
    def test_builtin_eval_suites_validate_and_pass_thresholds(self) -> None:
        eval_script = HARNESS_DIR / "eval_harness.py"
        for suite_name in ("ecc_harness_smoke.eval.json", "skill_quality_template.eval.json"):
            suite_path = HARNESS_DIR / "evals" / suite_name
            with self.subTest(suite=suite_name):
                res_val = subprocess.run(
                    [sys.executable, "-B", str(eval_script), "validate", str(suite_path)],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(res_val.returncode, 0, res_val.stdout + res_val.stderr)

                res_run = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        str(eval_script),
                        "run",
                        str(suite_path),
                        "--trials",
                        "3",
                        "--k",
                        "3",
                        "--workers",
                        "4",
                        "--fail-on-threshold",
                        "--format",
                        "json",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(res_run.returncode, 0, res_run.stdout + res_run.stderr)
                report = json.loads(res_run.stdout)
                self.assertTrue(report["passed"], report)
                self.assertEqual(report["mean_pass_at_k"], 1.0)
                self.assertEqual(report["mean_pass_pow_k"], 1.0)
                self.assertTrue(all(c["passed"] for c in report["threshold_checks"]))


def load_tests(loader: unittest.TestLoader, tests: unittest.TestSuite, pattern: str):
    """Also include the full tools/ecc-harness/test_ecc_harness.py suite."""
    ecc_test_mod = _load_module("ecc_harness_unit_suite", HARNESS_DIR / "test_ecc_harness.py")
    suite = unittest.TestSuite()
    suite.addTests(tests)
    suite.addTests(loader.loadTestsFromModule(ecc_test_mod))
    return suite


if __name__ == "__main__":
    unittest.main()

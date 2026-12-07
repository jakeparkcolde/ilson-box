"""Comprehensive unit & integration tests for ilson-autosave (macOS + Windows)."""
from __future__ import annotations

import base64
import contextlib
from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
import os
from pathlib import Path
import plistlib
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
LIB_DIR = ROOT / "template" / "lib"
if str(LIB_DIR) not in sys.path:
    sys.path.insert(0, str(LIB_DIR))

import autosave  # noqa: E402

NOW = datetime(2026, 12, 7, 8, 30, 0, tzinfo=timezone.utc)


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    run_env = os.environ.copy()
    run_env["GIT_TERMINAL_PROMPT"] = "0"
    if env:
        run_env.update(env)
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        env=run_env,
        capture_output=True,
        text=True,
        check=False,
    )


def _init_repo(
    path: Path,
    *,
    with_initial_commit: bool = True,
    configure_user: bool = True,
) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    res = _git(path, "init", "-b", "main")
    if res.returncode != 0:
        res = _git(path, "init")
        assert res.returncode == 0, res.stderr
        _git(path, "symbolic-ref", "HEAD", "refs/heads/main")
    if configure_user:
        _git(path, "config", "user.name", "Test Author")
        _git(path, "config", "user.email", "@".join(("tester", "example.invalid")))
    if with_initial_commit:
        (path / "README.md").write_text("# Demo Project\n", encoding="utf-8")
        assert _git(path, "add", "README.md").returncode == 0
        c_args = []
        if not configure_user:
            c_args = ["-c", "user.name=Init", "-c", "user.email=" + "@".join(("init", "example.invalid"))]
        assert _git(path, *c_args, "commit", "-m", "initial").returncode == 0
    return path


def _synthetic_secrets() -> list[tuple[str, str]]:
    """Construct synthetic secret values dynamically so this test file stays check_public clean."""
    return [
        ("private_key", "-----" + "BEGIN RSA " + "PRIVATE KEY" + "-----\nabc123\n"),
        ("anthropic_api_key", "sk-" + "ant-" + "api03-" + "A" * 24),
        ("openai_api_key", "sk-" + "proj-" + "B" * 28),
        ("github_token", "gh" + "p_" + "C" * 36),
        ("github_token", "github_" + "pat_" + "11" + "D" * 26),
        ("aws_access_key", "AK" + "IA" + "0123456789ABCDEF"),
        ("google_api_key", "AI" + "za" + "Sy" + "E" * 33),
        ("slack_token", "xox" + "b-" + "1234567890-" + "F" * 16),
        ("telegram_bot_token", "123456789" + ":AA" + "G" * 33),
        ("supabase_secret", "sb_" + "secret_" + "H" * 24),
        ("supabase_secret", "sb" + "p_" + "J" * 28),
        ("jwt_token", "eyJ" + "hbGciOiJIUzI1NiJ9." + "eyJ" + "zdWIiOiIxMjM0NTY3ODkwIn0." + "SflKxwRJSMeKKF2QT4fwpMeJf36POk6y"),
        ("bearer_token", "Authorization: Bear" + "er " + "K" * 28),
        ("url_credentials", "https://" + "dbuser" + ":" + "supersecret99" + "@" + "db.example.invalid/app"),
    ]


class TestSecretAndSafetyScanner(unittest.TestCase):
    def test_all_secret_patterns_detected_and_never_leaked_in_output(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td) / "repo")
            for expected_rule, raw_secret in _synthetic_secrets():
                with self.subTest(rule=expected_rule):
                    target = repo / "config.txt"
                    target.write_text(f"value = {raw_secret}\n", encoding="utf-8")

                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        rc = autosave.main(["check", "--repo", str(repo), "--json"])
                    self.assertEqual(rc, 2)
                    raw_json = out.getvalue()
                    self.assertNotIn(raw_secret, raw_json)
                    data = json.loads(raw_json)
                    self.assertFalse(data["ok"])
                    self.assertTrue(
                        any(expected_rule in (b.get("rules") or []) for b in data["blocking_issues"]),
                        data["blocking_issues"],
                    )

                    # Human output must also never leak the secret value
                    out_human = io.StringIO()
                    with contextlib.redirect_stdout(out_human):
                        rc_h = autosave.main(["check", "--repo", str(repo)])
                    self.assertEqual(rc_h, 2)
                    self.assertNotIn(raw_secret, out_human.getvalue())
                    self.assertIn(expected_rule, out_human.getvalue())

    def test_utf16_secret_detected(self) -> None:
        secret = "gh" + "p_" + "Z" * 36
        encoded = ("token=" + secret).encode("utf-16")
        rules = autosave.scan_bytes_for_secrets(encoded)
        self.assertIn("github_token", rules)

    def test_blocked_paths_size_limit_and_symlink_escape(self) -> None:
        blocked_samples = (
            ".env",
            ".env.local",
            "sub/.env.production",
            "certs/server.pem",
            "tls/private.key",
            "a.p12",
            "b.pfx",
            "store.jks",
            "ssh/id_rsa",
            "ssh/id_ed25519",
            "credentials.json",
            ".credentials/oauth.json",
            "secrets/prod.yaml",
            "box.serial",
            "box.serial.short",
            "state/cloud-runner.json",
            "state/sns-tokens.json",
            "pairing.json",
            "node_modules/pkg/index.js",
            ".venv/lib/site.py",
            "venv/bin/activate",
            "pkg/__pycache__/mod.cpython-39.pyc",
            ".pytest_cache/v/cache/nodeids",
            ".DS_Store",
            "Thumbs.db",
        )
        for rel in blocked_samples:
            with self.subTest(rel=rel):
                self.assertIsNotNone(autosave.check_blocked_path(rel))

        for safe in ("src/app.py", "README.md", "docs/env-guide.md", "tests/test_env.py"):
            with self.subTest(safe=safe):
                self.assertIsNone(autosave.check_blocked_path(safe))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            outside = root / "outside.txt"
            outside.write_text("outside secret data\n", encoding="utf-8")
            repo = _init_repo(root / "repo")

            # > 10 MiB file blocked with size_limit
            big = repo / "big.bin"
            big.write_bytes(b"a" * (autosave.MAX_FILE_BYTES + 1))
            res_big = autosave._scan_working_file(repo, "big.bin")
            self.assertIsNotNone(res_big)
            self.assertEqual(res_big["reason"], "size_limit")

            # Exactly 10 MiB passes size limit
            exact = repo / "exact.bin"
            exact.write_bytes(b"a" * autosave.MAX_FILE_BYTES)
            self.assertIsNone(autosave._scan_working_file(repo, "exact.bin"))

            # Symlink escaping repo blocked with symlink_escape
            escape_link = repo / "escape.txt"
            os.symlink(outside, escape_link)
            res_esc = autosave._scan_working_file(repo, "escape.txt")
            self.assertIsNotNone(res_esc)
            self.assertEqual(res_esc["reason"], "symlink_escape")

            # Symlink inside repo pointing to safe file allowed
            in_link = repo / "readme_link.md"
            os.symlink("README.md", in_link)
            self.assertIsNone(autosave._scan_working_file(repo, "readme_link.md"))

            # Symlink inside repo pointing to .env blocked
            (repo / ".env").write_text("FOO=bar\n", encoding="utf-8")
            env_link = repo / "env_alias.txt"
            os.symlink(".env", env_link)
            res_env_link = autosave._scan_working_file(repo, "env_alias.txt")
            self.assertIsNotNone(res_env_link)
            self.assertEqual(res_env_link["reason"], "blocked_path")


class TestSafeCommit(unittest.TestCase):
    def test_commit_dry_run_happy_path_and_auto_exclude(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td) / "repo")
            head_before = _git(repo, "rev-parse", "HEAD").stdout.strip()

            (repo / "notes.md").write_text("hello world\n", encoding="utf-8")
            (repo / ".env").write_text("LOCAL_PORT=3000\n", encoding="utf-8")
            (repo / "node_modules").mkdir()
            (repo / "node_modules" / "x.js").write_text("module.exports = 1;\n", encoding="utf-8")

            # Dry run makes 0 git mutations
            dry = autosave.cmd_commit(repo, dry_run=True, now=NOW)
            self.assertTrue(dry["ok"])
            self.assertTrue(dry["dry_run"])
            self.assertFalse(dry["committed"])
            self.assertEqual(dry["files"], ["notes.md"])
            self.assertIn("chore(autosave): 변경 1개 파일 저장", dry["message"])
            self.assertEqual(_git(repo, "rev-parse", "HEAD").stdout.strip(), head_before)

            # Actual commit includes only safe file, leaves .env & node_modules uncommitted
            committed = autosave.cmd_commit(repo, now=NOW)
            self.assertTrue(committed["ok"])
            self.assertTrue(committed["committed"])
            self.assertEqual(committed["files"], ["notes.md"])
            self.assertNotEqual(committed["sha"], head_before)
            committed_tree = _git(repo, "ls-tree", "-r", "--name-only", "HEAD").stdout.splitlines()
            self.assertIn("notes.md", committed_tree)
            self.assertNotIn(".env", committed_tree)
            self.assertNotIn("node_modules/x.js", committed_tree)

    def test_commit_fails_closed_on_staged_blocked_and_unstaged_secret(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td) / "repo")
            head_before = _git(repo, "rev-parse", "HEAD").stdout.strip()

            # 1. Manually staged .env -> fail-closed exit 2, 0 commits
            (repo / ".env").write_text("PORT=8080\n", encoding="utf-8")
            assert _git(repo, "add", "-f", ".env").returncode == 0
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = autosave.main(["commit", "--repo", str(repo), "-m", "bad"])
            self.assertEqual(rc, 2)
            self.assertEqual(_git(repo, "rev-parse", "HEAD").stdout.strip(), head_before)
            assert _git(repo, "reset", "HEAD", "--", ".env").returncode == 0
            (repo / ".env").unlink()

            # 2. Unstaged candidate with secret -> fail-closed exit 2, 0 commits, 0 secret leak
            secret_val = "sk-" + "ant-" + "api03-" + "Q" * 24
            (repo / "leak.py").write_text(f'KEY = "{secret_val}"\n', encoding="utf-8")
            (repo / "clean.py").write_text("X = 1\n", encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc2 = autosave.main(["commit", "--repo", str(repo), "--json"])
            self.assertEqual(rc2, 2)
            self.assertNotIn(secret_val, out.getvalue())
            self.assertEqual(_git(repo, "rev-parse", "HEAD").stdout.strip(), head_before)
            # Ensure clean.py was NOT staged either (0 git mutations!)
            self.assertEqual(_git(repo, "diff", "--cached", "--name-only").stdout.strip(), "")

    def test_commit_blocks_in_progress_git_operations(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td) / "repo")
            (repo / "a.txt").write_text("ok\n", encoding="utf-8")
            git_dir = repo / ".git"
            for marker in ("MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD", "BISECT_LOG"):
                with self.subTest(marker=marker):
                    mpath = git_dir / marker
                    mpath.write_text("deadbeef\n", encoding="utf-8")
                    try:
                        with self.assertRaises(autosave.AutosaveBlockedError) as ctx:
                            autosave.cmd_commit(repo)
                        self.assertEqual(ctx.exception.payload.get("reason"), "git_operation_in_progress")
                        self.assertEqual(ctx.exception.payload.get("operation"), marker)
                    finally:
                        mpath.unlink()

    def test_commit_fallback_author_when_unset_without_mutating_git_config(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            repo = _init_repo(root / "repo", with_initial_commit=True, configure_user=False)
            (repo / "hello.txt").write_text("hi\n", encoding="utf-8")
            fake_home = root / "empty-home"
            fake_home.mkdir()
            env_patch = {
                "HOME": str(fake_home),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": str(fake_home / ".gitconfig"),
            }
            old_env = os.environ.copy()
            try:
                os.environ.update(env_patch)
                res = autosave.cmd_commit(repo, message="test fallback", now=NOW)
                self.assertTrue(res["committed"])
                author = _git(repo, "log", "-1", "--format=%an <%ae>").stdout.strip()
                expected_email = "@".join(("autosave", "local.invalid"))
                self.assertEqual(author, f"Ilson User <{expected_email}>")
                # Repo local config must remain unset
                self.assertNotEqual(_git(repo, "config", "--local", "--get", "user.name").returncode, 0)
                self.assertNotEqual(_git(repo, "config", "--local", "--get", "user.email").returncode, 0)
            finally:
                os.environ.clear()
                os.environ.update(old_env)

    def test_git_push_is_strictly_forbidden(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td) / "repo")
            with self.assertRaises(autosave.AutosaveError):
                autosave._run_git(repo, ["push", "origin", "main"])


class TestShadowSnapshotListAndRestore(unittest.TestCase):
    def test_snapshot_isolates_live_index_and_head_and_deduplicates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td) / "demo-project")
            head_before = _git(repo, "rev-parse", "HEAD").stdout.strip()

            # Stage one file in live index, modify README, create untracked safe + secret + .env + >10MB
            (repo / "staged.txt").write_text("staged v1\n", encoding="utf-8")
            assert _git(repo, "add", "staged.txt").returncode == 0
            (repo / "README.md").write_text("# Updated\n", encoding="utf-8")
            (repo / "untracked.txt").write_text("untracked v1\n", encoding="utf-8")
            (repo / ".env").write_text("KEY=123\n", encoding="utf-8")
            secret_tok = "gh" + "o_" + "M" * 36
            (repo / "leaked.py").write_text(f"T = '{secret_tok}'\n", encoding="utf-8")
            (repo / "huge.bin").write_bytes(b"x" * (autosave.MAX_FILE_BYTES + 10))

            index_bytes_before = (repo / ".git" / "index").read_bytes()

            # Dry-run creates nothing
            dry = autosave.cmd_snapshot(repo, dry_run=True, now=NOW)
            self.assertTrue(dry["dry_run"])
            self.assertFalse(dry["created"])
            self.assertEqual(autosave._list_autosave_refs(repo), [])

            # Real snapshot
            snap = autosave.cmd_snapshot(repo, if_changed=True, now=NOW)
            self.assertTrue(snap["ok"])
            self.assertTrue(snap["created"])
            self.assertFalse(snap["skipped_unchanged"])
            self.assertTrue(snap["ref"].startswith("refs/heads/wip/auto-save/20261207-"))

            # Verify 100% isolation of HEAD, live .git/index, and working tree
            self.assertEqual(_git(repo, "rev-parse", "HEAD").stdout.strip(), head_before)
            self.assertEqual(_git(repo, "symbolic-ref", "--short", "HEAD").stdout.strip(), "main")
            self.assertEqual((repo / ".git" / "index").read_bytes(), index_bytes_before)
            self.assertEqual(_git(repo, "diff", "--cached", "--name-only").stdout.strip(), "staged.txt")

            # Verify snapshot tree contents: safe files IN, blocked/secret/large files OUT
            snap_files = set(_git(repo, "ls-tree", "-r", "--name-only", snap["ref"]).stdout.splitlines())
            self.assertEqual(snap_files, {"README.md", "staged.txt", "untracked.txt"})
            self.assertNotIn(".env", snap_files)
            self.assertNotIn("leaked.py", snap_files)
            self.assertNotIn("huge.bin", snap_files)
            # Skipped list must not contain raw secret
            self.assertNotIn(secret_tok, json.dumps(snap))

            # --if-changed second call skips unchanged with 0 new commits
            snap2 = autosave.cmd_snapshot(repo, if_changed=True, now=NOW + timedelta(minutes=10))
            self.assertTrue(snap2["ok"])
            self.assertFalse(snap2["created"])
            self.assertTrue(snap2["skipped_unchanged"])
            self.assertEqual(snap2["sha"], snap["sha"])

            # Edit safe file -> new snapshot chains parent to previous snapshot
            (repo / "untracked.txt").write_text("untracked v2\n", encoding="utf-8")
            snap3 = autosave.cmd_snapshot(repo, if_changed=True, now=NOW + timedelta(minutes=20))
            self.assertTrue(snap3["created"])
            self.assertEqual(snap3["parent"], snap["sha"])
            self.assertNotEqual(snap3["sha"], snap["sha"])

            # Delete tracked README.md from working tree -> snapshot reflects deletion
            (repo / "README.md").unlink()
            snap4 = autosave.cmd_snapshot(repo, if_changed=True, now=NOW + timedelta(minutes=30))
            self.assertTrue(snap4["created"])
            snap4_files = set(_git(repo, "ls-tree", "-r", "--name-only", snap4["ref"]).stdout.splitlines())
            self.assertNotIn("README.md", snap4_files)

            # list returns all snapshots on the ref
            listed = autosave.list_snapshots(repo, limit=10)
            self.assertGreaterEqual(len(listed["snapshots"]), 3)
            self.assertEqual(listed["snapshots"][0]["sha"], snap4["sha"])

    def test_snapshot_max_refs_pruning_and_unborn_repo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            # 1. Multi-day pruning beyond max_refs=7
            repo = _init_repo(root / "prune-repo")
            for day in range(9):
                (repo / "counter.txt").write_text(f"day {day}\n", encoding="utf-8")
                res = autosave.cmd_snapshot(
                    repo,
                    if_changed=True,
                    max_refs=7,
                    now=NOW + timedelta(days=day),
                )
                self.assertTrue(res["created"])
            refs = autosave._list_autosave_refs(repo)
            self.assertEqual(len(refs), 7)
            ref_names = sorted(r["ref"] for r in refs)
            # First two days (20261207, 20261208) pruned; 20261209..20261215 kept
            self.assertTrue(ref_names[0].startswith("refs/heads/wip/auto-save/20261209-"))
            self.assertTrue(ref_names[-1].startswith("refs/heads/wip/auto-save/20261215-"))

            # 2. Unborn repo (0 commits on main)
            unborn = _init_repo(root / "한글 저장소", with_initial_commit=False)
            empty_res = autosave.cmd_snapshot(unborn, if_changed=True, now=NOW)
            self.assertFalse(empty_res["created"])
            self.assertTrue(empty_res["skipped_unchanged"])

            (unborn / "first.txt").write_text("born!\n", encoding="utf-8")
            born_res = autosave.cmd_snapshot(unborn, if_changed=True, now=NOW)
            self.assertTrue(born_res["created"])
            self.assertIsNone(born_res["parent"])
            # HEAD is still unborn!
            self.assertNotEqual(_git(unborn, "rev-parse", "--verify", "HEAD^{commit}").returncode, 0)
            self.assertEqual(
                _git(unborn, "ls-tree", "-r", "--name-only", born_res["ref"]).stdout.strip(),
                "first.txt",
            )

    def test_restore_dry_run_apply_with_pre_snapshot_and_path_traversal_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            outside = root / "outside.txt"
            outside.write_text("do not touch\n", encoding="utf-8")
            repo = _init_repo(root / "restore-repo")
            head_before = _git(repo, "rev-parse", "HEAD").stdout.strip()

            (repo / "app.py").write_text("VERSION = 1\n", encoding="utf-8")
            snap1 = autosave.cmd_snapshot(repo, now=NOW)
            self.assertTrue(snap1["created"])

            # Mutate app.py in working tree
            (repo / "app.py").write_text("VERSION = 2\n", encoding="utf-8")

            # 1. Default dry-run shows diff and does NOT modify app.py
            preview = autosave.cmd_restore(snap1["sha"], repo_dir=repo, file_path="app.py", apply_restore=False)
            self.assertTrue(preview["dry_run"])
            self.assertFalse(preview["applied"])
            self.assertEqual(preview["would_change_count"], 1)
            self.assertIn("-VERSION = 2", preview["diffs"]["app.py"])
            self.assertIn("+VERSION = 1", preview["diffs"]["app.py"])
            self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "VERSION = 2\n")

            # 2. --apply creates pre-restore safety snapshot FIRST, then restores app.py
            applied = autosave.cmd_restore(
                snap1["sha"],
                repo_dir=repo,
                file_path="app.py",
                apply_restore=True,
                now=NOW + timedelta(minutes=5),
            )
            self.assertTrue(applied["applied"])
            self.assertEqual(applied["restored"], ["app.py"])
            self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "VERSION = 1\n")
            self.assertEqual(_git(repo, "rev-parse", "HEAD").stdout.strip(), head_before)

            # Verify pre-restore safety snapshot captured VERSION = 2!
            pre_sha = applied["pre_restore_snapshot"]["sha"]
            self.assertTrue(pre_sha)
            pre_content = _git(repo, "show", f"{pre_sha}:app.py").stdout
            self.assertEqual(pre_content, "VERSION = 2\n")

            # 3. Path traversal, absolute path, flag ref, and symlink escape rejected
            for bad_path in ("../outside.txt", "/etc/passwd", "C:\\Windows\\win.ini", "a/../b"):
                with self.subTest(bad_path=bad_path):
                    with self.assertRaises(autosave.AutosaveBlockedError):
                        autosave.cmd_restore(snap1["sha"], repo_dir=repo, file_path=bad_path)

            with self.assertRaises(autosave.AutosaveBlockedError):
                autosave.cmd_restore("--evil-flag", repo_dir=repo)

            os.symlink(outside, repo / "badlink.txt")
            with self.assertRaises(autosave.AutosaveBlockedError):
                autosave.cmd_restore(snap1["sha"], repo_dir=repo, file_path="badlink.txt")


class TestCrossPlatformScheduler(unittest.TestCase):
    def test_macos_launchd_on_status_off_and_sandbox_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            home = root / "ilson-home"
            agents_dir = root / "LaunchAgents"
            repo1 = _init_repo(root / "repo-one")
            repo2 = _init_repo(root / "한글 프로젝트")

            calls: list[list[str]] = []

            def fake_runner(cmd: list[str]) -> tuple[int, str, str]:
                calls.append(list(cmd))
                return 0, "", ""

            # Turn on for repo1 (every 30 min)
            res_on1 = autosave.cmd_on(
                home,
                repo_dir=repo1,
                every_minutes=30,
                platform_name="darwin",
                launch_agents_dir=agents_dir,
                python_exe="/usr/bin/python3",
                script_path=LIB_DIR / "autosave.py",
                command_runner=fake_runner,
                now=NOW,
            )
            self.assertTrue(res_on1["ok"])
            self.assertTrue(res_on1["enabled"])
            self.assertEqual(res_on1["every_minutes"], 30)
            self.assertEqual(res_on1["repos"], [str(repo1)])

            plist_path = agents_dir / f"{autosave.MAC_SCHEDULE_LABEL}.plist"
            self.assertTrue(plist_path.is_file())
            plist_data = plistlib.loads(plist_path.read_bytes())
            self.assertEqual(plist_data["Label"], "com.ilson.autosave")
            self.assertEqual(plist_data["StartInterval"], 1800)
            self.assertFalse(plist_data["RunAtLoad"])
            self.assertTrue(plist_data["LowPriorityIO"])
            self.assertEqual(plist_data["Nice"], 15)
            self.assertEqual(plist_data["ProgramArguments"][-3:], ["--home", str(home), "run-scheduled"])

            # Verify 0600 permissions on state/autosave-repos.json
            state_path = home / "state" / "autosave-repos.json"
            self.assertEqual(stat.S_IMODE(state_path.stat().st_mode), 0o600)

            # Add repo2 (Korean path)
            res_on2 = autosave.cmd_on(
                home,
                repo_dir=repo2,
                every_minutes=60,
                platform_name="darwin",
                launch_agents_dir=agents_dir,
                python_exe="/usr/bin/python3",
                script_path=LIB_DIR / "autosave.py",
                command_runner=fake_runner,
                now=NOW,
            )
            self.assertEqual(len(res_on2["repos"]), 2)

            # Status reports enabled + 2 repos
            st = autosave.cmd_status(
                home,
                repo_dir=repo1,
                platform_name="darwin",
                launch_agents_dir=agents_dir,
                command_runner=fake_runner,
            )
            self.assertTrue(st["scheduler"]["enabled"])
            self.assertEqual(st["scheduler"]["every_minutes"], 60)
            self.assertEqual(len(st["scheduler"]["repos"]), 2)

            # Off for repo1 keeps repo2 & plist intact
            res_off1 = autosave.cmd_off(
                home,
                repo_dir=repo1,
                platform_name="darwin",
                launch_agents_dir=agents_dir,
                command_runner=fake_runner,
                now=NOW,
            )
            self.assertTrue(res_off1["enabled"])
            self.assertEqual(res_off1["repos"], [str(repo2)])
            self.assertTrue(plist_path.is_file())

            # Off for repo2 removes plist and disables scheduler
            res_off2 = autosave.cmd_off(
                home,
                repo_dir=repo2,
                platform_name="darwin",
                launch_agents_dir=agents_dir,
                command_runner=fake_runner,
                now=NOW,
            )
            self.assertFalse(res_off2["enabled"])
            self.assertEqual(res_off2["repos"], [])
            self.assertFalse(plist_path.exists())

            # Out-of-range interval rejected
            with self.assertRaises(autosave.AutosaveError):
                autosave.cmd_on(home, repo_dir=repo1, every_minutes=2, platform_name="darwin", launch_agents_dir=agents_dir, command_runner=fake_runner)
            with self.assertRaises(autosave.AutosaveError):
                autosave.cmd_on(home, repo_dir=repo1, every_minutes=2000, platform_name="darwin", launch_agents_dir=agents_dir, command_runner=fake_runner)

            # Sandbox box rejected for `on`
            sandbox_home = root / "sandbox-home"
            (sandbox_home / "state").mkdir(parents=True)
            (sandbox_home / "state" / "sandbox").write_text("1\n", encoding="utf-8")
            with self.assertRaises(autosave.AutosaveError):
                autosave.cmd_on(
                    sandbox_home,
                    repo_dir=repo1,
                    platform_name="darwin",
                    launch_agents_dir=agents_dir,
                    command_runner=fake_runner,
                )

    def test_windows_task_scheduler_ps_encoded_command_and_schtasks_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            home = root / "일손 홈"
            repo = _init_repo(root / "윈도우 프로젝트")

            # 1. PowerShell UTF-16LE -EncodedCommand happy path
            ps_calls: list[list[str]] = []

            def ps_ok_runner(cmd: list[str]) -> tuple[int, str, str]:
                ps_calls.append(list(cmd))
                return 0, "", ""

            res_on = autosave.cmd_on(
                home,
                repo_dir=repo,
                every_minutes=45,
                platform_name="windows",
                python_exe=r"C:\Python311\pythonw.exe",
                script_path=LIB_DIR / "autosave.py",
                command_runner=ps_ok_runner,
                now=NOW,
            )
            self.assertTrue(res_on["enabled"])
            self.assertEqual(res_on["target"], "IlsonAutoSave")
            self.assertEqual(ps_calls[0][0], "powershell.exe")
            self.assertIn("-EncodedCommand", ps_calls[0])
            encoded = ps_calls[0][ps_calls[0].index("-EncodedCommand") + 1]
            decoded_ps = base64.b64decode(encoded).decode("utf-16-le")
            self.assertIn("New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1)", decoded_ps)
            self.assertIn("-RepetitionInterval (New-TimeSpan -Minutes 45)", decoded_ps)
            self.assertIn("-StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries", decoded_ps)
            self.assertIn("IlsonAutoSave", decoded_ps)
            self.assertIn("pythonw.exe", decoded_ps)
            self.assertIn("run-scheduled", decoded_ps)
            self.assertIn("일손 홈", decoded_ps)

            # Status queries schtasks /Query
            st = autosave.cmd_status(home, repo_dir=repo, platform_name="windows", command_runner=ps_ok_runner)
            self.assertTrue(st["scheduler"]["enabled"])
            self.assertIn(["schtasks", "/Query", "/TN", "IlsonAutoSave"], ps_calls)

            # 2. PowerShell failure falls back to schtasks /Create /F /SC MINUTE /MO 60
            fb_calls: list[list[str]] = []

            def ps_fail_runner(cmd: list[str]) -> tuple[int, str, str]:
                fb_calls.append(list(cmd))
                if cmd[0] == "powershell.exe":
                    return 1, "", "powershell unavailable"
                return 0, "", ""

            res_fb = autosave.cmd_on(
                home,
                repo_dir=repo,
                every_minutes=60,
                platform_name="windows",
                python_exe=r"C:\Python311\pythonw.exe",
                script_path=LIB_DIR / "autosave.py",
                command_runner=ps_fail_runner,
                now=NOW,
            )
            self.assertTrue(res_fb["enabled"])
            self.assertEqual(len(fb_calls), 2)
            self.assertEqual(fb_calls[1][:8], ["schtasks", "/Create", "/F", "/SC", "MINUTE", "/MO", "60", "/TN"])
            self.assertEqual(fb_calls[1][8], "IlsonAutoSave")

            # Off deletes Windows task
            off_calls: list[list[str]] = []
            res_off = autosave.cmd_off(
                home,
                remove_all=True,
                platform_name="windows",
                command_runner=lambda c: (off_calls.append(list(c)) or (0, "", "")),
            )
            self.assertFalse(res_off["enabled"])
            self.assertEqual(off_calls, [["schtasks", "/Delete", "/TN", "IlsonAutoSave", "/F"]])

    def test_run_scheduled_isolates_missing_and_merging_repos(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            home = root / "home"
            good_repo = _init_repo(root / "good")
            merge_repo = _init_repo(root / "merging")
            missing_repo = root / "does-not-exist"

            (good_repo / "work.txt").write_text("important progress\n", encoding="utf-8")
            (merge_repo / "work.txt").write_text("mid merge\n", encoding="utf-8")
            (merge_repo / ".git" / "MERGE_HEAD").write_text("deadbeef\n", encoding="utf-8")

            autosave._write_private_json(
                autosave._repos_state_path(home),
                {
                    "schema": 1,
                    "enabled": True,
                    "every_minutes": 60,
                    "repos": [str(missing_repo), str(merge_repo), str(good_repo)],
                },
            )

            res = autosave.cmd_run_scheduled(home, now=NOW)
            self.assertTrue(res["ok"])
            self.assertEqual(res["total"], 3)
            self.assertEqual(len(res["results"]), 3)
            self.assertFalse(res["results"][0]["ok"])
            self.assertFalse(res["results"][1]["ok"])
            self.assertEqual(res["results"][1]["reason"], "git_operation_in_progress")
            self.assertTrue(res["results"][2]["ok"])
            self.assertTrue(res["results"][2]["created"])


class TestCliPackagingUpdateAndPublicSafety(unittest.TestCase):
    def test_full_mac_ilson_cli_routes_autosave(self) -> None:
        ilson_bin = ROOT / "ilson"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            repo = _init_repo(root / "proj")
            (repo / "draft.md").write_text("draft\n", encoding="utf-8")
            env = dict(os.environ, HOME=str(root), ILSON_HOME=str(root / "ilson"))

            # Usage includes autosave while preserving existing commands
            res_u = subprocess.run(["bash", str(ilson_bin), "--help"], env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(res_u.returncode, 0, res_u.stderr)
            for token in ("setup", "doctor", "cloud", "shield", "hooks", "autosave"):
                self.assertIn(token, res_u.stdout)

            # ilson autosave --help forwards to autosave.py argparse
            res_h = subprocess.run(["bash", str(ilson_bin), "autosave", "--help"], env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(res_h.returncode, 0, res_h.stdout + res_h.stderr)
            self.assertIn("snapshot", res_h.stdout)

            # ilson autosave check & status work without license
            res_c = subprocess.run(
                ["bash", str(ilson_bin), "autosave", "check", "--repo", str(repo), "--json"],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(res_c.returncode, 0, res_c.stdout + res_c.stderr)
            self.assertTrue(json.loads(res_c.stdout)["ok"])

    def test_course_ilson_and_bundle_upgrade_rollback_and_install_skill(self) -> None:
        pack = _load_module("autosave_test_pack", ROOT / "course/pack_course.py")
        payload = _load_module("autosave_test_payload", ROOT / "course/install_payload.py")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            lib_dir = root / "course" / "lib"
            lib_dir.mkdir(parents=True)
            current = pack.build_files()
            self.assertIn("autosave.py", current)
            self.assertIn("skills/ilson-autosave/SKILL.md", current)

            # Simulate an installed 7698338 course bundle upgrading to this bundle and rolling back
            for name, text in current.items():
                if name in ("autosave.py", "skills/ilson-autosave/SKILL.md"):
                    continue
                dest = (lib_dir.parent / name) if name.startswith("web/") else (lib_dir / name)
                dest.parent.mkdir(parents=True, exist_ok=True)
                if name == "ilson.py":
                    dest.write_bytes(subprocess.check_output(["git", "show", "7698338:course/ilson.py"], cwd=ROOT))
                elif name == "install_payload.py":
                    dest.write_bytes(subprocess.check_output(["git", "show", "7698338:course/install_payload.py"], cwd=ROOT))
                else:
                    dest.write_text(text, encoding="utf-8")

            old_ilson = (lib_dir / "ilson.py").read_bytes()
            backup = payload.install(lib_dir, current)
            self.assertIsNotNone(backup)
            self.assertTrue((lib_dir / "autosave.py").is_file())
            self.assertTrue((lib_dir / "skills" / "ilson-autosave" / "SKILL.md").is_file())

            # Run installed course ilson.py autosave --help & install-skill
            vault = root / "vault"
            vault.mkdir()
            env = dict(
                os.environ,
                HOME=str(root),
                ILSON_COURSE_STATE=str(root / "state"),
                ILSON_COURSE_VAULT=str(vault),
            )
            res_h = subprocess.run(
                [sys.executable, "-X", "utf8", str(lib_dir / "ilson.py"), "autosave", "--help"],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(res_h.returncode, 0, res_h.stdout + res_h.stderr)
            self.assertIn("restore", res_h.stdout)

            res_sk = subprocess.run(
                [sys.executable, "-X", "utf8", str(lib_dir / "ilson.py"), "autosave", "install-skill", "--json"],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(res_sk.returncode, 0, res_sk.stdout + res_sk.stderr)
            installed_skill = vault / ".claude" / "skills" / "ilson-autosave" / "SKILL.md"
            self.assertTrue(installed_skill.is_file())
            self.assertEqual(installed_skill.read_text(encoding="utf-8"), current["skills/ilson-autosave/SKILL.md"])

            # Rollback cleanly restores 7698338 bytes and removes new autosave files
            payload.rollback(lib_dir, backup)
            self.assertEqual((lib_dir / "ilson.py").read_bytes(), old_ilson)
            self.assertFalse((lib_dir / "autosave.py").exists())
            self.assertFalse((lib_dir / "skills" / "ilson-autosave" / "SKILL.md").exists())

    def test_update_allowlist_and_check_public_zero_hits(self) -> None:
        updater = _load_module("autosave_test_updater", ROOT / "tools/update.py")
        cp = _load_module("autosave_test_cp", ROOT / "tools/check_public.py")

        self.assertTrue(updater.allowed("cli", "template/lib/autosave.py"))
        self.assertTrue(updater.allowed("box", "lib/autosave.py"))
        self.assertTrue(updater.allowed("cli", "template/claude/skills/ilson-autosave/SKILL.md"))
        self.assertTrue(updater.allowed("box", ".claude/skills/ilson-autosave/SKILL.md"))

        denylist = cp.load_denylist(cp.DEFAULT_DENYLIST) if cp.DEFAULT_DENYLIST.is_file() else []
        for rel in (
            "template/lib/autosave.py",
            "template/claude/skills/ilson-autosave/SKILL.md",
            "ilson",
            "course/ilson.py",
            "course/install_payload.py",
            "course/pack_course.py",
            "tests/test_autosave.py",
        ):
            data = (ROOT / rel).read_bytes()
            self.assertEqual(cp.hits(cp.HARD, data), [], f"HARD hit in {rel}")
            self.assertEqual(cp.hits(cp.SOFT, data), [], f"SOFT hit in {rel}")
            self.assertEqual(cp.hits(denylist, data), [], f"DENY hit in {rel}")


class TestAdversarialReviewRegressions(unittest.TestCase):
    """Dedicated regression tests for every P0-1..3, P1-1..4, and P2-1..5 review finding."""

    def test_p0_1_secret_scan_covers_files_between_2mib_and_10mib_and_chunk_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td) / "repo")
            secret = "sk-" + "ant-" + "api03-" + "X" * 24

            # 2.5 MiB dump.log with secret at the very end -> MUST be blocked by check, commit, snapshot
            dump = repo / "dump.log"
            dump.write_bytes((b"0" * (2_500_000)) + b"\n" + secret.encode("ascii") + b"\n")

            chk = autosave.cmd_check(repo)
            self.assertFalse(chk["ok"])
            self.assertTrue(
                any(i["path"] == "dump.log" and "anthropic_api_key" in (i.get("rules") or []) for i in chk["blocking_issues"])
            )

            with self.assertRaises(autosave.AutosaveBlockedError):
                autosave.cmd_commit(repo, message="should block")

            snap = autosave.cmd_snapshot(repo, now=NOW)
            self.assertTrue(any(s["path"] == "dump.log" and s["reason"] == "secret_content" for s in snap["skipped"]))
            snap_files = set(_git(repo, "ls-tree", "-r", "--name-only", snap["ref"]).stdout.splitlines())
            self.assertNotIn("dump.log", snap_files)

            # Also verify a secret straddling the exact 1 MiB chunk boundary is caught
            boundary_file = repo / "boundary.log"
            prefix_len = autosave.SCAN_CHUNK_BYTES - 10
            boundary_file.write_bytes((b"A" * prefix_len) + b" " + secret.encode("ascii") + b"\n")
            rules = autosave.scan_file_for_secrets(boundary_file)
            self.assertIn("anthropic_api_key", rules)

            # And staged 2.5 MiB blob with secret -> blocked fail-closed!
            assert _git(repo, "add", "dump.log").returncode == 0
            with self.assertRaises(autosave.AutosaveBlockedError):
                autosave.cmd_commit(repo, message="staged large secret")

    def test_p0_2_git_literal_pathspecs_prevents_glob_expansion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td) / "repo")
            # Filename containing wildcard '*' must NOT glob-stage blocked sibling 'a.pem'
            (repo / "a*").write_text("literal star file\n", encoding="utf-8")
            (repo / "a.pem").write_text("not a real key\n", encoding="utf-8")

            res = autosave.cmd_commit(repo, message="literal pathspec", now=NOW)
            self.assertTrue(res["committed"])
            self.assertEqual(res["files"], ["a*"])
            committed_tree = set(_git(repo, "ls-tree", "-r", "--name-only", "HEAD").stdout.splitlines())
            self.assertIn("a*", committed_tree)
            self.assertNotIn("a.pem", committed_tree)

    def test_p0_3_restore_blocks_git_dir_and_in_repo_parent_or_target_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            repo = _init_repo(root / "repo")
            (repo / "sub").mkdir()
            (repo / "sub" / "file.txt").write_text("v1\n", encoding="utf-8")
            snap = autosave.cmd_snapshot(repo, now=NOW)
            self.assertTrue(snap["created"])

            # 1. .git path components rejected in _validate_restore_relpath (case-insensitive)
            for git_rel in (".git/config", ".GIT/hooks/post-checkout", "nested/.git/HEAD"):
                with self.subTest(git_rel=git_rel):
                    with self.assertRaises(autosave.AutosaveBlockedError):
                        autosave._validate_restore_relpath(repo, git_rel, git_dir=repo / ".git")

            # 2. In-repo parent symlink (even pointing to another safe dir inside repo!) rejected
            (repo / "real_dir").mkdir()
            (repo / "sub" / "file.txt").unlink()
            (repo / "sub").rmdir()
            os.symlink("real_dir", repo / "sub")
            with self.assertRaises(autosave.AutosaveBlockedError):
                autosave.cmd_restore(snap["sha"], repo_dir=repo, file_path="sub/file.txt", apply_restore=True)
            self.assertFalse((repo / "real_dir" / "file.txt").exists())

            # 3. In-repo target symlink (pointing to README.md inside repo!) rejected
            (repo / "sub").unlink()
            (repo / "sub").mkdir()
            os.symlink("../README.md", repo / "sub" / "file.txt")
            readme_before = (repo / "README.md").read_text(encoding="utf-8")
            with self.assertRaises(autosave.AutosaveBlockedError):
                autosave.cmd_restore(snap["sha"], repo_dir=repo, file_path="sub/file.txt", apply_restore=True)
            self.assertEqual((repo / "README.md").read_text(encoding="utf-8"), readme_before)

    def test_p1_1_snapshot_removes_renamed_source_path_no_ghost(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td) / "repo")
            (repo / "old.txt").write_text("original content\n", encoding="utf-8")
            assert _git(repo, "add", "old.txt").returncode == 0
            assert _git(repo, "commit", "-m", "add old").returncode == 0

            # git mv old.txt new.txt (staged rename)
            assert _git(repo, "mv", "old.txt", "new.txt").returncode == 0
            snap = autosave.cmd_snapshot(repo, now=NOW)
            self.assertTrue(snap["created"])
            snap_files = set(_git(repo, "ls-tree", "-r", "--name-only", snap["ref"]).stdout.splitlines())
            self.assertIn("new.txt", snap_files)
            self.assertNotIn("old.txt", snap_files)

    def test_p1_2_staged_symlink_to_blocked_path_and_unreadable_blob_fail_closed(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td) / "repo")
            (repo / ".env").write_text("SECRET=1\n", encoding="utf-8")
            os.symlink(".env", repo / "alias.txt")
            assert _git(repo, "add", "alias.txt").returncode == 0

            # Staged in-repo symlink pointing to .env must be blocked!
            chk = autosave.cmd_check(repo)
            self.assertFalse(chk["ok"])
            self.assertTrue(any(b["path"] == "alias.txt" and b["reason"] == "blocked_path" for b in chk["blocking_issues"]))
            with self.assertRaises(autosave.AutosaveBlockedError):
                autosave.cmd_commit(repo, message="blocked staged symlink")

            # Fail-closed if cat-file -p fails on staged symlink
            real_run_git = autosave._run_git

            def fail_cat_file(r, args, **kw):
                if args[:2] == ["cat-file", "-p"]:
                    return 1, b"", b"corrupt object"
                return real_run_git(r, args, **kw)

            with mock.patch.object(autosave, "_run_git", side_effect=fail_cat_file):
                issue = autosave._scan_staged_file(repo, "alias.txt", "A")
            self.assertIsNotNone(issue)
            self.assertEqual(issue["reason"], "unreadable")

    def test_p1_3_windows_schtasks_fallback_uses_daily_for_1440_minutes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            home = root / "home"
            repo = _init_repo(root / "repo")
            calls: list[list[str]] = []

            def ps_fail(cmd: list[str]) -> tuple[int, str, str]:
                calls.append(list(cmd))
                return (1, "", "no ps") if cmd[0] == "powershell.exe" else (0, "", "")

            res = autosave.cmd_on(
                home,
                repo_dir=repo,
                every_minutes=1440,
                platform_name="windows",
                python_exe=r"C:\Python\pythonw.exe",
                script_path=LIB_DIR / "autosave.py",
                command_runner=ps_fail,
                now=NOW,
            )
            self.assertTrue(res["enabled"])
            self.assertEqual(calls[1][:8], ["schtasks", "/Create", "/F", "/SC", "DAILY", "/MO", "1", "/TN"])

    def test_p1_4_relative_home_is_resolved_to_absolute_in_schedulers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            repo = _init_repo(root / "repo")
            agents_dir = root / "LaunchAgents"
            rel_home = Path("relative-ilson-home")

            old_cwd = os.getcwd()
            try:
                os.chdir(root)
                res = autosave.cmd_on(
                    rel_home,
                    repo_dir=repo,
                    every_minutes=30,
                    platform_name="darwin",
                    launch_agents_dir=agents_dir,
                    python_exe="/usr/bin/python3",
                    script_path=LIB_DIR / "autosave.py",
                    command_runner=lambda c: (0, "", ""),
                    now=NOW,
                )
            finally:
                os.chdir(old_cwd)

            plist_data = plistlib.loads((agents_dir / f"{autosave.MAC_SCHEDULE_LABEL}.plist").read_bytes())
            home_arg = plist_data["ProgramArguments"][plist_data["ProgramArguments"].index("--home") + 1]
            self.assertTrue(Path(home_arg).is_absolute())
            self.assertEqual(Path(home_arg), (root / rel_home).resolve())
            self.assertTrue(res["enabled"])

    def test_p2_1_restore_over_directory_and_install_skill_over_file_raise_autosave_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            repo = _init_repo(root / "repo")
            (repo / "item").write_text("file content\n", encoding="utf-8")
            snap = autosave.cmd_snapshot(repo, now=NOW)
            self.assertTrue(snap["created"])

            # Replace file with a directory of the same name -> clean AutosaveError on restore --apply
            (repo / "item").unlink()
            (repo / "item").mkdir()
            with self.assertRaises(autosave.AutosaveError):
                autosave.cmd_restore(snap["sha"], repo_dir=repo, file_path="item", apply_restore=True)

            # .claude exists as a regular file -> clean AutosaveError on install-skill
            bad_target = root / "bad-vault"
            bad_target.mkdir()
            (bad_target / ".claude").write_text("not a dir\n", encoding="utf-8")
            with self.assertRaises(autosave.AutosaveError):
                autosave.cmd_install_skill(root / "home", target_dir=bad_target)

    def test_p2_2_commit_all_handles_ad_staged_then_deleted_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td) / "repo")
            (repo / "ephemeral.txt").write_text("temp\n", encoding="utf-8")
            assert _git(repo, "add", "ephemeral.txt").returncode == 0
            (repo / "ephemeral.txt").unlink()  # Status is now AD

            res = autosave.cmd_commit(repo, stage_all=True, now=NOW)
            self.assertTrue(res["ok"])
            self.assertFalse(res["committed"])
            self.assertEqual(res["reason"], "nothing_to_commit")

    def test_p2_3_extract_leading_home_does_not_steal_subcommand_arguments(self) -> None:
        eh1, rest1 = autosave._extract_leading_home(["commit", "-m", "--home=test"])
        self.assertIsNone(eh1)
        self.assertEqual(rest1, ["commit", "-m", "--home=test"])

        eh2, rest2 = autosave._extract_leading_home(["--home", "/tmp/x", "commit", "-m=--home=test"])
        self.assertEqual(eh2, "/tmp/x")
        self.assertEqual(rest2, ["commit", "-m=--home=test"])

        # End-to-end commit with message containing --home=test
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td) / "repo")
            (repo / "a.txt").write_text("hello\n", encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = autosave.main(["commit", "--repo", str(repo), "-m=--home=test", "--json"])
            self.assertEqual(rc, 0)
            data = json.loads(out.getvalue())
            self.assertEqual(data["message"], "--home=test")

    def test_p2_4_broadened_dotenv_variants_are_blocked(self) -> None:
        for variant in (".env", ".envrc", ".env.local", ".env-prod", ".env_secret", "sub/.env-staging", "sub/.env_dev"):
            with self.subTest(variant=variant):
                self.assertEqual(autosave.check_blocked_path(variant), "blocked_path:dotenv")

    def test_p2_5_launchd_plist_rejects_symlink_and_writes_atomically(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            home = root / "home"
            repo = _init_repo(root / "repo")
            agents_dir = root / "LaunchAgents"
            agents_dir.mkdir()
            victim = root / "victim.txt"
            victim.write_text("untouched\n", encoding="utf-8")
            os.symlink(victim, agents_dir / f"{autosave.MAC_SCHEDULE_LABEL}.plist")

            with self.assertRaises(autosave.AutosaveError):
                autosave.cmd_on(
                    home,
                    repo_dir=repo,
                    platform_name="darwin",
                    launch_agents_dir=agents_dir,
                    command_runner=lambda c: (0, "", ""),
                )
            self.assertEqual(victim.read_text(encoding="utf-8"), "untouched\n")


if __name__ == "__main__":
    unittest.main()

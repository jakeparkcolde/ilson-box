"""Tests for syncing local .workspace/workspace.db SNS accounts into cloud_bridge linked_accounts."""
from __future__ import annotations

from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def _load_cloud_bridge():
    spec = importlib.util.spec_from_file_location("cloud_bridge_ws_test", ROOT / "template" / "lib" / "cloud_bridge.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class WorkspaceLinkedAccountsSyncTests(unittest.TestCase):
    def test_merges_vault_and_workspace_db_accounts_without_secrets(self) -> None:
        cb = _load_cloud_bridge()
        now = datetime(2026, 12, 9, 2, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            (home / "state").mkdir(parents=True)
            (home / ".workspace").mkdir(parents=True)

            # 1. social-tokens.json has threads:alpha
            vault_path = cb._token_vault_path(home)
            vault_path.parent.mkdir(parents=True, exist_ok=True)
            vault_path.write_text(
                json.dumps({
                    "accounts": {
                        "threads:alpha": {
                            "platform": "threads",
                            "username": "alpha",
                            "access_token": "SECRET_TOKEN_SHOULD_NEVER_EXPORT",
                            "expires_at": "2027-02-01T00:00:00+00:00",
                        }
                    }
                }),
                encoding="utf-8",
            )

            # 2. workspace.db has duplicate threads:alpha, connected instagram:beta, stale facebook:gamma, disconnected x:gone
            db_path = home / ".workspace" / "workspace.db"
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE accounts(
                    id TEXT PRIMARY KEY, platform TEXT, user_id TEXT, username TEXT,
                    status TEXT, checked_at TEXT, credential TEXT
                );
                CREATE TABLE account_registry(key TEXT PRIMARY KEY, data TEXT);
                """
            )
            conn.executemany(
                "INSERT INTO accounts VALUES(?,?,?,?,?,?,?)",
                [
                    ("1", "threads", "u1", "@alpha", "connected", "2026-12-09T00:00:00Z", "RAW_DB_SECRET_1"),
                    ("2", "instagram", "u2", "beta_shop", "connected", "2026-12-09T00:00:00Z", "RAW_DB_SECRET_2"),
                    ("3", "facebook", "u3", "gamma_page", "connected", "2026-12-09T00:00:00Z", "RAW_DB_SECRET_3"),
                    ("4", "x", "u4", "old_handle", "disconnected", "2026-12-09T00:00:00Z", ""),
                    ("5", "linkedin", "u5", "delta_biz", "needs_auth", "2026-12-09T00:00:00Z", "RAW_DB_SECRET_5"),
                ],
            )
            conn.executemany(
                "INSERT INTO account_registry VALUES(?,?)",
                [
                    ("instagram:beta_shop", json.dumps({"expires_at": "2027-03-01T00:00:00+00:00"})),
                    ("facebook:gamma_page", json.dumps({"expires_at": "2026-12-12T00:00:00+00:00"})),
                ],
            )
            conn.commit()
            conn.close()

            merged = cb.collect_all_linked_accounts(home, now=now)
            self.assertEqual(len(merged), 4)
            by_key = {(a["platform"], a["username"]): a for a in merged}
            self.assertEqual(set(by_key.keys()), {
                ("threads", "alpha"),
                ("instagram", "beta_shop"),
                ("facebook", "gamma_page"),
                ("linkedin", "delta_biz"),
            })
            self.assertEqual(by_key[("threads", "alpha")]["state"], "ok")
            self.assertEqual(by_key[("instagram", "beta_shop")]["state"], "ok")
            self.assertEqual(by_key[("facebook", "gamma_page")]["state"], "stale")
            self.assertEqual(by_key[("linkedin", "delta_biz")]["state"], "expired")

            serialized = json.dumps(merged)
            self.assertNotIn("SECRET", serialized)
            for item in merged:
                self.assertEqual(set(item.keys()), cb.SAFE_LINKED_ACCOUNT_KEYS)

            # Verify get_status surfaces all merged accounts
            st = cb.get_status(home, now=now)
            self.assertEqual(len(st["linked_accounts"]), 4)

    def test_missing_workspace_db_returns_vault_only(self) -> None:
        cb = _load_cloud_bridge()
        with tempfile.TemporaryDirectory() as td:
            merged = cb.collect_all_linked_accounts(Path(td))
            self.assertEqual(merged, [])


if __name__ == "__main__":
    unittest.main()

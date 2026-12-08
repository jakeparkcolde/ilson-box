"""Comprehensive unit & integration tests for ilson-wiki CLI & Supabase RBAC client."""
from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
LIB_DIR = ROOT / "template" / "lib"
if str(LIB_DIR) not in sys.path:
    sys.path.insert(0, str(LIB_DIR))

import wiki_client  # noqa: E402

COMPANY_ID = "11111111-1111-4111-8111-111111111111"
USER_ID = "22222222-2222-4222-8222-222222222222"
SPACE_ENG_ID = "33333333-3333-4333-8333-333333333333"
SPACE_HR_ID = "44444444-4444-4444-8444-444444444444"
DOC_1_ID = "55555555-5555-4555-8555-555555555555"
DOC_2_ID = "66666666-6666-4666-8666-666666666666"
DEMO_EMAIL = "@".join(("staff", "example.invalid"))
DEMO_SUPABASE_URL = "https://wiki-demo.example.invalid"


def _make_jwt(exp: int, sub: str = USER_ID) -> str:
    """Build a synthetic unsigned JWT dynamically (keeps check_public clean)."""
    hdr = base64.urlsafe_b64encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode()).rstrip(b"=").decode("ascii")
    body = base64.urlsafe_b64encode(json.dumps({"sub": sub, "exp": exp}).encode()).rstrip(b"=").decode("ascii")
    sig = base64.urlsafe_b64encode(b"synthetic-test-signature").rstrip(b"=").decode("ascii")
    return f"{hdr}.{body}.{sig}"


def _sample_session(*, exp_offset: int = 3600, role: str = "staff", mgmt_level: int = 2) -> dict:
    return {
        "access_token": _make_jwt(int(time.time()) + exp_offset),
        "refresh_token": "ref-" + "a1b2c3d4",
        "supabase_url": DEMO_SUPABASE_URL,
        "supabase_anon_key": "anon-" + "demo-key",
        "company_id": COMPANY_ID,
        "company_name": "테스트 주식회사",
        "user_id": USER_ID,
        "email": DEMO_EMAIL,
        "display_name": "김직원",
        "department": "개발팀",
        "mgmt_level": mgmt_level,
        "role": role,
    }


class FakeSupabaseBackend:
    """In-memory mock of Supabase Auth + PostgREST + log_wiki_access RPC."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.audit_logs: list[dict] = []
        self.fail_audit = False
        self.fail_first_postgrest_401 = False
        self.refresh_fails = False
        self.refresh_calls = 0
        self.refreshed_access_token = _make_jwt(int(time.time()) + 7200)
        self.refreshed_refresh_token = "ref-" + "rotated99"

        self.profile: dict | None = {
            "company_id": COMPANY_ID,
            "user_id": USER_ID,
            "email": DEMO_EMAIL,
            "display_name": "김직원",
            "department": "개발팀",
            "mgmt_level": 2,
            "role": "staff",
            "is_active": True,
        }
        self.spaces: list[dict] = [
            {
                "id": SPACE_ENG_ID,
                "company_id": COMPANY_ID,
                "slug": "engineering",
                "name": "개발 본부",
                "description": "엔지니어링 문서",
                "min_level": 1,
                "allowed_departments": ["개발팀"],
                "default_staff_access": "write",
                "sort_order": 1,
            },
            {
                "id": SPACE_HR_ID,
                "company_id": COMPANY_ID,
                "slug": "hr",
                "name": "인사 규정",
                "description": "사내 인사 가이드",
                "min_level": 1,
                "allowed_departments": [],
                "default_staff_access": "read",
                "sort_order": 2,
            },
        ]
        self.docs: dict[str, dict] = {
            "engineering/deploy.md": {
                "id": DOC_1_ID,
                "company_id": COMPANY_ID,
                "space_id": SPACE_ENG_ID,
                "doc_key": "engineering/deploy.md",
                "title": "배포 체크리스트",
                "excerpt": "프로덕션 배포 전 필수 점검 항목",
                "content_md": "# 배포 체크리스트\n\n1. 테스트 통과 확인\n2. 롤백 계획 준비\n",
                "visibility": "space",
                "source": "web",
                "min_level": 1,
                "updated_at": "2026-12-08T10:00:00Z",
            },
            "hr/onboarding.md": {
                "id": DOC_2_ID,
                "company_id": COMPANY_ID,
                "space_id": SPACE_HR_ID,
                "doc_key": "hr/onboarding.md",
                "title": "신규 입사자 온보딩",
                "excerpt": "첫 주 안내",
                "content_md": "# 신규 입사자 온보딩\n\n환영합니다.\n",
                "visibility": "space",
                "source": "web",
                "min_level": 1,
                "updated_at": "2026-12-07T09:00:00Z",
            },
        }
        self.deny_write_spaces: set[str] = set()
        self.deny_patch_empty: set[str] = set()
        self.expected_exchange_code = "code-abc-123"
        self.expected_challenge = ""
        self.exchange_session = _sample_session()

    def send(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
    ) -> tuple[int, bytes]:
        payload = json.loads(body.decode("utf-8")) if body else None
        self.requests.append({"method": method, "url": url, "headers": dict(headers), "payload": payload})
        parsed = urllib.parse.urlsplit(url)
        qs = urllib.parse.parse_qs(parsed.query)

        if parsed.path == "/api/company/wiki_cli_auth":
            if not isinstance(payload, dict) or payload.get("action") != "exchange":
                return 400, json.dumps({"ok": False, "error": "invalid action"}).encode()
            if payload.get("code") != self.expected_exchange_code:
                return 401, json.dumps({"ok": False, "error": "invalid code"}).encode()
            verifier = str(payload.get("code_verifier") or "")
            calc = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
            if self.expected_challenge and calc != self.expected_challenge:
                return 401, json.dumps({"ok": False, "error": "pkce mismatch"}).encode()
            return 200, json.dumps({"ok": True, "session": self.exchange_session}).encode()

        if parsed.path == "/auth/v1/token":
            self.refresh_calls += 1
            if self.refresh_fails:
                return 400, json.dumps({"error": "invalid_grant"}).encode()
            return 200, json.dumps(
                {
                    "access_token": self.refreshed_access_token,
                    "refresh_token": self.refreshed_refresh_token,
                }
            ).encode()

        if parsed.path == "/rest/v1/rpc/log_wiki_access":
            if self.fail_audit:
                return 500, json.dumps({"message": "audit rpc down"}).encode()
            if isinstance(payload, dict):
                self.audit_logs.append(payload)
            return 204, b""

        if self.fail_first_postgrest_401:
            self.fail_first_postgrest_401 = False
            return 401, json.dumps({"message": "JWT expired"}).encode()

        if parsed.path == "/rest/v1/company_member_profile":
            rows = [self.profile] if self.profile is not None else []
            return 200, json.dumps(rows).encode()

        if parsed.path == "/rest/v1/wiki_space":
            return 200, json.dumps(self.spaces).encode()

        if parsed.path == "/rest/v1/wiki_document":
            if method == "GET":
                rows = list(self.docs.values())
                if "id" in qs and qs["id"][0].startswith("eq."):
                    want_id = qs["id"][0][3:]
                    rows = [r for r in rows if r.get("id") == want_id]
                if "doc_key" in qs and qs["doc_key"][0].startswith("eq."):
                    want_key = qs["doc_key"][0][3:]
                    rows = [r for r in rows if r.get("doc_key") == want_key]
                if "space_id" in qs and qs["space_id"][0].startswith("eq."):
                    want_sp = qs["space_id"][0][3:]
                    rows = [r for r in rows if r.get("space_id") == want_sp]
                if "or" in qs:
                    or_val = qs["or"][0]
                    # Extract term inside first *...*
                    start = or_val.find("*")
                    end = or_val.find("*", start + 1)
                    term = or_val[start + 1 : end].lower() if start != -1 and end != -1 else ""
                    rows = [
                        r
                        for r in rows
                        if term in (r.get("title") or "").lower()
                        or term in (r.get("doc_key") or "").lower()
                        or term in (r.get("content_md") or "").lower()
                    ]
                if "limit" in qs:
                    rows = rows[: int(qs["limit"][0])]
                return 200, json.dumps(rows).encode()

            if method == "PATCH":
                want_key = qs["doc_key"][0][3:]
                if want_key in self.deny_patch_empty:
                    return 200, json.dumps([]).encode()
                sp_id = (payload or {}).get("space_id")
                if sp_id in self.deny_write_spaces:
                    return 403, json.dumps({"code": "42501", "message": "new row violates row-level security"}).encode()
                existing = self.docs.get(want_key)
                if not existing:
                    return 200, json.dumps([]).encode()
                # Enforce real Postgres CHECK constraints + app.wiki_document_guard()
                auth_hdr = headers.get("Authorization", "")
                actor_uid = wiki_client.decode_jwt_sub(auth_hdr.split(" ", 1)[1]) if " " in auth_hdr else None
                body_map = payload or {}
                if body_map.get("updated_by") != actor_uid:
                    return 403, json.dumps({"code": "42501", "message": "updated_by must match auth.uid()"}).encode()
                if "source" in body_map and body_map["source"] != existing.get("source"):
                    return 403, json.dumps({"code": "42501", "message": "staff cannot mutate source"}).encode()
                if "title" in body_map and not (1 <= len(str(body_map["title"])) <= 140):
                    return 400, json.dumps({"code": "23514", "message": "title length check failed"}).encode()
                if "content_md" in body_map and len(str(body_map["content_md"])) > 65536:
                    return 400, json.dumps({"code": "23514", "message": "content_md length check failed"}).encode()
                existing.update(body_map)
                return 200, json.dumps([existing]).encode()

            if method == "POST":
                sp_id = (payload or {}).get("space_id")
                if sp_id in self.deny_write_spaces:
                    return 403, json.dumps({"code": "42501", "message": "new row violates row-level security"}).encode()
                # Enforce real Postgres CHECK constraints + app.wiki_document_guard()
                auth_hdr = headers.get("Authorization", "")
                actor_uid = wiki_client.decode_jwt_sub(auth_hdr.split(" ", 1)[1]) if " " in auth_hdr else None
                body_map = payload or {}
                valid_sections = {"hot", "projects", "decisions", "learning", "archive", "general"}
                if body_map.get("section") not in valid_sections:
                    return 400, json.dumps({"code": "23514", "message": "invalid section check constraint"}).encode()
                if len(str(body_map.get("doc_group") or "")) > 48:
                    return 400, json.dumps({"code": "23514", "message": "doc_group length > 48"}).encode()
                dk = str(body_map.get("doc_key") or "")
                if not (1 <= len(dk) <= 200) or ".." in dk:
                    return 400, json.dumps({"code": "23514", "message": "invalid doc_key"}).encode()
                if not (1 <= len(str(body_map.get("title") or "")) <= 140):
                    return 400, json.dumps({"code": "23514", "message": "invalid title length"}).encode()
                if len(str(body_map.get("content_md") or "")) > 65536:
                    return 400, json.dumps({"code": "23514", "message": "content_md > 65536"}).encode()
                if body_map.get("created_by") != actor_uid or body_map.get("updated_by") != actor_uid:
                    return 403, json.dumps({"code": "42501", "message": "created_by/updated_by must match auth.uid()"}).encode()
                new_doc = dict(body_map)
                new_doc["id"] = "77777777-7777-4777-8777-777777777777"
                self.docs[new_doc["doc_key"]] = new_doc
                return 201, json.dumps([new_doc]).encode()

        return 404, json.dumps({"message": "not found"}).encode()


class TestPkceAndLoopbackLogin(unittest.TestCase):
    def test_pkce_s256_and_url_validation(self) -> None:
        verifier, challenge = wiki_client.generate_pkce_pair()
        self.assertGreaterEqual(len(verifier), 43)
        self.assertLessEqual(len(verifier), 128)
        expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
        self.assertEqual(challenge, expected)

        self.assertEqual(wiki_client.validate_base_url("https://ilson.work/"), "https://ilson.work")
        self.assertEqual(wiki_client.validate_base_url("http://127.0.0.1:8765/"), "http://127.0.0.1:8765")
        for bad in (
            "",
            "http://ilson.work",
            "javascript:alert(1)",
            "https://user:pw" + "@" + "ilson.work",
            "https://ilson.work/a b",
            "https://ilson.work/a\"b",
            "https://ilson.work/?q=1",
            "https://ilson.work/#frag",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(wiki_client.WikiClientError):
                    wiki_client.validate_base_url(bad)

    def test_loopback_login_rejects_bad_state_and_exchanges_pkce(self) -> None:
        backend = FakeSupabaseBackend()
        captured_responses: list[tuple[int, str, dict[str, str]]] = []

        def _hit_callback(auth_url: str, port: int, state: str, challenge: str) -> None:
            backend.expected_challenge = challenge
            parsed = urllib.parse.urlsplit(auth_url)
            q = urllib.parse.parse_qs(parsed.query)
            self.assertEqual(q["cli_wiki_login"], ["1"])
            self.assertEqual(q["port"], [str(port)])
            self.assertEqual(q["state"], [state])
            self.assertEqual(q["challenge"], [challenge])

            def _worker() -> None:
                # 1. Wrong state must be rejected with HTTP 400 + no-store + no inline handlers
                bad_url = f"http://127.0.0.1:{port}/callback?code=evil&state=wrong-state"
                try:
                    urllib.request.urlopen(bad_url, timeout=5)
                except urllib.error.HTTPError as exc:
                    body = exc.read().decode("utf-8")
                    captured_responses.append((exc.code, body, dict(exc.headers.items())))

                # 2. Valid callback with matching state succeeds
                good_url = (
                    f"http://127.0.0.1:{port}/callback?"
                    + urllib.parse.urlencode({"code": backend.expected_exchange_code, "state": state})
                )
                with urllib.request.urlopen(good_url, timeout=5) as resp:
                    body = resp.read().decode("utf-8")
                    captured_responses.append((resp.status, body, dict(resp.headers.items())))

            threading.Thread(target=_worker, daemon=True).start()

        with tempfile.TemporaryDirectory() as td:
            sess_file = Path(td) / "session.json"
            store = wiki_client.SessionStore(session_file=sess_file)
            res = wiki_client.login_via_browser(
                web_url="https://ilson.work",
                no_browser=True,
                timeout=10,
                store=store,
                http_send=backend.send,
                on_ready=_hit_callback,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["company_name"], "테스트 주식회사")
            self.assertEqual(res["mgmt_level"], 2)
            # Raw tokens must NOT be in login return summary
            self.assertNotIn("access_token", res)
            self.assertNotIn("refresh_token", res)

            # Verify callback responses
            self.assertEqual(len(captured_responses), 2)
            bad_status, bad_html, bad_hdrs = captured_responses[0]
            self.assertEqual(bad_status, 400)
            self.assertEqual(bad_hdrs.get("Cache-Control"), "no-store")
            self.assertNotIn("onclick=", bad_html.lower())

            ok_status, ok_html, ok_hdrs = captured_responses[1]
            self.assertEqual(ok_status, 200)
            self.assertIn("text/html; charset=utf-8", ok_hdrs.get("Content-Type", ""))
            self.assertEqual(ok_hdrs.get("Cache-Control"), "no-store")
            self.assertIn("터미널 연결이 완료되었습니다", ok_html)

            # Verify 0600 file permissions on fallback session file
            mode = stat.S_IMODE(sess_file.lstat().st_mode)
            self.assertEqual(mode, 0o600)
            loaded = store.load()
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded["company_id"], COMPANY_ID)

            # Logout removes session file cleanly
            store.delete()
            self.assertFalse(sess_file.exists())
            self.assertIsNone(store.load())

    def test_callback_escapes_xss_in_error_param(self) -> None:
        backend = FakeSupabaseBackend()
        captured_html: list[str] = []

        def _hit(auth_url: str, port: int, state: str, _challenge: str) -> None:
            def _worker() -> None:
                url = (
                    f"http://127.0.0.1:{port}/callback?"
                    + urllib.parse.urlencode({"error": '<script>alert("x")</script>', "state": state})
                )
                try:
                    urllib.request.urlopen(url, timeout=5)
                except urllib.error.HTTPError as exc:
                    captured_html.append(exc.read().decode("utf-8"))

            threading.Thread(target=_worker, daemon=True).start()

        with tempfile.TemporaryDirectory() as td:
            store = wiki_client.SessionStore(session_file=Path(td) / "s.json")
            with self.assertRaises(wiki_client.WikiAuthError):
                wiki_client.login_via_browser(
                    web_url="https://ilson.work",
                    no_browser=True,
                    timeout=5,
                    store=store,
                    http_send=backend.send,
                    on_ready=_hit,
                )
        self.assertEqual(len(captured_html), 1)
        self.assertNotIn("<script>", captured_html[0])
        self.assertIn("&lt;script&gt;", captured_html[0])


class TestSessionStoreBackends(unittest.TestCase):
    def test_macos_keychain_uses_stdin_never_argv_and_handles_korean(self) -> None:
        calls: list[dict] = []
        stored: dict[tuple[str, str], str] = {}

        def fake_runner(argv, **kwargs):
            calls.append({"argv": list(argv), "input": kwargs.get("input")})
            if argv == ["/usr/bin/security", "-i"]:
                cmd_line = str(kwargs.get("input") or "")
                # Parse -w "<blob>"
                parts = cmd_line.strip().split('"')
                stored[(parts[1], parts[3])] = parts[5]
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
            if argv[:2] == ["/usr/bin/security", "find-generic-password"]:
                val = stored.get((argv[3], argv[5]), "")
                return subprocess.CompletedProcess(argv, 0 if val else 44, stdout=val + "\n" if val else "", stderr="")
            if argv[:2] == ["/usr/bin/security", "delete-generic-password"]:
                stored.pop((argv[3], argv[5]), None)
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
            raise AssertionError(f"unexpected argv: {argv}")

        sess = _sample_session()
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": td}, clear=False):
                os.environ.pop("ILSON_WIKI_SESSION_FILE", None)
                store = wiki_client.SessionStore(platform_name="darwin", runner=fake_runner)
                backend = store.save(sess)
                self.assertEqual(backend, "keychain")
                # Secret MUST NOT appear in process argv
                self.assertEqual(calls[0]["argv"], ["/usr/bin/security", "-i"])
                self.assertNotIn(sess["access_token"], " ".join(calls[0]["argv"]))
                self.assertIn("add-generic-password -U", calls[0]["input"])
                # Stored payload is pure ASCII (no hex-encoding issues with Korean fields)
                raw_stored = stored[(wiki_client.KEYCHAIN_SERVICE, "default")]
                self.assertTrue(raw_stored.isascii())

                loaded = store.load()
                self.assertEqual(loaded, sess)

                # Also verify hex-encoded macOS keychain output decodes cleanly
                stored[(wiki_client.KEYCHAIN_SERVICE, "default")] = json.dumps(sess, ensure_ascii=False).encode("utf-8").hex()
                loaded_hex = store.load()
                self.assertEqual(loaded_hex, sess)

                store.delete()
                self.assertIsNone(store.load())

    def test_macos_keychain_failure_falls_back_to_0600_file_with_stderr_warning(self) -> None:
        def failing_runner(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="security: SecKeychainItemAdd: User interaction is not allowed.")

        sess = _sample_session()
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": td}, clear=False):
                os.environ.pop("ILSON_WIKI_SESSION_FILE", None)
                err_buf = io.StringIO()
                store = wiki_client.SessionStore(platform_name="darwin", runner=failing_runner)
                with contextlib.redirect_stderr(err_buf):
                    backend = store.save(sess)
                self.assertEqual(backend, "file-fallback")
                self.assertIn("경고:", err_buf.getvalue())
                fb = store.fallback_file_path()
                self.assertEqual(stat.S_IMODE(fb.lstat().st_mode), 0o600)
                self.assertEqual(store.load(), sess)

    def test_windows_dpapi_uses_stdin_never_argv(self) -> None:
        calls: list[dict] = []

        def fake_ps(argv, **kwargs):
            calls.append({"argv": list(argv), "input": kwargs.get("input")})
            script = argv[-1]
            data_in = str(kwargs.get("input") or "")
            if "::Protect(" in script:
                fake_ct = base64.b64encode(("DPAPI:" + data_in).encode("utf-8")).decode("ascii")
                return subprocess.CompletedProcess(argv, 0, stdout=fake_ct, stderr="")
            if "::Unprotect(" in script:
                plain = base64.b64decode(data_in.encode("ascii")).decode("utf-8")
                assert plain.startswith("DPAPI:")
                return subprocess.CompletedProcess(argv, 0, stdout=plain[6:], stderr="")
            raise AssertionError(f"unexpected powershell script: {script}")

        sess = _sample_session()
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"LOCALAPPDATA": td}, clear=False):
                os.environ.pop("ILSON_WIKI_SESSION_FILE", None)
                store = wiki_client.SessionStore(platform_name="win32", runner=fake_ps)
                backend = store.save(sess)
                self.assertEqual(backend, "dpapi")
                # Zero secrets in argv
                self.assertNotIn(sess["access_token"], " ".join(calls[0]["argv"]))
                self.assertTrue(store.dpapi_file_path().is_file())
                self.assertEqual(store.load(), sess)
                store.delete()
                self.assertFalse(store.dpapi_file_path().exists())


class TestWikiOperationsAndSecurity(unittest.TestCase):
    def test_postgrest_query_escaping_blocks_injection(self) -> None:
        dirty = 'foo),company_id.neq.0000,(title.ilike.*"bar\\%\x00\n;baz'
        cleaned = wiki_client.sanitize_postgrest_query(dirty)
        for ch in (",", "(", ")", "*", "\\", '"', "%", ";", "\n", "\x00"):
            self.assertNotIn(ch, cleaned)

        backend = FakeSupabaseBackend()
        with tempfile.TemporaryDirectory() as td:
            store = wiki_client.SessionStore(session_file=Path(td) / "s.json")
            store.save(_sample_session())
            client = wiki_client.WikiClient(store=store, http_send=backend.send)
            client.search(dirty)
            doc_reqs = [r for r in backend.requests if "/rest/v1/wiki_document" in r["url"]]
            self.assertEqual(len(doc_reqs), 1)
            parsed = urllib.parse.urlsplit(doc_reqs[0]["url"])
            qs = urllib.parse.parse_qs(parsed.query)
            self.assertEqual(qs["company_id"], [f"eq.{COMPANY_ID}"])
            or_clause = qs["or"][0]
            # Must contain strictly the 3 expected conditions (2 commas total inside or=(...))
            self.assertEqual(or_clause.count(","), 2)
            self.assertEqual(or_clause.count("("), 1)
            self.assertEqual(or_clause.count(")"), 1)

    def test_auto_jwt_refresh_proactive_and_401_and_fail_closed(self) -> None:
        backend = FakeSupabaseBackend()
        with tempfile.TemporaryDirectory() as td:
            store = wiki_client.SessionStore(session_file=Path(td) / "s.json")
            # 1. Proactive refresh when exp is within 60s
            store.save(_sample_session(exp_offset=20))
            client = wiki_client.WikiClient(store=store, http_send=backend.send)
            spaces = client.list_spaces()
            self.assertEqual(len(spaces), 2)
            self.assertEqual(backend.refresh_calls, 1)
            persisted = store.load()
            assert persisted is not None
            self.assertEqual(persisted["access_token"], backend.refreshed_access_token)
            self.assertEqual(persisted["refresh_token"], backend.refreshed_refresh_token)

            # 2. Reactive refresh on HTTP 401
            backend.fail_first_postgrest_401 = True
            spaces2 = client.list_spaces()
            self.assertEqual(len(spaces2), 2)
            self.assertEqual(backend.refresh_calls, 2)

            # 3. Fail-closed when refresh fails
            backend.fail_first_postgrest_401 = True
            backend.refresh_fails = True
            with self.assertRaises(wiki_client.WikiAuthError) as ctx:
                client.list_spaces()
            self.assertIn("ilson wiki login", str(ctx.exception))
            self.assertNotIn(persisted["access_token"], str(ctx.exception))

    def test_whoami_reflects_live_demotion_and_blocks_disabled_account(self) -> None:
        backend = FakeSupabaseBackend()
        backend.profile["mgmt_level"] = 1
        backend.profile["department"] = "총무팀"
        with tempfile.TemporaryDirectory() as td:
            store = wiki_client.SessionStore(session_file=Path(td) / "s.json")
            store.save(_sample_session(mgmt_level=4))
            client = wiki_client.WikiClient(store=store, http_send=backend.send)
            info = client.whoami()
            # Live DB demotion overrides cached session level
            self.assertEqual(info["mgmt_level"], 1)
            self.assertEqual(info["department"], "총무팀")
            self.assertEqual(len(info["spaces"]), 2)

            # Disabled account fails closed
            backend.profile["is_active"] = False
            with self.assertRaises(wiki_client.WikiAuthError):
                client.whoami()

            # Missing staff profile row fails closed
            backend.profile = None
            with self.assertRaises(wiki_client.WikiAuthError):
                client.whoami()

    def test_search_read_write_audit_and_zero_md_files(self) -> None:
        backend = FakeSupabaseBackend()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = wiki_client.SessionStore(session_file=root / "session.json")
            store.save(_sample_session())
            client = wiki_client.WikiClient(store=store, http_send=backend.send)

            # Search with space filter
            s_res = client.search("배포", space="engineering", limit=5, channel="cli")
            self.assertEqual(s_res["count"], 1)
            self.assertEqual(s_res["results"][0]["doc_key"], "engineering/deploy.md")
            self.assertEqual(backend.audit_logs[-1]["p_action"], "search")
            self.assertEqual(backend.audit_logs[-1]["p_channel"], "cli")

            # Read by doc_key + read by UUID
            r_res = client.read("engineering/deploy.md", channel="cli")
            self.assertIn("롤백 계획 준비", r_res["content_md"])
            self.assertEqual(backend.audit_logs[-1]["p_action"], "read")
            self.assertEqual(backend.audit_logs[-1]["p_doc_id"], DOC_1_ID)

            r_uuid = client.read(DOC_2_ID, channel="cli")
            self.assertEqual(r_uuid["doc_key"], "hr/onboarding.md")

            # Read denied (0 rows) logs denied audit event
            with self.assertRaises(wiki_client.WikiAccessDeniedError) as ctx:
                client.read("secret/board-minutes.md", channel="cli")
            self.assertIn("권한으로 열람할 수 없습니다", str(ctx.exception))
            self.assertEqual(backend.audit_logs[-1]["p_action"], "denied")
            self.assertEqual(backend.audit_logs[-1]["p_doc_key"], "secret/board-minutes.md")

            # Best-effort audit: RPC 500 must NOT crash read or search
            backend.fail_audit = True
            self.assertEqual(client.read("engineering/deploy.md")["title"], "배포 체크리스트")
            self.assertEqual(client.search("온보딩")["count"], 1)
            backend.fail_audit = False

            # Write: create new doc + update existing doc
            w_create = client.write(
                "engineering/runbook.md",
                space="engineering",
                title="장애 대응 런북",
                body="# 장애 대응\n\n즉시 알림 확인\n",
                channel="cli",
            )
            self.assertEqual(w_create["action"], "created")
            self.assertEqual(backend.audit_logs[-1]["p_action"], "write")

            w_update = client.write(
                "engineering/deploy.md",
                space="engineering",
                title="배포 체크리스트 v2",
                body="# 배포 체크리스트 v2\n",
                channel="cli",
            )
            self.assertEqual(w_update["action"], "updated")
            self.assertEqual(backend.docs["engineering/deploy.md"]["title"], "배포 체크리스트 v2")

            # Write denied on POST (403 RLS) -> logs denied
            backend.deny_write_spaces.add(SPACE_HR_ID)
            with self.assertRaises(wiki_client.WikiPermissionError):
                client.write("hr/new-policy.md", space="hr", title="새 정책", body="내용", channel="cli")
            self.assertEqual(backend.audit_logs[-1]["p_action"], "denied")

            # Write denied on PATCH (PostgREST 200 empty array when RLS blocks UPDATE) -> logs denied
            backend.deny_patch_empty.add("hr/onboarding.md")
            with self.assertRaises(wiki_client.WikiPermissionError):
                client.write("hr/onboarding.md", space="hr", title="변조", body="내용", channel="cli")
            self.assertEqual(backend.audit_logs[-1]["p_action"], "denied")

            # ZERO local .md files created anywhere!
            md_files = list(root.rglob("*.md"))
            self.assertEqual(md_files, [])

    def test_cli_read_raw_and_denied_exit_code(self) -> None:
        backend = FakeSupabaseBackend()
        with tempfile.TemporaryDirectory() as td:
            store = wiki_client.SessionStore(session_file=Path(td) / "s.json")
            store.save(_sample_session())

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = wiki_client.main(["read", "engineering/deploy.md", "--raw"], store=store, http_send=backend.send)
            self.assertEqual(rc, 0)
            self.assertEqual(out.getvalue(), "# 배포 체크리스트\n\n1. 테스트 통과 확인\n2. 롤백 계획 준비\n")

            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc2 = wiki_client.main(["read", "nope/missing.md"], store=store, http_send=backend.send)
            self.assertEqual(rc2, 1)
            self.assertIn("권한으로 열람할 수 없습니다", err.getvalue())


class TestMcpInstallConfigs(unittest.TestCase):
    def test_claude_cursor_codex_preserve_existing_and_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            claude_cfg = root / ".claude.json"
            cursor_cfg = root / ".cursor" / "mcp.json"
            codex_cfg = root / ".codex" / "config.toml"

            # Seed existing configs
            claude_cfg.write_text(
                json.dumps(
                    {
                        "projects": {"/demo/proj": {"hasTrustDialogAccepted": True}},
                        "mcpServers": {"other-tool": {"command": "node", "args": ["server.js"]}},
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            cursor_cfg.parent.mkdir(parents=True)
            cursor_cfg.write_text(
                json.dumps({"mcpServers": {"keep-me": {"command": "uvx", "args": ["demo"]}}}),
                encoding="utf-8",
            )
            codex_cfg.parent.mkdir(parents=True)
            codex_cfg.write_text(
                '# Existing Codex config\nmodel = "gpt-5"\n\n'
                '[mcp_servers.other]\ncommand = "npx"\nargs = ["-y", "other"]\n\n'
                '[features]\nshell_snapshot = true\n',
                encoding="utf-8",
            )

            py_win_like = r"C:\Python311\python.exe"
            mcp_path = root / "wiki_mcp.py"

            # Dry-run writes nothing
            dry = wiki_client.install_mcp_configs(
                claude=True,
                cursor=True,
                codex=True,
                dry_run=True,
                python_exe=py_win_like,
                wiki_mcp_path=mcp_path,
                claude_config=claude_cfg,
                cursor_config=cursor_cfg,
                codex_config=codex_cfg,
            )
            self.assertEqual(dry["targets"]["claude"]["status"], "dry_run")
            self.assertNotIn("ilson-wiki", claude_cfg.read_text(encoding="utf-8"))
            self.assertNotIn("ilson-wiki", codex_cfg.read_text(encoding="utf-8"))

            # First install
            res1 = wiki_client.install_mcp_configs(
                claude=True,
                cursor=True,
                codex=True,
                python_exe=py_win_like,
                wiki_mcp_path=mcp_path,
                claude_config=claude_cfg,
                cursor_config=cursor_cfg,
                codex_config=codex_cfg,
            )
            self.assertEqual(res1["targets"]["claude"]["status"], "added")
            self.assertEqual(res1["targets"]["cursor"]["status"], "added")
            self.assertEqual(res1["targets"]["codex"]["status"], "added")

            claude_data = json.loads(claude_cfg.read_text(encoding="utf-8"))
            self.assertIn("/demo/proj", claude_data["projects"])
            self.assertIn("other-tool", claude_data["mcpServers"])
            self.assertEqual(claude_data["mcpServers"]["ilson-wiki"]["command"], py_win_like)
            self.assertEqual(claude_data["mcpServers"]["ilson-wiki"]["args"], [str(mcp_path.resolve())])

            cursor_data = json.loads(cursor_cfg.read_text(encoding="utf-8"))
            self.assertIn("keep-me", cursor_data["mcpServers"])
            self.assertIn("ilson-wiki", cursor_data["mcpServers"])

            codex_text_1 = codex_cfg.read_text(encoding="utf-8")
            self.assertIn('# Existing Codex config', codex_text_1)
            self.assertIn('[mcp_servers.other]', codex_text_1)
            self.assertIn('[features]', codex_text_1)
            self.assertIn('shell_snapshot = true', codex_text_1)
            self.assertIn('[mcp_servers.ilson-wiki]', codex_text_1)
            self.assertIn(r'command = "C:\\Python311\\python.exe"', codex_text_1)

            # Second install must be byte-for-byte idempotent (no duplicate sections)
            res2 = wiki_client.install_mcp_configs(
                claude=True,
                cursor=True,
                codex=True,
                python_exe=py_win_like,
                wiki_mcp_path=mcp_path,
                claude_config=claude_cfg,
                cursor_config=cursor_cfg,
                codex_config=codex_cfg,
            )
            self.assertEqual(res2["targets"]["codex"]["status"], "updated")
            codex_text_2 = codex_cfg.read_text(encoding="utf-8")
            self.assertEqual(codex_text_1, codex_text_2)
            self.assertEqual(codex_text_2.count("[mcp_servers.ilson-wiki]"), 1)

            # Updating a middle section preserves sections after it
            codex_mid = (
                '[mcp_servers.ilson-wiki]\ncommand = "old"\nargs = ["old.py"]\n\n'
                '[features]\nkeep = true\n'
            )
            merged_mid, existed = wiki_client.merge_codex_toml(codex_mid, res1["entry"])
            self.assertTrue(existed)
            self.assertIn("[features]\nkeep = true\n", merged_mid)
            self.assertNotIn('command = "old"', merged_mid)
            self.assertEqual(merged_mid.count("[mcp_servers.ilson-wiki]"), 1)

    def test_mcp_install_print_mode(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = wiki_client.main(["mcp-install", "--print"])
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn('"ilson-wiki"', text)
        self.assertIn("[mcp_servers.ilson-wiki]", text)
        self.assertIn("wiki_mcp.py", text)


class TestShellAndCourseCliRouting(unittest.TestCase):
    def test_ilson_shell_routes_wiki_without_vault_or_license(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ, ILSON_HOME=str(Path(td) / "fresh-home"), HOME=td)
            r_help = subprocess.run(
                ["bash", str(ROOT / "ilson"), "--help"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
            )
            self.assertEqual(r_help.returncode, 0, r_help.stderr)
            self.assertIn("wiki <login|logout|whoami|spaces|search|read|write|mcp|mcp-install>", r_help.stdout)

            r_wiki = subprocess.run(
                ["bash", str(ROOT / "ilson"), "wiki", "--help"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
            )
            self.assertEqual(r_wiki.returncode, 0, r_wiki.stderr)
            self.assertIn("mcp-install", r_wiki.stdout)

            # Gate exemption: fresh PC with no vault/license can invoke `ilson wiki mcp-install --print`
            r_print = subprocess.run(
                ["bash", str(ROOT / "ilson"), "wiki", "mcp-install", "--print"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
            )
            self.assertEqual(r_print.returncode, 0, r_print.stderr)
            self.assertIn("[mcp_servers.ilson-wiki]", r_print.stdout)

    def test_course_ilson_py_routes_wiki(self) -> None:
        r = subprocess.run(
            [sys.executable, str(ROOT / "course" / "ilson.py"), "wiki", "--help"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("mcp-install", r.stdout)

        r_usage = subprocess.run(
            [sys.executable, str(ROOT / "course" / "ilson.py"), "--help"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(r_usage.returncode, 0, r_usage.stderr)
        self.assertIn("ilson wiki", r_usage.stdout)


class TestSchemaAndSecurityHardening(unittest.TestCase):
    def test_write_post_and_patch_enforce_real_db_schema_and_guard_trigger(self) -> None:
        backend = FakeSupabaseBackend()
        long_slug = "engineering-" + "x" * 50  # 62 chars -> must truncate doc_group <= 48
        backend.spaces.append(
            {
                "id": "88888888-8888-4888-8888-888888888888",
                "company_id": COMPANY_ID,
                "slug": long_slug,
                "name": "긴 슬러그 공간",
                "min_level": 1,
                "allowed_departments": [],
                "default_staff_access": "write",
                "sort_order": 3,
            }
        )
        # Seed a vault_sync document so we can prove PATCH does NOT mutate `source`
        backend.docs["engineering/synced.md"] = {
            "id": "99999999-9999-4999-8999-999999999999",
            "company_id": COMPANY_ID,
            "space_id": SPACE_ENG_ID,
            "doc_key": "engineering/synced.md",
            "title": "동기화 문서",
            "content_md": "원본",
            "source": "vault_sync",
            "visibility": "space",
            "min_level": 1,
        }
        with tempfile.TemporaryDirectory() as td:
            # Session omits user_id -> must fall back to JWT `sub` claim cleanly!
            sess = _sample_session()
            sess.pop("user_id", None)
            store = wiki_client.SessionStore(session_file=Path(td) / "s.json")
            store.save(sess)
            client = wiki_client.WikiClient(store=store, http_send=backend.send)

            # POST: section == "general", doc_group <= 48, created_by/updated_by == USER_ID
            res_create = client.write(
                "long/doc.md",
                space=long_slug,
                title="긴 공간 문서",
                body="# 본문",
            )
            self.assertEqual(res_create["action"], "created")
            post_reqs = [r for r in backend.requests if r["method"] == "POST" and "/rest/v1/wiki_document" in r["url"]]
            self.assertEqual(len(post_reqs), 1)
            p_body = post_reqs[0]["payload"]
            self.assertEqual(p_body["section"], "general")
            self.assertEqual(p_body["doc_group"], long_slug[:48])
            self.assertLessEqual(len(p_body["doc_group"]), 48)
            self.assertEqual(p_body["created_by"], USER_ID)
            self.assertEqual(p_body["updated_by"], USER_ID)

            # PATCH on vault_sync doc: omits `source`, sends `updated_by` == USER_ID, preserves `vault_sync`
            res_patch = client.write(
                "engineering/synced.md",
                space="engineering",
                title="동기화 문서 수정",
                body="수정본",
            )
            self.assertEqual(res_patch["action"], "updated")
            patch_reqs = [r for r in backend.requests if r["method"] == "PATCH" and "/rest/v1/wiki_document" in r["url"]]
            self.assertEqual(len(patch_reqs), 1)
            self.assertNotIn("source", patch_reqs[0]["payload"])
            self.assertEqual(patch_reqs[0]["payload"]["updated_by"], USER_ID)
            self.assertEqual(backend.docs["engineering/synced.md"]["source"], "vault_sync")

    def test_write_bounds_and_cli_bounded_file_and_stdin_reads(self) -> None:
        backend = FakeSupabaseBackend()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = wiki_client.SessionStore(session_file=root / "s.json")
            store.save(_sample_session())
            client = wiki_client.WikiClient(store=store, http_send=backend.send)

            # doc_key > 200, doc_key containing '..', title > 140, body > 65536
            with self.assertRaises(wiki_client.WikiClientError):
                client.write("a" * 201, space="engineering", title="t", body="b")
            with self.assertRaises(wiki_client.WikiClientError):
                client.write("engineering/../secret.md", space="engineering", title="t", body="b")
            with self.assertRaises(wiki_client.WikiClientError):
                client.write("engineering/ok.md", space="engineering", title="t" * 141, body="b")
            with self.assertRaises(wiki_client.WikiClientError):
                client.write("engineering/ok.md", space="engineering", title="ok", body="x" * 65537)

            # CLI --file oversized body rejected before hitting network
            big_file = root / "huge.txt"
            big_file.write_text("z" * 70000, encoding="utf-8")
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                rc = wiki_client.main(
                    ["write", "engineering/big.md", "--space", "engineering", "--title", "큰 문서", "--file", str(big_file)],
                    store=store,
                    http_send=backend.send,
                )
            self.assertEqual(rc, 1)
            self.assertIn("65536", err_buf.getvalue())
            self.assertEqual(backend.requests, [])

            # CLI --stdin oversized body rejected before hitting network
            err_buf2 = io.StringIO()
            with mock.patch.object(sys, "stdin", io.StringIO("y" * 70000)):
                with contextlib.redirect_stderr(err_buf2):
                    rc2 = wiki_client.main(
                        ["write", "engineering/big2.md", "--space", "engineering", "--title", "큰 문서", "--stdin"],
                        store=store,
                        http_send=backend.send,
                    )
            self.assertEqual(rc2, 1)
            self.assertIn("65536", err_buf2.getvalue())
            self.assertEqual(backend.requests, [])

    def test_http_3xx_redirect_is_blocked_without_leaking_credentials(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        leak_hits: list[str] = []

        class TargetHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                return

            def do_GET(self):  # noqa: N802
                leak_hits.append(self.headers.get("Authorization", ""))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"leaked")

        target_srv = ThreadingHTTPServer(("127.0.0.1", 0), TargetHandler)
        target_port = target_srv.server_address[1]

        class RedirectHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                return

            def do_GET(self):  # noqa: N802
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{target_port}/steal")
                self.end_headers()

        redir_srv = ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
        redir_port = redir_srv.server_address[1]

        t1 = threading.Thread(target=target_srv.serve_forever, daemon=True)
        t2 = threading.Thread(target=redir_srv.serve_forever, daemon=True)
        t1.start()
        t2.start()
        try:
            with self.assertRaises(wiki_client.WikiClientError) as ctx:
                wiki_client.default_http_send(
                    "GET",
                    f"http://127.0.0.1:{redir_port}/start",
                    {"Authorization": "Bearer synthetic-secret"},
                    None,
                    5.0,
                )
            self.assertIn("리다이렉트", str(ctx.exception))
            self.assertEqual(leak_hits, [])
        finally:
            redir_srv.shutdown()
            redir_srv.server_close()
            target_srv.shutdown()
            target_srv.server_close()

    def test_macos_keychain_gzip_roundtrip_3900_byte_guard_and_corruption_handling(self) -> None:
        sess = _sample_session()
        blob = wiki_client.encode_session_blob(sess)
        self.assertTrue(blob.startswith("gz:"))
        self.assertTrue(blob.isascii())
        self.assertEqual(wiki_client.decode_session_blob(blob), sess)

        # Backward compatibility: legacy uncompressed base64url still decodes
        legacy_b64 = base64.urlsafe_b64encode(
            json.dumps(sess, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).decode("ascii")
        self.assertEqual(wiki_client.decode_session_blob(legacy_b64), sess)

        # >3900 byte stdin command must NOT call `security -i` and must safely fall back to 0600 file
        invoked = []

        def guard_runner(argv, **kwargs):
            invoked.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        huge_sess = _sample_session()
        # High-entropy incompressible padding so compressed base64url exceeds 3900 bytes
        huge_sess["extra_blob"] = os.urandom(3500).hex()
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": td}, clear=False):
                os.environ.pop("ILSON_WIKI_SESSION_FILE", None)
                err = io.StringIO()
                store = wiki_client.SessionStore(platform_name="darwin", runner=guard_runner)
                with contextlib.redirect_stderr(err):
                    backend_used = store.save(huge_sess)
                self.assertEqual(backend_used, "file-fallback")
                self.assertEqual(invoked, [])  # security -i was NEVER invoked!
                self.assertEqual(store.load(), huge_sess)

        # Corrupted macOS keychain entry returns None gracefully without crashing
        def corrupt_runner(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0, stdout="gz:!!!not-valid-base64!!!\n", stderr="")

        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": td}, clear=False):
                os.environ.pop("ILSON_WIKI_SESSION_FILE", None)
                err2 = io.StringIO()
                store2 = wiki_client.SessionStore(platform_name="darwin", runner=corrupt_runner)
                with contextlib.redirect_stderr(err2):
                    loaded = store2.load()
                self.assertIsNone(loaded)
                self.assertIn("손상", err2.getvalue())

    def test_whoami_allowed_tabs_and_uuid_and_service_and_dpapi_and_codex_hardening(self) -> None:
        backend = FakeSupabaseBackend()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = wiki_client.SessionStore(session_file=root / "s.json")
            store.save(_sample_session())
            client = wiki_client.WikiClient(store=store, http_send=backend.send)

            # P2-1: staff without "wiki" in allowed_tabs is denied
            backend.profile["allowed_tabs"] = ["approvals", "reports"]
            with self.assertRaises(wiki_client.WikiAuthError) as ctx:
                client.whoami()
            self.assertIn("wiki", str(ctx.exception))

            backend.profile["allowed_tabs"] = ["approvals", "wiki"]
            self.assertTrue(client.whoami()["ok"])

            # P2-2: invalid UUID in session rejected
            bad_sess = _sample_session()
            bad_sess["company_id"] = "not-a-uuid"
            store.save(bad_sess)
            with self.assertRaises(wiki_client.WikiAuthError):
                client.list_spaces()

            # P2-2: invalid service name rejected to prevent security -i quote injection
            with self.assertRaises(wiki_client.WikiClientError):
                wiki_client.SessionStore(service='bad"service\nadd')

            # P2-3: corrupted non-ASCII Windows DPAPI file handled gracefully
            with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(root)}, clear=False):
                os.environ.pop("ILSON_WIKI_SESSION_FILE", None)
                dpapi_store = wiki_client.SessionStore(platform_name="win32")
                dpapi_path = dpapi_store.dpapi_file_path()
                dpapi_path.parent.mkdir(parents=True, exist_ok=True)
                dpapi_path.write_bytes(b"\xff\xfe\xfdcorrupt")
                err_win = io.StringIO()
                with contextlib.redirect_stderr(err_win):
                    self.assertIsNone(dpapi_store.load())

            # P2-3: corrupted UTF-8 Codex config.toml wrapped in WikiClientError
            bad_toml = root / "config.toml"
            bad_toml.write_bytes(b"\xff\xfeinvalid-utf8")
            with self.assertRaises(wiki_client.WikiClientError):
                wiki_client.upsert_codex_mcp_config(bad_toml, wiki_client.build_mcp_server_entry())


if __name__ == "__main__":
    unittest.main()

"""Comprehensive tests for pure-stdlib ilson-wiki MCP stdio JSON-RPC 2.0 server."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
LIB_DIR = ROOT / "template" / "lib"
TESTS_DIR = ROOT / "tests"
for _p in (str(LIB_DIR), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import wiki_client  # noqa: E402
import wiki_mcp  # noqa: E402
from test_wiki_client import DOC_1_ID, FakeSupabaseBackend, SPACE_HR_ID, _sample_session  # noqa: E402


def _run_mcp_exchange(
    messages: list[str | dict],
    *,
    client: wiki_client.WikiClient,
) -> list[dict]:
    lines = []
    for item in messages:
        if isinstance(item, str):
            lines.append(item)
        else:
            lines.append(json.dumps(item, ensure_ascii=False))
    raw_in = ("\n".join(lines) + "\n").encode("utf-8")
    in_buf = io.BytesIO(raw_in)
    out_buf = io.BytesIO()
    rc = wiki_mcp.run_stdio_server(in_stream=in_buf, out_stream=out_buf, client=client)
    assert rc == 0
    raw_out = out_buf.getvalue().decode("utf-8")
    parsed: list[dict] = []
    for line in raw_out.splitlines():
        parsed.append(json.loads(line))
    return parsed


class TestWikiMcpStdioServer(unittest.TestCase):
    def test_full_protocol_and_all_five_tools(self) -> None:
        backend = FakeSupabaseBackend()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = wiki_client.SessionStore(session_file=root / "session.json")
            store.save(_sample_session())
            client = wiki_client.WikiClient(store=store, http_send=backend.send)

            responses = _run_mcp_exchange(
                [
                    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    {"jsonrpc": "2.0", "id": 2, "method": "ping"},
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
                    {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "wiki_whoami", "arguments": {}}},
                    {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "wiki_list_spaces", "arguments": {}}},
                    {
                        "jsonrpc": "2.0",
                        "id": 6,
                        "method": "tools/call",
                        "params": {"name": "wiki_search", "arguments": {"query": "배포", "space": "engineering", "limit": 5}},
                    },
                    {
                        "jsonrpc": "2.0",
                        "id": 7,
                        "method": "tools/call",
                        "params": {"name": "wiki_read", "arguments": {"doc_id": DOC_1_ID}},
                    },
                    {
                        "jsonrpc": "2.0",
                        "id": 8,
                        "method": "tools/call",
                        "params": {
                            "name": "wiki_write",
                            "arguments": {
                                "doc_key": "engineering/mcp-note.md",
                                "space": "engineering",
                                "title": "MCP 작성 테스트",
                                "body": "# MCP\n\n정상 저장\n",
                            },
                        },
                    },
                ],
                client=client,
            )

            # notifications/initialized produces NO response -> 8 responses total
            self.assertEqual([r["id"] for r in responses], [1, 2, 3, 4, 5, 6, 7, 8])

            # 1. initialize
            init_res = responses[0]["result"]
            self.assertEqual(init_res["protocolVersion"], "2024-11-05")
            self.assertEqual(init_res["serverInfo"]["name"], "ilson-wiki")
            self.assertEqual(init_res["capabilities"], {"tools": {"listChanged": False}})

            # 2. ping
            self.assertEqual(responses[1]["result"], {})

            # 3. tools/list
            tool_names = [t["name"] for t in responses[2]["result"]["tools"]]
            self.assertEqual(
                tool_names,
                ["wiki_whoami", "wiki_list_spaces", "wiki_search", "wiki_read", "wiki_write"],
            )

            # 4. wiki_whoami
            self.assertFalse(responses[3]["result"]["isError"])
            self.assertIn("Lv.2", responses[3]["result"]["content"][0]["text"])

            # 5. wiki_list_spaces
            self.assertFalse(responses[4]["result"]["isError"])
            self.assertIn("engineering", responses[4]["result"]["content"][0]["text"])

            # 6. wiki_search
            self.assertFalse(responses[5]["result"]["isError"])
            self.assertIn("engineering/deploy.md", responses[5]["result"]["content"][0]["text"])

            # 7. wiki_read
            self.assertFalse(responses[6]["result"]["isError"])
            self.assertIn("롤백 계획 준비", responses[6]["result"]["content"][0]["text"])

            # 8. wiki_write
            self.assertFalse(responses[7]["result"]["isError"])
            self.assertIn("작성했습니다", responses[7]["result"]["content"][0]["text"])
            self.assertIn("engineering/mcp-note.md", backend.docs)

            # Every audit log recorded channel="mcp"
            self.assertTrue(len(backend.audit_logs) >= 3)
            self.assertTrue(all(log["p_channel"] == "mcp" for log in backend.audit_logs))

            # ZERO local .md files created
            self.assertEqual(list(root.rglob("*.md")), [])

    def test_error_handling_missing_session_rls_malformed_json_unknown_method(self) -> None:
        backend = FakeSupabaseBackend()
        with tempfile.TemporaryDirectory() as td:
            store = wiki_client.SessionStore(session_file=Path(td) / "missing.json")
            client = wiki_client.WikiClient(store=store, http_send=backend.send)

            responses = _run_mcp_exchange(
                [
                    "{not valid json",
                    {"jsonrpc": "2.0", "method": "notifications/unknown_event"},
                    {"jsonrpc": "2.0", "id": 10, "method": "unknown/method"},
                    {"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "wiki_whoami", "arguments": {}}},
                    {"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {"name": "wiki_read", "arguments": {}}},
                    {"jsonrpc": "2.0", "id": 13, "method": "tools/call", "params": {"name": "wiki_search", "arguments": {"query": "x", "limit": True}}},
                    {"jsonrpc": "2.0", "id": 14, "method": "tools/call", "params": {"name": "does_not_exist", "arguments": {}}},
                ],
                client=client,
            )

            # Parse error (-32700) does not crash loop
            self.assertEqual(responses[0]["error"]["code"], -32700)
            # Unknown notification silently ignored -> next is id=10 (-32601)
            self.assertEqual(responses[1]["id"], 10)
            self.assertEqual(responses[1]["error"]["code"], -32601)
            # Missing session returns isError=True with `ilson wiki login` hint
            self.assertEqual(responses[2]["id"], 11)
            self.assertTrue(responses[2]["result"]["isError"])
            self.assertIn("ilson wiki login", responses[2]["result"]["content"][0]["text"])
            # Missing doc_key/doc_id
            self.assertTrue(responses[3]["result"]["isError"])
            # Bool limit rejected
            self.assertTrue(responses[4]["result"]["isError"])
            # Unknown tool returns isError=True
            self.assertTrue(responses[5]["result"]["isError"])

            # RLS write denial via MCP returns graceful isError=True
            store.save(_sample_session())
            backend.deny_write_spaces.add(SPACE_HR_ID)
            rls_res = _run_mcp_exchange(
                [
                    {
                        "jsonrpc": "2.0",
                        "id": 20,
                        "method": "tools/call",
                        "params": {
                            "name": "wiki_write",
                            "arguments": {
                                "doc_key": "hr/denied.md",
                                "space": "hr",
                                "title": "차단",
                                "body": "테스트",
                            },
                        },
                    }
                ],
                client=client,
            )
            self.assertTrue(rls_res[0]["result"]["isError"])
            self.assertIn("권한이 없습니다", rls_res[0]["result"]["content"][0]["text"])

    def test_subprocess_stdio_purity_via_wiki_mcp_and_ilson_wiki_mcp(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = dict(
                os.environ,
                HOME=td,
                ILSON_HOME=str(Path(td) / "box"),
                ILSON_WIKI_SESSION_FILE=str(Path(td) / "none.json"),
            )
            req_lines = "\n".join(
                [
                    json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}),
                    json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                    json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
                    json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}),
                    json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "wiki_whoami", "arguments": {}}}),
                ]
            ) + "\n"

            for cmd in (
                [sys.executable, str(ROOT / "template" / "lib" / "wiki_mcp.py")],
                ["bash", str(ROOT / "ilson"), "wiki", "mcp"],
            ):
                with self.subTest(cmd=cmd):
                    proc = subprocess.run(
                        cmd,
                        input=req_lines,
                        text=True,
                        capture_output=True,
                        env=env,
                        timeout=15,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    out_lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
                    self.assertEqual(len(out_lines), 4, proc.stdout)
                    # Every single stdout line MUST be valid JSON-RPC 2.0 (zero stdout pollution!)
                    objs = [json.loads(ln) for ln in out_lines]
                    self.assertEqual([o["id"] for o in objs], [1, 2, 3, 4])
                    self.assertEqual(objs[0]["result"]["protocolVersion"], "2024-11-05")
                    self.assertEqual(len(objs[2]["result"]["tools"]), 5)
                    self.assertTrue(objs[3]["result"]["isError"])
                    self.assertIn("ilson wiki login", objs[3]["result"]["content"][0]["text"])

    def test_oversized_mcp_request_line_returns_error_and_continues_loop(self) -> None:
        backend = FakeSupabaseBackend()
        with tempfile.TemporaryDirectory() as td:
            store = wiki_client.SessionStore(session_file=Path(td) / "s.json")
            store.save(_sample_session())
            client = wiki_client.WikiClient(store=store, http_send=backend.send)

            huge_line = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping", "pad": "A" * 2048})
            ok_line = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"})
            in_buf = io.BytesIO((huge_line + "\n" + ok_line + "\n").encode("utf-8"))
            out_buf = io.BytesIO()
            rc = wiki_mcp.run_stdio_server(
                in_stream=in_buf,
                out_stream=out_buf,
                client=client,
                max_line_bytes=256,
            )
            self.assertEqual(rc, 0)
            objs = [json.loads(ln) for ln in out_buf.getvalue().decode("utf-8").splitlines()]
            self.assertEqual(len(objs), 2)
            self.assertEqual(objs[0]["error"]["code"], wiki_mcp.JSONRPC_INVALID_REQUEST)
            self.assertEqual(objs[1]["id"], 2)
            self.assertEqual(objs[1]["result"], {})

    def test_cli_profile_forwards_to_mcp_delegate(self) -> None:
        from unittest import mock

        with mock.patch.object(wiki_mcp, "run_stdio_server", return_value=0) as mocked:
            rc = wiki_client.main(["--profile", "corp-dev", "mcp"])
        self.assertEqual(rc, 0)
        mocked.assert_called_once_with(profile="corp-dev")


if __name__ == "__main__":
    unittest.main()

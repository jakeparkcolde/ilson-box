#!/usr/bin/env python3
"""ilson-wiki-mcp: Pure-Stdlib MCP Stdio JSON-RPC 2.0 Server for Enterprise LLM Wiki.

Python 3.9+ standard library only (macOS + Windows + Linux).

Core Security & Protocol Invariants:
- STRICT stdout purity: ONLY newline-delimited UTF-8 JSON-RPC 2.0 objects are
  ever written to stdout. All diagnostics/warnings go strictly to stderr.
- ZERO local `.md` disk files: all wiki queries and document reads stay strictly
  in memory via the logged-in employee's personal Supabase JWT.
- All audit logs record `channel="mcp"` via `log_wiki_access`.
- Missing/expired logins and RLS denials return MCP `isError: true` responses
  with actionable Korean guidance instead of crashing the server loop.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any, BinaryIO, Optional

_LIB_DIR = str(Path(__file__).resolve().parent)
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

import wiki_client  # noqa: E402

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {
    "name": "ilson-wiki",
    "version": "1.0.0",
}

JSONRPC_PARSE_ERROR = -32700
JSONRPC_INVALID_REQUEST = -32600
JSONRPC_METHOD_NOT_FOUND = -32601
JSONRPC_INVALID_PARAMS = -32602
JSONRPC_INTERNAL_ERROR = -32603

MAX_MCP_LINE_BYTES = 4 * 1024 * 1024  # 4 MiB per JSON-RPC request line

TOOLS: list[dict[str, Any]] = [
    {
        "name": "wiki_whoami",
        "description": (
            "현재 로그인된 사내 위키 직원 정보(회사, 부서, 직급 Lv.N)와 "
            "접근 가능한 위키 공간 목록을 실시간 확인합니다. "
            "(Show current logged-in company wiki user profile, management level, department, and accessible spaces.)"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "wiki_list_spaces",
        "description": (
            "현재 직급·부서 권한(PostgreSQL RLS)으로 접근 가능한 사내 위키 공간 목록을 조회합니다. "
            "(List accessible company wiki spaces enforced by PostgreSQL RLS.)"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "wiki_search",
        "description": (
            "권한이 허용된 사내 위키 문서를 검색합니다. 로컬 .md 파일 없이 서버에서 직접 조회합니다. "
            "(Search accessible company wiki documents directly from Supabase with zero local .md files.)"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "검색어 (제목, 문서 키, 본문 검색)",
                },
                "space": {
                    "type": "string",
                    "description": "특정 위키 공간 슬러그 필터 (선택)",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 50,
                    "default": 10,
                    "description": "최대 반환 문서 수 (1~50)",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "wiki_read",
        "description": (
            "문서 키(doc_key) 또는 문서 UUID(doc_id)로 사내 위키 문서 본문을 메모리에서 직접 읽습니다. "
            "로컬 디스크에 .md 파일을 저장하지 않습니다. "
            "(Read a company wiki document by doc_key or doc_id directly in memory without caching .md files.)"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "doc_key": {
                    "type": "string",
                    "description": "문서 키 (예: hr/onboarding.md)",
                },
                "doc_id": {
                    "type": "string",
                    "description": "문서 UUID",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "wiki_write",
        "description": (
            "허용된 사내 위키 공간에 문서를 새로 작성하거나 기존 문서를 수정합니다. "
            "쓰기 권한은 서버 PostgreSQL RLS로 검증됩니다. "
            "(Create or update a company wiki document in an accessible space, enforced by server RLS.)"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "doc_key": {
                    "type": "string",
                    "description": "문서 키 (예: engineering/deploy-guide.md)",
                },
                "space": {
                    "type": "string",
                    "description": "대상 위키 공간 슬러그",
                },
                "title": {
                    "type": "string",
                    "description": "문서 제목",
                },
                "body": {
                    "type": "string",
                    "description": "마크다운 본문",
                },
            },
            "required": ["doc_key", "space", "title", "body"],
            "additionalProperties": False,
        },
    },
]


def _jsonrpc_result(req_id: Any, result: Any) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": result,
    }


def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {
            "code": code,
            "message": message,
        },
    }


def _tool_text_result(text: str, *, is_error: bool = False) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": text}],
        "isError": is_error,
    }


class WikiMcpServer:
    """Stateless JSON-RPC 2.0 dispatcher backed by `wiki_client.WikiClient`."""

    def __init__(self, client: Optional[wiki_client.WikiClient] = None) -> None:
        self.client = client or wiki_client.WikiClient()

    def _call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            if name == "wiki_whoami":
                info = self.client.whoami()
                return _tool_text_result(wiki_client.format_whoami_human(info), is_error=False)

            if name == "wiki_list_spaces":
                spaces = self.client.list_spaces()
                return _tool_text_result(wiki_client.format_spaces_human(spaces), is_error=False)

            if name == "wiki_search":
                query = arguments.get("query")
                if not isinstance(query, str) or not query.strip():
                    return _tool_text_result("오류: `query` 문자열 인자가 필요합니다.", is_error=True)
                space = arguments.get("space")
                if space is not None and not isinstance(space, str):
                    return _tool_text_result("오류: `space` 인자는 문자열이어야 합니다.", is_error=True)
                limit_raw = arguments.get("limit", 10)
                if isinstance(limit_raw, bool) or not isinstance(limit_raw, int):
                    return _tool_text_result("오류: `limit` 인자는 1~50 사이의 정수여야 합니다.", is_error=True)
                res = self.client.search(
                    query,
                    space=space.strip() if isinstance(space, str) and space.strip() else None,
                    limit=limit_raw,
                    channel="mcp",
                )
                return _tool_text_result(wiki_client.format_search_human(res), is_error=False)

            if name == "wiki_read":
                doc_id = arguments.get("doc_id")
                doc_key = arguments.get("doc_key")
                target: Optional[str] = None
                if isinstance(doc_id, str) and doc_id.strip():
                    target = doc_id.strip()
                elif isinstance(doc_key, str) and doc_key.strip():
                    target = doc_key.strip()
                if not target:
                    return _tool_text_result(
                        "오류: `doc_key` 또는 `doc_id` 중 하나를 반드시 지정해야 합니다.",
                        is_error=True,
                    )
                doc = self.client.read(target, channel="mcp")
                return _tool_text_result(wiki_client.format_read_human(doc), is_error=False)

            if name == "wiki_write":
                doc_key = arguments.get("doc_key")
                space = arguments.get("space")
                title = arguments.get("title")
                body = arguments.get("body")
                for field_name, val in (("doc_key", doc_key), ("space", space), ("title", title), ("body", body)):
                    if not isinstance(val, str):
                        return _tool_text_result(
                            f"오류: `{field_name}` 문자열 인자가 필요합니다.",
                            is_error=True,
                        )
                res = self.client.write(
                    doc_key,  # type: ignore[arg-type]
                    space=space,  # type: ignore[arg-type]
                    title=title,  # type: ignore[arg-type]
                    body=body,  # type: ignore[arg-type]
                    channel="mcp",
                )
                verb = "수정했습니다" if res.get("action") == "updated" else "작성했습니다"
                return _tool_text_result(
                    f"문서를 {verb}: [{res.get('space_slug')}] {res.get('title')} ({res.get('doc_key')})",
                    is_error=False,
                )

            return _tool_text_result(f"오류: 알 수 없는 도구입니다: {name}", is_error=True)

        except (wiki_client.WikiNotLoggedInError, wiki_client.WikiAuthError) as exc:
            return _tool_text_result(
                f"오류: {exc}\n터미널에서 `ilson wiki login` 명령으로 회사 계정에 다시 로그인해 주세요.",
                is_error=True,
            )
        except wiki_client.WikiClientError as exc:
            return _tool_text_result(f"오류: {exc}", is_error=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[ilson-wiki-mcp] unexpected tool error ({name}): {type(exc).__name__}", file=sys.stderr)
            return _tool_text_result(
                f"오류: 사내 위키 요청 처리 중 예외가 발생했습니다 ({type(exc).__name__}).",
                is_error=True,
            )

    def handle_message(self, msg: Any) -> Optional[dict[str, Any]]:
        """Process one decoded JSON-RPC 2.0 object; return response dict or None for notifications."""
        if not isinstance(msg, dict):
            return _jsonrpc_error(None, JSONRPC_INVALID_REQUEST, "Invalid Request: expected JSON object")

        has_id = "id" in msg
        req_id = msg.get("id")
        if msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            if not has_id:
                return None
            return _jsonrpc_error(req_id, JSONRPC_INVALID_REQUEST, "Invalid Request")

        method = msg["method"]
        params = msg.get("params")

        if method == "notifications/initialized":
            return None

        if method == "initialize":
            if not has_id:
                return None
            return _jsonrpc_result(
                req_id,
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {
                        "tools": {
                            "listChanged": False,
                        }
                    },
                    "serverInfo": SERVER_INFO,
                },
            )

        if method == "ping":
            if not has_id:
                return None
            return _jsonrpc_result(req_id, {})

        if method == "tools/list":
            if not has_id:
                return None
            return _jsonrpc_result(req_id, {"tools": TOOLS})

        if method == "tools/call":
            if not has_id:
                return None
            if not isinstance(params, dict) or not isinstance(params.get("name"), str) or not params.get("name"):
                return _jsonrpc_error(req_id, JSONRPC_INVALID_PARAMS, "Invalid params: `name` is required")
            args = params.get("arguments")
            if args is None:
                args = {}
            elif not isinstance(args, dict):
                return _jsonrpc_error(req_id, JSONRPC_INVALID_PARAMS, "Invalid params: `arguments` must be an object")
            result = self._call_tool(params["name"], args)
            return _jsonrpc_result(req_id, result)

        # Unknown notification (no id): ignore silently per JSON-RPC 2.0
        if not has_id:
            return None
        return _jsonrpc_error(req_id, JSONRPC_METHOD_NOT_FOUND, f"Method not found: {method}")


def run_stdio_server(
    *,
    in_stream: Optional[BinaryIO] = None,
    out_stream: Optional[BinaryIO] = None,
    client: Optional[wiki_client.WikiClient] = None,
    profile: str = wiki_client.DEFAULT_PROFILE,
    max_line_bytes: int = MAX_MCP_LINE_BYTES,
) -> int:
    """Run newline-delimited JSON-RPC 2.0 MCP server until EOF."""
    inp = in_stream if in_stream is not None else sys.stdin.buffer
    out = out_stream if out_stream is not None else sys.stdout.buffer
    if client is None:
        store = wiki_client.SessionStore(profile=profile)
        client = wiki_client.WikiClient(store=store)
    server = WikiMcpServer(client=client)

    def _emit(payload: dict[str, Any]) -> None:
        encoded = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        out.write(encoded)
        out.flush()

    while True:
        raw_line = inp.readline(max_line_bytes + 1)
        if not raw_line:
            break
        if len(raw_line) > max_line_bytes:
            # Drain remainder of oversized line in bounded chunks without buffering into RAM
            if not raw_line.endswith(b"\n"):
                while True:
                    discard = inp.readline(65536)
                    if not discard or discard.endswith(b"\n"):
                        break
            _emit(_jsonrpc_error(None, JSONRPC_INVALID_REQUEST, "Request exceeds maximum line size"))
            continue
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            text = stripped.decode("utf-8")
            msg = json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError):
            _emit(_jsonrpc_error(None, JSONRPC_PARSE_ERROR, "Parse error"))
            continue

        resp = server.handle_message(msg)
        if resp is not None:
            _emit(resp)

    return 0


def main() -> int:
    profile = wiki_client.DEFAULT_PROFILE
    argv = sys.argv[1:]
    if len(argv) == 2 and argv[0] == "--profile":
        profile = argv[1]
    return run_stdio_server(profile=profile)


if __name__ == "__main__":
    sys.exit(main())

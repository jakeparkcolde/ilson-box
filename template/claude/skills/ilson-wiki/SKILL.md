---
name: ilson-wiki
description: 사내 위키(ilson.work) 문서를 로컬 .md 파일 캐싱 없이 직원의 개인 권한(직급 Lv.N · 부서 PostgreSQL RLS)으로 검색·열람·작성한다. ilson-wiki MCP 도구 또는 ilson wiki CLI를 사용한다.
---

# 일손 사내 위키 (`ilson-wiki`)

사용자가 **"사내 위키"**, **"회사 문서 찾아줘"**, **"위키 검색"**, **"위키 문서 읽어줘"**, **"위키에 정리해줘"**, **"내 위키 권한 확인"** 등을 요청할 때 이 스킬을 사용한다.

## 핵심 보안 및 격리 원칙

- **로컬 `.md` 저장 금지**: 사내 위키 본문과 검색 결과는 절대 로컬 `.md` 파일이나 임시 파일로 저장·캐싱하지 않는다. 모든 조회는 서버에서 메모리로 직접 읽어 답변에만 사용한다.
- **개인 직원 권한(PostgreSQL RLS) 준수**: 모든 요청은 로그인한 직원 본인의 개인 JWT로 실행되며, 서버 PostgreSQL RLS가 `mgmt_level`(직급 Lv.N)과 `department`(부서)에 따라 열람·작성 권한을 실시간 강제한다. 사무소 코드나 대표 러너 자격은 사용하지 않는다.
- **권한 거부·만료 시 안전 안내**:
  - 로그인 세션이 없거나 만료·해제된 경우 터미널에서 `ilson wiki login` 재로그인을 안내한다.
  - 문서가 없거나 현재 직급·부서 권한으로 열람·수정이 거부된 경우 우회를 시도하지 말고 권한 안내를 그대로 전달한다.

## 1. MCP 도구 우선 사용 (`ilson-wiki` MCP 서버)

현재 AI 클라이언트(Claude Code, Cursor, Codex)에 `ilson-wiki` MCP 서버가 연결되어 있으면 아래 5개 도구를 우선 사용한다.

1. **`wiki_whoami`**: 현재 로그인된 회사·부서·직급(`Lv.N`)과 접근 가능한 위키 공간 목록을 실시간 확인한다.
2. **`wiki_list_spaces`**: 현재 권한으로 접근 가능한 위키 공간(`slug`, `name`, 최소 직급, 허용 부서)을 조회한다.
3. **`wiki_search`**: `query`(필수), `space`(선택 슬러그), `limit`(1~50)으로 허용된 문서를 검색한다.
4. **`wiki_read`**: `doc_key` 또는 `doc_id`(UUID)로 문서 본문을 메모리에서 직접 읽는다.
5. **`wiki_write`**: `doc_key`, `space`, `title`, `body`로 허용된 공간에 문서를 작성하거나 수정한다. 쓰기 전에 대상 공간과 제목·문서 키를 사용자에게 명확히 확인한다.

MCP 설정이 아직 연결되지 않았다면 터미널에서 아래 명령으로 등록한다.

```bash
ilson wiki mcp-install --print     # 설정 스니펫 확인
ilson wiki mcp-install --claude    # Claude Code (~/.claude.json)
ilson wiki mcp-install --cursor    # Cursor (~/.cursor/mcp.json)
ilson wiki mcp-install --codex     # Codex (~/.codex/config.toml)
ilson wiki mcp-install --all       # 전체 일괄 등록
```

## 2. 터미널 CLI 사용 (`ilson wiki`)

MCP 도구를 사용할 수 없는 터미널 환경에서는 `ilson wiki` CLI를 사용한다.

- **로그인 (브라우저 PKCE 자동 연결, OS 키체인/DPAPI 저장)**:
  ```bash
  ilson wiki login
  ```
- **로그아웃 (저장된 세션 삭제)**:
  ```bash
  ilson wiki logout
  ```
- **내 권한·공간 확인**:
  ```bash
  ilson wiki whoami
  ilson wiki spaces
  ```
- **문서 검색 · 열람 (표준출력 전용, 로컬 파일 생성 없음)**:
  ```bash
  ilson wiki search "<검색어>" [--space <슬러그>] [--limit 10]
  ilson wiki read "<문서키-또는-UUID>" [--raw]
  ```
- **문서 작성 · 수정**:
  ```bash
  ilson wiki write "<문서키>" --space "<슬러그>" --title "<제목>" --stdin <<'EOF'
  # 문서 제목
  내용...
  EOF
  ```

## 작업 흐름 가이드

1. 사용자가 사내 규정·온보딩·운영 문서를 물어보면 먼저 `wiki_search`(또는 `ilson wiki search`)로 관련 문서를 찾는다.
2. 가장 관련 높은 문서 1~3개를 `wiki_read`(또는 `ilson wiki read`)로 읽어 정확한 근거와 함께 한국어로 답변한다.
3. 문서 작성·수정 요청 시 `wiki_list_spaces`로 대상 공간 슬러그와 권한을 확인한 뒤 `wiki_write`로 반영한다.
4. 읽은 위키 내용을 로컬 프로젝트 폴더에 `.md` 파일로 복사해 두지 않는다.

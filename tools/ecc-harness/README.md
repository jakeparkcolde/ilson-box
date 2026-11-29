# ECC Harness — Instinct v2.1 + PreCompact / Context-Gate + Hook Profiles + AgentShield + Eval Harness

Python 3.9+ 표준 라이브러리만으로 동작하는 ECC 1~4 통합 공용 하네스 패키지입니다.
프로젝트 격리 자동 학습(Instinct v2.1), PreCompact 자동 체크포인트 · Context-Gate, 런타임 훅 프로파일(`minimal | standard | strict`), 에이전트 설정 계층 전담 읽기 전용 보안 감사기 + `PreToolUse` 가드(AgentShield), 그리고 `pass@k` / `pass^k` 자동 채점기 & 회귀 기준선 비교기(Eval Harness)를 포함합니다.
외부 패키지나 유료 API 호출 없이 macOS(Apple Silicon / Intel)와 Windows `ilson-box` 환경 모두에서 동일하게 동작합니다.

---

## 1. 통합 아키텍처 개요 (ECC 1~4)

```text
tools/ecc-harness/
├── __init__.py         # 패키지 메타데이터 및 공용 모듈 export (__all__)
├── redact.py           # Fail-closed 시크릿/PII 마스킹, 경로 탈출/symlink 차단, flock+os.replace 원자 저장, 손상 JSON 백업, 프로젝트 ID 계산
├── profiles.py         # 훅 프로파일(minimal | standard | strict), 환경변수/config 우선순위, 개별 비활성화(ECC_DISABLED_HOOKS)
├── shield.py           # AgentShield 5개 카테고리 정적 보안 감사기(scan), 기준선 차분(baseline-diff), PreToolUse 경량 보안 가드(guard-hook)
├── instinct.py         # Continuous Learning v2.1 (record, observe-hook, status, promote, evolve, context-inject)
├── context_gate.py     # PreCompact 체크포인트 저장, SessionStart(compact) 2줄 복원 안내, UserPromptSubmit Context-Gate
├── install_hooks.py    # ~/.claude/settings.json 멱등·무충돌 훅 설치/제거/상태 점검 및 config.json 관리기 (# ecc-harness:<id>)
├── eval_harness.py     # pass@k / pass^k 자동 평가·회귀 채점기 (validate, run, compare) 및 7종 결정론적 채점기
├── evals/
│   ├── ecc_harness_smoke.eval.json      # ECC 1~3 실전 격리 회귀 스모크 스위트 (6개 케이스)
│   └── skill_quality_template.eval.json # 스킬/프롬프트 품질 회귀 템플릿 (3개 케이스)
├── test_ecc_harness.py # TemporaryDirectory 완전 격리 단위·통합 테스트
└── README.md           # 통합 아키텍처, ilson CLI 연동, 보안·평가 예시
```

### 등록 훅 스펙 및 프로파일 매핑 (`install_hooks.py` / `profiles.py`)
| 마커 ID (`# ecc-harness:<id>`) | 이벤트 | `matcher` | 설치 프로파일 | 런타임 활성 프로파일 | 비고 |
|---|---|---|---|---|---|
| `pre-compact` | `PreCompact` | `"*"` | `minimal`, `standard`, `strict` | `minimal`, `standard`, `strict` | 체크포인트 + `latest.json` + `<sid>.latest.json` 원자 저장 |
| `post-compact` | `SessionStart` | `"compact"` | `minimal`, `standard`, `strict` | `minimal`, `standard`, `strict` | 압축 직후 `hookSpecificOutput.additionalContext` 2줄 주입 (`PostCompact` 수동 호출 시 `systemMessage` 호환) |
| `instinct-inject` | `SessionStart` | `"*"` | `standard`, `strict` | `standard`, `strict` | 고신뢰(`>= 0.7`) 인스틱트 상위 5건 / 1,200자 상한 주입 |
| `instinct-observe-fail` | `PostToolUseFailure` | `"*"` | `standard`, `strict` | `standard`, `strict` | 선(先)마스킹·후(後)절단 오류 시그니처 + 끝 64KB tail 반복 감지 |
| `instinct-observe-end` | `SessionEnd` | *(생략)* | `standard`, `strict` | `standard`, `strict` | 세션 종료 관찰 및 트랜스크립트 교정 패턴 요약 |
| `prompt-gate` | `UserPromptSubmit` | *(생략)* | `strict` (또는 `--with-prompt-gate`) | `standard` (`advisory`), `strict` (`enforce`) | `minimal`에서 비활성; `ECC_CONTEXT_GATE_MODE` 명시 시 최우선 |
| `shield-pretool` | `PreToolUse` | `"Bash\|Write\|Edit"` | `strict` (또는 `--with-shield-guard`) | `strict` 전용 (`ECC_SHIELD_GUARD_FORCE=1` 시험 허용) | 파괴적 Bash / 원격 파이프 실행 / 시크릿 외부 전송 / 민감 파일 쓰기 감지 (`advisory` / `block`) |

### 런타임 프로파일 우선순위 (`profiles.py`)
1. 환경변수 `ECC_HOOK_PROFILE` (`minimal | standard | strict`, 대소문자 무관 — 잘못된 값은 예외 없이 `standard` 폴백)
2. 선택적 읽기 전용 설정 파일 (`ECC_CONFIG_PATH` 또는 `~/.local/share/ecc-harness/config.json`의 `profile` 키 — 미존재·손상·symlink 시 예외 없이 기본값 사용)
3. 기본값 `"standard"`
4. 개별 비활성화: `ECC_DISABLED_HOOKS` (쉼표 구분) ∪ `config.json` `disabled_hooks` 배열

### 저장 경로 (프로젝트 Git 루트 무오염)
| 구성요소 | 환경변수 오버라이드 | 기본 경로 |
|---|---|---|
| 훅 프로파일 설정 (선택) | `ECC_CONFIG_PATH` | `~/.local/share/ecc-harness/config.json` (`--set-profile --apply`로만 생성) |
| Instinct 저장소 | `ECC_INSTINCT_ROOT` | `~/.local/share/instincts/` (`projects/<project_id>/`, `global/`) |
| PreCompact 체크포인트 | `ECC_CHECKPOINT_ROOT` | `~/.local/share/context-watch/checkpoints/<project_slug>/` (`latest.json`, `<sid>.latest.json`) |
| Context-Gate 공용 상태 | `ECC_CHECKPOINT_ROOT` | `~/.local/share/context-watch/checkpoints/gate_state.json` (세션 ID 키, 날짜 경과 항목 자동 정리) |
| 컨텍스트 사용률 캐시 (읽기) | `ECC_CONTEXT_CACHE_ROOT` | `~/.cache/context-watch/<session_id>.json` |
| Context-Gate 모드 | `ECC_CONTEXT_GATE_MODE` | `standard`→`advisory` / `strict`→`enforce` (환경변수 명시 시 우선) |
| AgentShield 가드 모드 | `ECC_SHIELD_GUARD_MODE` | `advisory` (기본, 경고 컨텍스트 주입) / `block` (`permissionDecision: "deny"`) |
| Eval Harness 작업 디렉터리 | — (트라이얼 자동 격리) | Python `tempfile.TemporaryDirectory()` (`{workdir}`, 종료 시 자동 정리) |

### 보안·안전 불변량
1. **Fail-Closed 마스킹 (선마스킹 · 후절단)**: `redact.py` 규칙을 `instinct.py`, `context_gate.py`, `shield.py`, `eval_harness.py` 전반에 공통 적용합니다. AgentShield 증거, Eval Harness 트라이얼 `stdout_excerpt`/`stderr_excerpt` 및 `grader_results[].reason`은 `redact.redact_text()`(+ 미종료 PEM 방어)로 먼저 마스킹한 뒤 절단하며, JSON 리포트 직렬화 직전 `redact.redact_obj()` 방어 심화를 적용합니다.
2. **경로 탈출·symlink 거부 및 손상 JSON 보존**: `ensure_safe_path()`, `check_no_non_os_symlinks()`, `O_NOFOLLOW`로 경로 탈출 및 symlink 읽기/쓰기를 차단하고, `fcntl.flock` + 같은 디렉터리 임시파일 + `os.replace`로 원자 저장합니다. `shield.py scan --out`, `profiles.save_config()`, `eval_harness.py run/compare --out`은 `~/.claude/skills/` 및 `~/.claude/settings*.json` 쓰기를 코드 수준에서 거부합니다.
3. **`shell=True` 전면 금지 및 프로세스 격리**: `eval_harness.py`의 모든 `runner`와 `command_grader`는 `argv` 문자열 리스트 + `shell=False`만 허용하며, 최소 안전 환경변수(부모 시크릿 미상속)와 독립 `TemporaryDirectory`, 스트림 256KB 읽기 상한, 타임아웃 시 프로세스 그룹 강제 종료(`SIGKILL`), 선형 정규식 검증(중첩 수량자·역참조 거부)을 강제합니다.
4. **읽기 전용 정적 스캔 안전 캡**: `shield.py scan`은 대상 파일을 절대 수정하지 않으며, 파일당 512KB 상한, 비-UTF8/바이너리 안전 처리, symlink 순환(`(st_dev, st_ino)`) 및 경계 탈출 차단, `--max-files`(기본 500) 상한을 강제합니다.
5. **Fail-Safe 훅**: 모든 Claude 훅 진입점(`observe-hook`, `context-inject`, `pre-compact`, `post-compact`, `prompt-gate`, `guard-hook`)은 비활성 프로파일·손상/비-UTF8/초대형 입력 시에도 항상 무출력 `exit 0`으로 종료해 세션을 깨뜨리지 않습니다.
6. **설치기 안전 가드 및 롤백**: `install_hooks.py --apply`는 필수 4개 스크립트(`context_gate.py`, `instinct.py`, `profiles.py`, `shield.py`) 존재를 검증하고 에페메랄 워크트리(`/orca/workspaces/` 또는 git worktree) 경로를 기본 거부합니다(`--allow-worktree`로만 예외 허용). `--set-profile`/`--disable-hooks`도 기본 dry-run이며 `--apply` 시에만 `config.json`을 원자 저장합니다.

---

## 2. `ilson` CLI 연동 및 훅 설치 방법

`ilson-box`(전체판 macOS + 강의판 Windows/Intel Mac)에서 아래 하위 명령으로 바로 실행할 수 있습니다:
- `ilson shield ...` → `shield.py` (읽기 전용 보안 감사 `scan`, `baseline-diff`, `guard-hook`)
- `ilson instinct ...` → `instinct.py` (프로젝트 격리 학습 `record`, `status`, `promote`, `evolve`)
- `ilson eval ...` → `eval_harness.py` (스위트 검증·실행·비교 `validate`, `run`, `compare`)
- `ilson hooks ...` → `install_hooks.py` (기본 `--status` / `--dry-run`, `--apply` 명시 시에만 `~/.claude/settings.json` 수정)

### 2-1. 테스트 실행 (Python 3.9+ 및 최신 Python 양쪽 확인)
```bash
/opt/homebrew/bin/python3 -B -W error::DeprecationWarning -m unittest -v tools/ecc-harness/test_ecc_harness.py
/usr/bin/python3 -B -m unittest -v tools/ecc-harness/test_ecc_harness.py
```

### 2-2. Dry-Run 및 상태 확인 (쓰기 0건, 기본 모드)
```bash
ilson hooks --dry-run
ilson hooks --dry-run --profile minimal
ilson hooks --dry-run --profile strict
ilson hooks --status
```

### 2-3. 라이브 적용 및 프로파일 관리 (승인 후 명시적으로 `--apply` 실행)
```bash
# 기본 5개 훅 등록 (기존 비-ECC 사용자 훅과 무충돌)
ilson hooks --apply

# strict 프로파일 (prompt-gate + PreToolUse shield-pretool 포함 7개 훅)
ilson hooks --profile strict --apply

# 멱등성 확인 (2회차는 변경 0건, 중복 0건)
ilson hooks --profile strict --apply

# config.json 프로파일·개별 비활성화 미리보기 / 적용
ilson hooks --set-profile standard --disable-hooks instinct-inject
ilson hooks --set-profile standard --disable-hooks instinct-inject --apply

# 일시적 세션별 오버라이드 (설정 파일 무변경)
ECC_HOOK_PROFILE=minimal claude
ECC_HOOK_PROFILE=strict ECC_SHIELD_GUARD_MODE=block claude
```

### 2-4. 롤백 / 제거
```bash
ilson hooks --uninstall
```
`# ecc-harness:*` 항목만 제거하며 기존 비-ECC 사용자 훅을 원본 그대로 유지합니다.

---

## 3. AgentShield 보안 감사 및 기준선 차분(`baseline-diff`) 예시

`shield.py`는 **에이전트 설정 계층(`settings`, `instructions`, `skills`, `mcp`, `hooks`) 전담** 읽기 전용 감사기입니다.

### 3-1. 기본 로컬 감사 실행
```bash
# 읽기 전용 마크다운 보고서 출력 (라이브 환경 무변경)
ilson shield scan \
  --claude-dir ~/.claude \
  --project-dir /path/to/repo \
  --format markdown

# 격리 경로만 스캔 + 임계치(high 이상) 발견 시 exit 2 반환 (CI/게이트용)
ilson shield scan \
  --no-default-discovery \
  --project-dir /path/to/repo \
  --skills-dir /path/to/skills \
  --mcp-config /path/to/.mcp.json \
  --fail-on high \
  --format json
```

### 3-2. "바뀐 것만 알림" 기준선 차분(`baseline-diff`) 예시
```bash
# 1) 최초 승인 기준선 스냅샷 저장
ilson shield scan \
  --claude-dir ~/.claude \
  --project-dir /path/to/repo \
  --format json \
  --out /tmp/agent-shield-baseline.json

# 2) 정기 스캔 저장 후 기준선 대비 신규·해소 항목만 추출
ilson shield scan \
  --claude-dir ~/.claude \
  --project-dir /path/to/repo \
  --format json \
  --out /tmp/agent-shield-latest.json

ilson shield baseline-diff \
  --baseline /tmp/agent-shield-baseline.json \
  --current /tmp/agent-shield-latest.json \
  --format markdown
```
- `baseline-diff --format json`의 `has_changes`가 `false`이면 신규/해소 변화가 없음을 뜻합니다.
- 모든 `finding_id`는 마스킹된 증거 기반 결정론적 해시이므로 비밀 원문이 상태 파일에 남지 않습니다.

### 3-3. 점수 및 등급 산정 기준
- 시작 점수 `100`에서 유일 결함(`rule_id + file + line` 중복 제거)당 감점, 카테고리별 상한 적용:
  - `critical`: `-25` (카테고리 상한 `-50`)
  - `high`: `-12` (카테고리 상한 `-36`)
  - `medium`: `-5` (카테고리 상한 `-20`)
  - `low`: `-2` (카테고리 상한 `-10`)
  - `info`: `0`
- 등급: `A` (90–100), `B` (80–89), `C` (70–79), `D` (60–69), `F` (<60).

---

## 4. Eval Harness (`eval_harness.py` — `pass@k` / `pass^k` 자동 채점기 & 회귀 비교기)

`eval_harness.py`는 하네스·스킬·프롬프트의 **능력(`pass@k`)**과 **일관성(`pass^k`)**을 반복 시행(`n`회, 격리 `{workdir}`)으로 정량화하고 기준선 대비 회귀를 자동 차단합니다.

### 4-1. 핵심 지표
- **불편 `pass@k` (Capability — `k`회 중 1회 이상 성공 확률)**:
  - `c == 0` → `0.0`, `n - c < k` → `1.0`, 그 외 `1 - comb(n - c, k) / comb(n, k)`
- **일관성 `pass^k` (Consistency — `k`회 연속 전부 성공 확률)**:
  - `(c / n) ** k`
- 각 케이스는 `kind` (`regression` 기본 | `capability`)으로 구분되며, 스위트 `thresholds`(`min_pass_at_k`, `min_pass_pow_k`, 선택적 `min_regression_pass_pow_k`)로 합격을 자동 판정합니다.

### 4-2. 지원 채점기 (7종 결정론적 채점기, 전원 통과 시 트라이얼 PASS)
1. `exit_code`: `expected` (`int` 또는 `int` 리스트)
2. `stdout_contains` / `stdout_not_contains` / `stderr_contains` / `stderr_not_contains`: `value`, 선택 `ignore_case`
3. `stdout_regex` / `stdout_not_regex` (+ `stderr_regex` / `stderr_not_regex`): `pattern`, 선택 `ignore_case` (길이 상한·역참조·중첩 수량자 차단)
4. `stdout_json`: dot-path(`a.b.0.c`) 기반 `exists`, `equals`, `not_equals`, `in`, `contains`, `type`(`str|int|float|bool|list|dict|null`), `gte`, `lte`, `len_gte`, `len_lte`
5. `artifact_file`: `{workdir}` 내부 상대경로(`ensure_safe_path` + `check_no_non_os_symlinks` + `O_NOFOLLOW`), `exists`, `contains`, `not_contains`, `json_checks`
6. `latency_ms`: `max_ms` 실행 시간 상한 검증
7. `command_grader`: `argv` 리스트(`shell=False`), stdin으로 트라이얼 요약 JSON 전달, 종료코드 0 통과 (stdout JSON 객체에 `"passed"` bool 키가 있으면 우선 적용, `"reason"` 선마스킹)

### 4-3. CLI 사용법 (`validate` / `run` / `compare`)
```bash
# 1) 스위트 정적 스키마 검증 (유효 exit 0 / 오류 exit 2)
/usr/bin/python3 tools/ecc-harness/eval_harness.py validate \
  tools/ecc-harness/evals/ecc_harness_smoke.eval.json

# 2) 내장 스모크 스위트 병렬 실행 + 임계치 게이트 (4 워커, 마크다운 출력)
/usr/bin/python3 tools/ecc-harness/eval_harness.py run \
  tools/ecc-harness/evals/ecc_harness_smoke.eval.json \
  --trials 3 --k 3 --workers 4 --fail-on-threshold --format markdown

# 3) 스킬/프롬프트 품질 템플릿 실행 + JSON 기준선 저장
/usr/bin/python3 tools/ecc-harness/eval_harness.py run \
  tools/ecc-harness/evals/skill_quality_template.eval.json \
  --trials 3 --k 3 --fail-on-threshold --format json \
  --out /tmp/eval-baseline.json

# 4) 특정 케이스만 선택 실행
/usr/bin/python3 tools/ecc-harness/eval_harness.py run \
  tools/ecc-harness/evals/ecc_harness_smoke.eval.json \
  --case shield-guard-strict-block --case shield-scan-redos-sla \
  --trials 3 --k 3 --format text

# 5) 기준선 vs 최신 실행 비교 (회귀 또는 regression 케이스 삭제 시 exit 2)
/usr/bin/python3 tools/ecc-harness/eval_harness.py compare \
  --baseline /tmp/eval-baseline.json \
  --current /tmp/eval-current.json \
  --tolerance 0.0 \
  --latency-factor 2.0 \
  --format markdown \
  --fail-on-regression
```

---

## 5. 일상 사용 CLI 예시 (Instinct v2.1)

```bash
# 1) 프로젝트 인스틱트 수동 기록 / 강화 (+0.15, 최대 0.9) / 반박 (-0.1, 최소 0.3)
/usr/bin/python3 tools/ecc-harness/instinct.py record \
  --cwd /path/to/repo \
  --trigger "배포 스크립트 실행 전" \
  --action "항상 --dry-run으로 변경 대상을 먼저 확인한다" \
  --domain ops \
  --evidence "2026-11-30 점검 통과"

# 2) 현재 프로젝트 + 전역 인스틱트 및 승격/진화 후보 조회
/usr/bin/python3 tools/ecc-harness/instinct.py status --cwd /path/to/repo

# 3) 2개 이상 프로젝트에서 공통 관찰된 인스틱트 전역 승격 (중복 방지)
/usr/bin/python3 tools/ecc-harness/instinct.py promote --auto

# 4) 고신뢰(>= 0.7) 인스틱트 기반 승인 검토용 SKILL.md 초안 생성 (ledger 읽기 전용 교차 참조)
/usr/bin/python3 tools/ecc-harness/instinct.py evolve \
  --cwd /path/to/repo \
  --ledger ~/.local/share/skill-candidates/ledger.md \
  --out /tmp/review-evolved-skill.md
```

---

## 6. 플랫폼 호환성 요약 (macOS + Windows)

- **파일 잠금 (`redact.py`)**: POSIX는 `fcntl.flock`, Windows는 `msvcrt.locking`으로 동시 쓰기 경합을 방지합니다.
- **프로세스 격리 (`eval_harness.py`)**: POSIX는 `start_new_session=True` + `os.killpg`, Windows는 `CREATE_NEW_PROCESS_GROUP` + `proc.kill()`/`wait()`로 타임아웃·고아 프로세스를 정리합니다.
- **훅 명령 인용 (`install_hooks.py`)**: POSIX 경로는 `shlex.quote`, Windows 경로(`C:\...`)는 `subprocess.list2cmdline`으로 공백 포함 경로를 안전하게 인용합니다.
- **강의판 번들 (`course/`)**: Windows/Intel Mac 강의판에서도 `ecc_harness/` 런타임 파일이 자동 포함되어 `ilson shield|instinct|eval|hooks`를 동일하게 사용할 수 있습니다.

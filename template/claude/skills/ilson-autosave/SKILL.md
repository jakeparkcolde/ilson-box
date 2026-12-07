---
name: ilson-autosave
description: 일손 Box에서 로컬 Git 저장소의 민감정보·대용량 파일을 사전 차단하며 안전하게 로컬 커밋하거나, 현재 브랜치를 건드리지 않는 백그라운드 그림자 스냅샷(wip/auto-save/*)을 켜고 끄고 복구한다. 원격 git push는 자동으로 실행하지 않는다.
---

# 일손 안전 자동 커밋 · 자동 백업 (`ilson-autosave`)

사용자가 **"자동 커밋"**, **"안전하게 커밋해줘"**, **"자동 백업 켜줘"**, **"자동 백업 꺼줘"**, **"백업 목록"**, **"되돌려줘"**, **"ilson autosave"** 등을 요청할 때 이 스킬을 사용한다. 모든 작업은 `ilson autosave` CLI로 실행하며, 원격 저장소로 `git push`는 절대 자동으로 실행하지 않는다.

## 핵심 안전 원칙

- **원격 푸시 금지**: `ilson autosave`는 로컬 커밋과 로컬 그림자 스냅샷만 생성한다. 사용자가 명시적으로 원격 업로드를 지시하고 별도 확인하기 전까지 `git push`를 실행하지 않는다.
- **민감정보·차단 파일 즉시 중단(Fail-Closed)**: `.env*`, 개인키(`*.pem`, `*.key`, `id_rsa`, `id_ed25519`), 인증 설정(`credentials.json`, `cloud-runner.json`, `sns-tokens.json`, `pairing.json`), API 키·토큰 패턴, 10 MiB 초과 파일, 저장소 바깥을 가리키는 심볼릭 링크가 감지되면 즉시 중단한다.
- **비밀값 출력 금지**: 차단 원인을 설명할 때는 **파일 경로와 규칙 이름만** 안내한다. 탐지된 키·토큰 원문은 절대 화면이나 로그에 출력하지 않는다.
- **비침습 백그라운드 백업**: 정기 자동 백업은 임시 `GIT_INDEX_FILE`을 사용해 `wip/auto-save/*` 그림자 브랜치에만 저장하므로 사용자의 현재 브랜치(`main` 등), 작업 폴더, 스테이징 영역(`.git/index`)을 건드리지 않는다.

## 1. 안전한 수동 로컬 커밋

사용자가 현재 변경 사항을 안전하게 커밋해 달라고 요청하면 아래 순서로 진행한다.

1. **사전 안전 검사 (읽기 전용)**
   ```bash
   ilson autosave check --repo "<현재폴더>"
   ```
   - 종료 코드가 `2`이면(민감정보 또는 스테이징된 차단 파일 발견) 커밋을 진행하지 않는다.
   - 어떤 파일이 어떤 규칙으로 차단되었는지(파일 경로 + 규칙명만) 안내하고, 사용자가 정리할 수 있도록 멈춘다.
2. **변경 요약 안내**
   - 통과한 파일 목록과 자동 제외된 항목(예: `.env*`, `node_modules/`, 10 MiB 초과 파일)을 간결하게 요약한다.
3. **로컬 커밋 실행**
   ```bash
   ilson autosave commit --repo "<현재폴더>" -m "<작업 내용 요약>"
   ```
   - 미리보기가 필요하면 `--dry-run`을 먼저 실행한다.
   - 스테이징된 파일이 있으면 스테이징된 파일만, 없으면 안전한 수정·새 파일 전체를 커밋한다(`--all`로 전체 포함 지정 가능).
   - 커밋 후 `git push`는 자동으로 실행하지 않는다.

## 2. 백그라운드 정기 자동 백업 (그림자 스냅샷)

사용자가 작업 중 실수로 파일을 날리지 않도록 주기적 백업을 요청하면 OS 스케줄러(macOS `launchd` / Windows 작업 스케줄러)에 등록한다.

- **켜기 (기본 60분마다, 5~1440분 설정 가능)**:
  ```bash
  ilson autosave on --repo "<현재폴더>" --every 60
  ```
- **지금 바로 그림자 스냅샷 1회 저장**:
  ```bash
  ilson autosave snapshot --repo "<현재폴더>" --if-changed
  ```
- **현재 상태·예약 확인**:
  ```bash
  ilson autosave status --repo "<현재폴더>"
  ```
- **끄기 (현재 폴더 해제 / 전체 해제)**:
  ```bash
  ilson autosave off --repo "<현재폴더>"
  ilson autosave off --all
  ```

## 3. 스냅샷 조회 및 안전한 복구

사용자가 이전 시점으로 되돌려 달라고 요청하면 **반드시 미리보기(dry-run)를 먼저 보여주고 명시적 승인을 받은 뒤** `--apply`를 실행한다.

1. **스냅샷 목록 확인**
   ```bash
   ilson autosave list --repo "<현재폴더>" --limit 10
   ```
2. **복구 미리보기 (기본 dry-run, 파일 쓰기 없음)**
   ```bash
   ilson autosave restore <ref-또는-SHA> --repo "<현재폴더>"
   ilson autosave restore <ref-또는-SHA> --file "<상대경로>" --repo "<현재폴더>"
   ```
   - 변경될 파일 목록과 diff를 사용자에게 보여주고 적용 여부를 확인한다.
3. **사용자 확인 후 실제 복구 적용**
   ```bash
   ilson autosave restore <ref-또는-SHA> --repo "<현재폴더>" --apply
   ilson autosave restore <ref-또는-SHA> --file "<상대경로>" --repo "<현재폴더>" --apply
   ```
   - `--apply`는 파일을 덮어쓰기 직전에 현재 작업 상태의 안전 스냅샷을 먼저 자동 생성하므로 복구 자체도 되돌릴 수 있다.

## 배포 및 갱신

`ilson update`는 이 스킬과 `autosave.py` 실행 엔진을 함께 갱신한다. 강의판(Windows · Intel Mac)에서 볼트에 스킬 파일을 설치하려면 `ilson autosave install-skill`을 사용한다.

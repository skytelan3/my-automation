# my-automation 작업 체크리스트 (TASKS)

현재까지 완료된 내용과 이후 진행할 작업 목록입니다.

---

## ✅ 완료된 작업
- [x] `core`(공통 Config·GCP Vault) + `apps/daouoffice`(서비스별 앱) 구조 설계 및 구현
- [x] `MCPServer("my-automation")` Stdio 서버 (`vault_health_check`), `cli.py`, 단위 테스트(`pytest`) 구축
- [x] 로컬 런타임 디렉터리 및 가상환경 분리 구성 (`C:\Users\skyte\AppData\Local\my_automation\.venv`)
- [x] 로컬 GitHub 작업 폴더(`C:\Users\skyte\github\my-automation`) 이관 및 Google Drive 원본 제거

---

## 0단계: GitHub 최초 커밋 & 푸시 + Antigravity 워크스페이스 전환

> 현재 `git config --global user.name`과 `user.email`이 비어 있으므로 최초 커밋 전에 먼저 설정해 주세요.

- [x] **Git 사용자 정보 설정** *(최초 1회)*
  ```powershell
  git config --global user.name "skytelan3"
  git config --global user.email "본인_GitHub_이메일"
  ```
- [x] **커밋 대상 점검 (비밀 키·캐시 미포함 확인)**
  ```powershell
  Set-Location 'C:\Users\skyte\github\my-automation'
  git status
  ```
  - `gcp-sa-key.json`, `*.env`, `.venv/` 등이 목록에 없는지 확인하세요.
- [x] **최초 커밋 & GitHub 푸시**
  ```powershell
  git add .
  git commit -m "chore: initialize my-automation MCP hub and GCP Vault service"
  git push -u origin main
  ```
  > 💡 **참고**: 만약 GitHub 원격 저장소에 README 등 초기 커밋이 이미 들어가서 push가 거절된다면, 아래 명령으로 원격 변경을 먼저 반영한 뒤 푸시하세요.
  > ```powershell
  > git pull --rebase origin main
  > git push -u origin main
  > ```
- [x] **Antigravity 워크스페이스 열기 & MCP 새로고침**
  - Antigravity IDE에서 `C:\Users\skyte\github\my-automation` 폴더를 워크스페이스로 엽니다.
  - **Additional Options (`...`) > MCP Servers** 에서 `my-automation`을 새로고침(Refresh)합니다.
- [x] **이전 `daouoffice_mcp` 잔여 폴더 삭제** *(선택 — 잠금 해제 후)*
  - MCP 새로고침 후 이전 `daouoffice-automation` 프로세스 잠금이 풀리면 삭제할 수 있습니다.
  ```powershell
  Remove-Item -LiteralPath "$env:LOCALAPPDATA\daouoffice_mcp" -Recurse -Force
  ```

---

## 1단계 마무리: GCP Secret Manager 실연동 검증

- [x] Google Cloud Console → 프로젝트 **`gen-lang-client-0110924032`** → **Secret Manager API** 활성화
- [x] IAM 및 관리자 → 서비스 계정 **`my-automation-vault`** 생성 + 역할 **`Secret Manager Secret Accessor`** 부여
- [x] 서비스 계정 JSON 키 다운로드 후 아래 경로에 저장 (저장소 외부!):
  - `C:\Users\skyte\AppData\Local\my_automation\gcp-sa-key.json`
- [x] Secret Manager에 **`daouoffice-credentials`** 시크릿 등록:
  ```json
  {"username": "본인_다우오피스_ID", "password": "본인_비밀번호"}
  ```
- [x] CLI & Antigravity MCP 도구로 실연동 확인:
  ```powershell
  Set-Location 'C:\Users\skyte\github\my-automation'
  & "$env:LOCALAPPDATA\my_automation\.venv\Scripts\python.exe" cli.py check-vault
  ```
  - Antigravity 채팅에서 `vault_health_check` 도구 호출 결과(`username_masked`만 표시되고 평문 미노출) 확인

---

## 2단계: Telegram 봇 양방향 통신 (`src/core/telegram.py`)

- [x] 텔레그램 `@BotFather`에서 새 봇 생성 및 토큰 발급
- [x] 본인 텔레그램 계정으로 봇에게 첫 메시지(`/start`) 전송 후 본인 `chat_id` 확인
- [x] GCP Secret Manager에 **`telegram-bot-config`** 시크릿 등록:
  ```json
  {"bot_token": "123456:ABC...", "allowed_chat_id": 123456789}
  ```
- [x] `src/core/telegram.py` 구현:
  - `send_message`: 상태·완료 알림 발송
  - `ask_otp`: OTP 입력 요청 발송 후 본인 `allowed_chat_id` 응답만 long-polling으로 수신 (타임아웃·타인 메시지 무시)
  - `request_approval`: 요약 메시지 + `[승인]` / `[거절]` 인라인 버튼 발송 후 콜백 응답 수신
- [x] MCP 도구(`telegram_send_message`, `telegram_ask_otp`, `telegram_request_approval`) 연결 및 실기기 테스트

---

## 3단계: 다우오피스 로그인 자동화 (`src/apps/daouoffice/auth.py`)

- [x] Playwright 패키지 추가 및 Chromium 브라우저 설치 (`playwright install chromium`)
- [x] `https://watchtek.daouoffice.com/login` 로그인 DOM 및 2FA(OTP) 화면 구조 파악
- [x] `src/apps/daouoffice/auth.py` 구현:
  - `core.vault`에서 다우오피스 ID/PW를 로컬 코드 내부에서만 로드 (AI·로그 노출 금지)
  - 저장된 세션 쿠키(`C:\Users\skyte\AppData\Local\my_automation\state\daouoffice\storage_state.json`) 우선 재사용
  - 세션 만료 시 ID/PW 입력 → OTP 요구 시 `core.telegram.ask_otp()`로 번호 수신 및 자동 입력 → 로그인 후 `storage_state.json` 갱신
  - 다우오피스 측 OTP 검증 실패(오기입·만료) 시 최대 3회까지 `core.telegram.ask_otp()`로 재요청 처리
- [x] MCP 도구(`daouoffice_login`, `daouoffice_session_status`) 등록 및 실제 로그인 검증

---

## 4단계: 다우오피스 업무 이력 자동화 (`src/apps/daouoffice/catalog.py`, `worklog.py`)

- [x] 로그인된 세션으로 `115. 연구개발기획실 DX파트 업무이력관리` 화면/API 구조 및 필수 입력 필드 파악
- [x] 로컬 기준 정보 캐시(`C:\Users\skyte\AppData\Local\my_automation\state\daouoffice\worklog_catalog.json`) 동기화 구현 (`daouoffice_sync_catalog`, `daouoffice_get_catalog`)
- [x] 팀원 일간·주간·월간 업무 이력 조회 및 집계 구현 (`daouoffice_get_team_worklogs`) 및 실연동 검증
- [x] 입력 데이터 원본 포맷 확정 (자연어 채팅 지시 / 일간 `[계획]` 보고 초안 등)
- [x] `src/apps/daouoffice/worklog.py` 등록 기능 구현:
  - 초안 입력 및 미리보기(Dry-run) 생성
  - `[계획]` 일간 보고 시 본문 `[예정 업무]` + 하단 `명일 업무 진행 계획` 표(`전하늘` 담당 업무만) 반영
  - 최종 저장 전 `core.telegram.request_approval()`로 요약 전송 및 `[승인]` 시에만 저장 실행
- [ ] MCP 도구(`daouoffice_draft_worklog`, `daouoffice_submit_worklog`) 등록 및 end-to-end 검증 *(도구 등록·Dry-run 완료 · 실업무 1건 최종 등록 검증 대기)*

---

## 5단계: 텔레그램 앞단·뒷단 양방향 브리지 (`src/core/telegram_broker.py`, `telegram_bridge.py`)

- [x] `src/core/telegram_broker.py` 구현: 브리지 활성 시 `getUpdates` 409 충돌 없이 MCP 도구(`ask_otp`, `request_approval`)로 응답 중계
- [x] `src/core/telegram_bridge.py` 구현:
  - 텔레그램 메시지 수신 → `agy --output-format stream-json` 실행 → 중간 진행 상태 편집 및 최종 결과 분할 전송
  - 내장 명령(`/help`, `/status`, `/sync`, `/new`, `/cancel`) 및 작업 대기열(Queue) 처리
- [x] `AGENTS.md` 작업 지침 및 `cli.py telegram-bridge` 실행 명령 추가
- [x] 단위 테스트 (`tests/test_telegram_bridge.py`) 구축 및 전체 `pytest` 통과
- [ ] `cli.py telegram-bridge` 실기기 양방향 E2E 검증

---

## 5.5단계: 멀티채널 · 멀티유저(`master`/`user`) 아키텍처 개편

- [x] `src/core/identity.py` & `src/core/authz.py`: `UserRegistry`(`users.json`), `RequestContext` 환경변수 전파 및 RBAC(`PermissionDeniedError`) 구축
- [x] **프록시/서비스 계정 모델 적용**: 시스템 자격증명·세션은 `master`만 소유(팀원 개인 접속정보 미보관), 다우오피스 2FA OTP는 무조건 `master` 채널로 라우팅
- [x] `src/core/broker.py` & `src/core/channels/`: `InteractionBroker`(`(channel, user_id, target_id)` 스코프 격리), `InteractionChannel` / `ChannelAdapter` / `TelegramChannelAdapter` / `ChannelRouter` 분리
- [x] `src/core/gateway.py`: 채널 중립 `AutomationGateway`(사용자별 큐·동시 실행·대화 세션 격리·`/sync` master 전용 제어) 및 하위 호환 `TelegramBridge` 래퍼
- [x] `src/apps/daouoffice/`: 일반 `user`는 팀 전체 조회 허용, 등록/초안/승인은 본인 명의·본인 폴더(`state/users/<user_id>/`)·본인 채널로 코드 강제
- [x] `src/mcp_server.py` & `cli.py`: `user_whoami` 도구 추가, 전체 도구 RBAC 적용, `cli.py user-init/list/add/remove` & `cli.py gateway` 명령 추가

---

## 6단계: 채널 어댑터 확장 및 신규 서비스 연동 (`src/core/channels/`, `src/apps/<service>/`)

- [x] Slack 어댑터 (`src/core/channels/slack.py` — Socket Mode + Block Kit 승인 버튼 + zero-trace Modal OTP, `cli.py slack-*` / `cli.py gateway --channels slack`) 구현
- [x] `src/apps/daouoffice/worklog.py` 기존 일감 수정 기능 (`daouoffice_draft_update_worklog` + 승인 후 `PUT` 반영) 및 `profiles/worklog_guidelines.md` 표준 지침 연동
- [x] 일간 보고 단일 원천 통일: `profiles/daily_report_guidelines.md`, `daouoffice_get_daily_report_context` / `cli.py daouoffice-daily-context` 구현 (팀원 실적·명일 계획·기존 보고서 Diff 업데이트)
- [x] 일간 보고 고속 프로필(`daily` / `gemini-4-hydrogen-low`) 분리, 팀원 DM 조회 & 공용 Slack 채널(`DAILY_REPORT_SLACK_CHANNEL`) 자동 공유, SQLite 요청·토큰 이력 DB(`request_history.db`, `!이력`, `bot_usage_history`, `cli.py history`) 구현
- [ ] Slack DM & 모달 실기기 E2E 검증 (`cli.py gateway --channels slack`)
- [ ] 공통 `vault` + `channels` + `gateway` + `identity` 기반 위에 추가 사내 서비스(예: Redmine, Jenkins, 사내 포털 등) 앱 모듈 확장

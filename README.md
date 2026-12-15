# my-automation MCP 허브

공통 인프라(`core`: GCP Secret Manager Vault, 멀티채널 상호작용 라우터, 멀티유저 RBAC, `AutomationGateway`) 위에 서비스별 자동화 앱(`apps`: 다우오피스 등)을 모듈화해 연결하는 팀/개인 자동화 MCP 허브입니다.

- **GitHub 저장소**: https://github.com/skytelan3/my-automation.git
- **남은 작업 및 진행 체크리스트**: [`TASKS.md`](./TASKS.md)

## 아키텍처 요약 (프록시 계정 · 멀티채널 · 멀티유저)

- **프록시/서비스 계정 모델**: 외부 시스템 자격증명(GCP Vault), 로그인 세션(`storage_state.json`), 기준 정보 캐시(`worklog_catalog.json`)는 **`master` 계정**이 단일 소유하며, 팀원(`user`)의 개인 시스템 접속 정보는 저장하지 않습니다.
- **권한 정책 (`master` vs `user`)**:
  - `user` (팀원): 팀 전체 업무 이력 조회는 가능하며, 업무 이력 등록·초안·승인은 **요청자 본인 명의·본인 채널·사용자별 격리 폴더**로 코드 레벨에서 강제됩니다. 시스템 OTP(`ask_otp`), 기준 정보 동기화(`sync_catalog`, `/sync`), 강제 재로그인, Vault 점검은 차단됩니다.
  - `master` (관리자): 모든 도구 실행, 타인 지정 등록, 시스템 OTP 수신(팀원 작업 중 세션 만료 시에도 OTP는 항상 `master`에게만 전송), 사용자 관리가 가능합니다.

## 프로젝트 구조

- **소스 코드** (`C:\Users\skyte\github\my-automation`): GitHub 버전 관리 대상 (비밀정보·가상환경·`users.json` 절대 저장 금지)
  - `src/core/config.py`: 런타임 경로(`%LOCALAPPDATA%\my_automation`), 공용 앱 state(`state/<app>`), 사용자별 격리 state(`state/users/<user_id>/`) 관리
  - `src/core/profiles.py` & `agent_profiles.json` & `profiles/`: 작업 유형별 사전 정의 에이전트 프로필(`daily`/`worklog`/`report`/`default`), 표준 업무 이력 지침(`worklog_guidelines.md`), 일간 보고·조회·Diff 업데이트 지침(`daily_report_guidelines.md`) 자동 로드
  - `src/core/history.py`: 로컬 SQLite WAL DB(`request_history.db`) 기반 봇 요청 및 실측/추정 토큰 사용량 기록·집계
  - `src/core/identity.py` / `src/core/authz.py`: `UserRegistry`(`users.json`), `RequestContext`, RBAC(`PermissionDeniedError`)
  - `src/core/vault.py`: 범용 GCP Secret Manager 연동 (`__repr__` 마스킹, 평문 비밀 AI 노출 차단)
  - `src/core/broker.py` (`telegram_broker.py` 호환): `(channel, user_id, target_id)` 단위 파일 기반 상호작용 브로커
  - `src/core/channels/`: 채널 추상화(`InteractionChannel`, `ChannelAdapter`, `BoundChannel`), `TelegramChannelAdapter`, `SlackChannelAdapter`(Socket Mode · Block Kit · Modal OTP), `ChannelRouter`
  - `src/core/telegram.py`: Telegram Bot API 클라이언트 (OTP 입력 자동 삭제, 인라인 승인 버튼, 브로커 연동)
  - `src/core/gateway.py` (`telegram_bridge.py` 호환): 멀티채널·멀티유저 `AutomationGateway` & `AgyCliBackend` (`agy` CLI 백엔드)
  - `src/core/claude_backend.py` / `src/core/backends.py`: 선택형 `ClaudeCliBackend` (`claude -p` 헤드리스) 및 백엔드 선택 팩토리 (기본값 `agy`)
  - `src/apps/daouoffice/`: 다우오피스 2FA 로그인(`auth.py`), 로컬 기준 정보 캐시(`catalog.py`), 팀원 업무/일간 보고 컨텍스트 조회·초안·수정·승인 등록·공용 Slack 채널 자동 공유(`worklog.py`)
  - `src/mcp_server.py`: Antigravity Stdio MCP 서버 (`my-automation`, 도구 15종)
  - `cli.py`: 로컬 점검·사용자 관리·게이트웨이 실행 CLI
- **런타임 데이터** (`C:\Users\skyte\AppData\Local\my_automation\`):
  - `.venv\`: Python 가상환경
  - `config.env`: 프로젝트 ID 및 기본 시크릿 이름 설정
  - `gcp-sa-key.json`: GCP 서비스 계정 키 파일 *(직접 배치 필요)*
  - `users.json`: 팀원별 채널 ID·역할·다우오피스 매핑 레지스트리 *(로컬 전용)*
  - `state\`: 공용 세션/캐시 및 `state\users\<user_id>\` 사용자별 초안·대화 세션 보관

## 로컬 점검 및 멀티유저 관리 명령어 (PowerShell)

```powershell
Set-Location 'C:\Users\skyte\github\my-automation'
& "$env:LOCALAPPDATA\my_automation\.venv\Scripts\python.exe" -m pytest -v
& "$env:LOCALAPPDATA\my_automation\.venv\Scripts\python.exe" cli.py mcp-info
& "$env:LOCALAPPDATA\my_automation\.venv\Scripts\python.exe" cli.py check-vault

# 멀티유저 등록 예시 (선택 — 미설정 시 단일 master 모드로 호환 동작)
& "$env:LOCALAPPDATA\my_automation\.venv\Scripts\python.exe" cli.py slack-find-users
& "$env:LOCALAPPDATA\my_automation\.venv\Scripts\python.exe" cli.py user-init --default-channel slack
& "$env:LOCALAPPDATA\my_automation\.venv\Scripts\python.exe" cli.py user-add kim --role user --name "김영희 대리" --slack-id U0123456789 --default-channel slack --daouoffice-name "김영희"
& "$env:LOCALAPPDATA\my_automation\.venv\Scripts\python.exe" cli.py user-list
```

## 게이트웨이 실행 (원격 채널 ↔ MCP 요청 · 진행 상태 · 결과 응답)

```powershell
Set-Location 'C:\Users\skyte\github\my-automation'
& "$env:LOCALAPPDATA\my_automation\.venv\Scripts\python.exe" cli.py gateway --channels slack
# 또는 텔레그램 + 슬랙 동시 실행:
& "$env:LOCALAPPDATA\my_automation\.venv\Scripts\python.exe" cli.py gateway --channels telegram slack
```

### 에이전트 백엔드 선택 (`agy` 기본 / `claude` 선택)

- 우선순위: `--backend` 옵션 > `config.env`의 `AUTOMATION_BACKEND` > 기본값 `agy`
  ```powershell
  & "$env:LOCALAPPDATA\my_automation\.venv\Scripts\python.exe" cli.py gateway --channels telegram slack --backend claude
  ```
- `claude` 백엔드는 로컬 `claude` 로그인(Claude Pro 등 구독)으로 실행되며, 기본적으로 `ANTHROPIC_API_KEY`/`ANTHROPIC_AUTH_TOKEN`을 자식 프로세스에서 제거해 API 과금으로 넘어가지 않게 합니다(`CLAUDE_USE_API_KEY=true`로 API 키 사용).
- 프로필별 모델은 `agent_profiles.json`의 `claude_model`/`claude_effort`로 지정합니다 (`worklog`·`daily`=`haiku`, `report`·`default`=`sonnet`). `model`은 `agy` 전용입니다.
- MCP 서버는 `%LOCALAPPDATA%\my_automation\state\gateway\claude_mcp_config.json`으로 자동 연결되며(`--strict-mcp-config`), 사용자 전역 설정·훅은 불러오지 않습니다(`--setting-sources project,local`).
- 토큰 절감: 게이트웨이 실행에만 전용 시스템 프롬프트(`--system-prompt-file`)를 쓰고 내장 도구(Read/Edit/Bash 등)는 제외합니다(`--tools ""`). Claude Code 전역 설정·기본 시스템 프롬프트는 그대로 유지됩니다. 게이트웨이를 통한 코드 수정은 지원하지 않습니다.
- 팀 표준 지침(`instructions_files`)은 본문 대신 목차만 시스템 프롬프트에 넣고, 에이전트가 MCP `get_work_guidelines(document, section)`으로 필요한 섹션만 조회합니다 (`agy` 백엔드는 기존처럼 본문 전체 포함).
- 권한: 일반 팀원은 `dontAsk` 모드 + `my-automation` MCP만 허용, 파일·명령·URL 도구 차단. `master`는 `CLAUDE_MASTER_PERMISSION_MODE`(기본 `acceptEdits`; 셸 명령은 자동 거부)로 실행됩니다.
- 대화 세션은 백엔드별로 분리 저장되어(`session_*__claude.json`) 백엔드를 바꿔도 서로 섞이지 않습니다.

### 대화 턴 제한 (모든 백엔드 공통)

- 같은 대화를 `MAX_CONVERSATION_TURNS`(기본 `5`)회 이어 쓰면 다음 요청은 새 대화로 시작하고, 상태 메시지에 안내 문구를 표시합니다. 대화가 길어질수록 매 호출마다 이전 기록 전체를 다시 읽어 토큰이 급증하는 것을 막기 위한 설정입니다.
- `config.env`에 `MAX_CONVERSATION_TURNS=0`을 지정하면 제한을 끕니다. `!new`로 언제든 수동 초기화할 수 있습니다.
- ⚠️ 개인 구독(Claude Pro·Google AI Pro 등)은 개인 용도 전제입니다. 팀원 요청까지 처리하는 팀봇으로 운영하려면 API 키 또는 기업/팀 플랜을 사용하세요.

- 내장 명령: `!help`, `!status`, `!profile`, `!history`, `!sync` (`master` 전용), `!new`, `!cancel` (한글 별칭 `!도움`, `!상태`, `!프로필`, `!이력`, `!동기화`, `!새대화`, `!취소` 및 Telegram `/` 호환)
- **에이전트 프로필 (모델 분리)**: `agent_profiles.json`에 사전 정의됨 (`cli.py profiles`로 조회, `%LOCALAPPDATA%\my_automation\agent_profiles.json`으로 로컬 오버라이드 가능)
  - `daily` (`gemini-4-hydrogen-low`): 일간 `[계획]` 보고 작성·업데이트 및 일간 보고 조회 전용 고속 경량 모델 (키워드 자동 매칭 또는 `!일간 <내용>`)
  - `worklog` (`gemini-4-hydrogen-low`): 업무 이력 등록·초안·일감 이관 등 단순 고속 작업 (키워드 자동 매칭 또는 `!업무 <내용>`)
  - `report` (`gemini-4-neon-medium`): 주간·월간 업무 요약·심층 분석 (키워드 자동 매칭 또는 `!보고 <내용>`)
  - `default` (`gemini-4-carbon-low`): 일반 질의
  - 일간 보고 공용 Slack 채널 공유: `config.env`에 `DAILY_REPORT_SLACK_CHANNEL=C...`(또는 Vault `slack-bot-config`에 `daily_report_channel_id`)를 지정하면 일간 보고 등록·업데이트 완료 시 해당 채널에도 자동 공유됩니다 (`cli.py slack-channels`로 채널 ID 조회).
  - 요청·토큰 이력 DB: `%LOCALAPPDATA%\my_automation\state\request_history.db` (`!이력`, `cli.py history`, MCP `bot_usage_history`).
  - 특정 프로필 고정: `!profile worklog` / 자동 라우팅 복귀: `!profile auto`
- 일반 텍스트 입력 시 Antigravity CLI(`agy`)가 호출자 컨텍스트(`MY_AUTOMATION_*`)와 함께 MCP 도구를 호출해 중간 진행 상황을 실시간 표시하고 해당 사용자의 채널로 회신합니다.

## Antigravity MCP 연결

`C:\Users\skyte\.gemini\config\mcp_config.json`에 `my-automation` 서버가 등록되어 있습니다.
설정 변경 또는 코드 수정 후 Antigravity에서 **Additional Options (`...`) > MCP Servers**를 새로고침하면 도구를 바로 호출할 수 있습니다.

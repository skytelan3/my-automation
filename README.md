# my-automation MCP 허브

공통 인프라(`core`: GCP Secret Manager Vault, Telegram OTP·승인) 위에 서비스별 자동화 앱(`apps`: 다우오피스 등)을 모듈화해 연결하는 개인 자동화 MCP 서버입니다.

- **GitHub 저장소**: https://github.com/skytelan3/my-automation.git
- **남은 작업 및 최초 푸시 가이드**: [`TASKS.md`](./TASKS.md)

## 프로젝트 구조

- **소스 코드** (`C:\Users\skyte\github\my-automation`): GitHub 버전 관리 대상 (비밀정보·가상환경 절대 저장 금지)
  - `src/core/config.py`: 런타임 경로(`%LOCALAPPDATA%\my_automation`) 및 앱별 state 폴더(`state/<app>`) 관리
  - `src/core/vault.py`: 범용 GCP Secret Manager 연동 (`__repr__` 마스킹, 평문 비밀 AI 노출 차단)
  - `src/core/telegram.py`: *(2단계 예정)* 공통 OTP 요청 / `[승인·거절]` 인라인 버튼
  - `src/apps/daouoffice/`: *(3~4단계 예정)* 다우오피스 로그인 및 업무 이력 자동화
  - `src/mcp_server.py`: Antigravity Stdio MCP 서버 (`my-automation`)
  - `cli.py`: 로컬 점검용 CLI (`check-vault`, `mcp-info`)
- **런타임 데이터** (`C:\Users\skyte\AppData\Local\my_automation\`):
  - `.venv\`: Python 가상환경
  - `config.env`: 프로젝트 ID 및 기본 시크릿 이름 설정
  - `gcp-sa-key.json`: GCP 서비스 계정 키 파일 *(직접 배치 필요)*
  - `state\daouoffice\`: 앱별 브라우저 세션 등 로컬 상태 보관

## Step 1: GCP Secret Manager 준비 체크리스트

1. **API 활성화**: Google Cloud Console → 프로젝트 `gen-lang-client-0110924032` → **Secret Manager API** 사용 설정
2. **서비스 계정 & 키 저장**:
   - IAM 및 관리자 → 서비스 계정 생성 (예: `my-automation-vault`)
   - 역할 부여: **`Secret Manager Secret Accessor` (`roles/secretmanager.secretAccessor`)**
   - 키 탭 → JSON 키 생성 후 아래 경로로 저장:
     `C:\Users\skyte\AppData\Local\my_automation\gcp-sa-key.json`
3. **시크릿 생성** (Secret Manager → 보안 비밀 만들기):
   - **`daouoffice-credentials`** (1단계 필수):
     ```json
     {"username": "본인_다우오피스_ID", "password": "본인_비밀번호"}
     ```
   - **`telegram-bot-config`** (2단계에서 사용, 지금 미리 생성 가능):
     ```json
     {"bot_token": "123456:ABC...", "allowed_chat_id": 123456789}
     ```

## 로컬 점검 명령어 (PowerShell)

```powershell
Set-Location 'C:\Users\skyte\github\my-automation'
& "$env:LOCALAPPDATA\my_automation\.venv\Scripts\python.exe" -m pytest -v
& "$env:LOCALAPPDATA\my_automation\.venv\Scripts\python.exe" cli.py mcp-info
& "$env:LOCALAPPDATA\my_automation\.venv\Scripts\python.exe" cli.py check-vault
```

## Antigravity MCP 연결

`C:\Users\skyte\.gemini\config\mcp_config.json`에 `my-automation` 서버가 등록되어 있습니다.
설정 변경 또는 코드 수정 후 Antigravity에서 **Additional Options (`...`) > MCP Servers**를 새로고침하면 도구를 바로 호출할 수 있습니다.

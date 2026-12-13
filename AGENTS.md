# my-automation 작업 지침 (AGENTS.md)

이 저장소는 멀티채널·멀티유저 기반 자동화 허브(`my-automation`) MCP 서버와 양방향 게이트웨이를 제공합니다.

## 1. 보안 및 프록시 계정 원칙
- GCP Secret Manager 키, 비밀번호, 공용 세션 쿠키(`storage_state.json`), 봇 토큰, 원본 OTP 번호, 사용자 레지스트리(`users.json`)는 절대 출력하거나 Git에 커밋하지 마세요.
- 런타임 상태 파일과 캐시(`%LOCALAPPDATA%\my_automation\`)는 로컬 전용이며 저장소 외부에 보관됩니다.
- **프록시/서비스 계정 모델**: 외부 시스템 접속 자격증명과 로그인 세션은 `master` 계정만 소유하며, 팀원 개인 자격증명은 일절 저장·요구하지 않습니다.
- 다우오피스 2차 인증(OTP)은 세션 만료 시에도 항상 **`master`의 채널**로만 요청합니다.

## 2. 사용자 권한(`master` vs `user`) 규칙
- 작업 시작 시 필요하면 `user_whoami`를 호출해 현재 요청자의 `user_id`, `role`, `channel`, `daouoffice_name`을 확인하세요.
- **`user` (일반 팀원)**:
  - 팀 전체 업무 이력 조회(`daouoffice_get_team_worklogs`), 기준 정보 조회(`daouoffice_get_catalog`), 세션 상태 확인은 가능합니다.
  - 업무 이력 등록·수정·삭제(`daouoffice_draft_worklog` / `daouoffice_draft_update_worklog` / `daouoffice_draft_delete_worklog` → `daouoffice_submit_worklog`)는 반드시 **요청자 본인 명의(본인 수행 문서)**로만 수행되며, 타인 명의를 지정하거나 `daouoffice_sync_catalog`, `vault_health_check`, `telegram_ask_otp`, `force_relogin`을 호출하면 권한 오류로 차단됩니다.
  - 로컬 파일 읽기·쓰기, 터미널 실행, 외부 URL 접근은 게이트웨이(`permissions.deny`)에서 차단됩니다(일반 팀원 전체 및 `worklog`/`daily`/`report` 프로필). 팀원이 MCP/자동화 코드 수정·기능 추가를 요청하면 직접 파일을 편집하지 말고 **`request_mcp_code_change(title, details)`**를 호출해 `master` 채널로 허가 및 추가 요구사항을 요청하세요. 승인 시 `master` 권한 작업 큐에서 수정이 자동 실행되고 완료 시 요청 팀원에게도 알림이 전송됩니다.
- **`master` (관리자)**:
  - 모든 도구 및 타인 지정 등록·수정·삭제, `/sync` 동기화, 강제 재로그인, 코드 직접 수정 및 팀원 MCP 수정 허가(+추가 요구사항 입력)를 수행할 수 있습니다.

## 3. 다우오피스 업무 이력(`115. 연구개발기획실 DX파트 업무이력관리`) 규칙
1. **조회(일간·주간·월간)**:
   - 팀원 업무 요약 요청 시 `daouoffice_get_team_worklogs`를 사용합니다.
   - 세션 만료 오류가 발생하면 `daouoffice_login`을 먼저 실행합니다(`force_relogin=False`, OTP 필요 시 `master` 채널로 자동 라우팅).
2. **업무 이력 등록·수정 전 기준 정보 및 표준 지침 확인**:
   - `profiles/worklog_guidelines.md`의 Keyword·하위구분·요청부서·본문 규칙을 반드시 준수하세요.
   - `daouoffice_draft_worklog` / `daouoffice_draft_update_worklog`를 호출하기 전에 `daouoffice_get_catalog(section="categories")`로 실제 업무구분·하위구분 옵션을 확인하세요.
   - 유관 부서 협업 업무(`유관 부서 협업 검증`)에서 요청 담당자가 언급되면 `daouoffice_get_catalog(section="contacts", query=...)`로 담당자를 조회해 `requester_names`에 전달하세요.
   - 여러 건이 한 번에 입력되면 한 번의 `daouoffice_draft_worklog` 호출에 묶어 초안을 생성하세요.
   - 기존 일감 수정 요청 시 `daouoffice_get_team_worklogs`로 `doc_id`를 조회한 뒤 `daouoffice_draft_update_worklog(doc_id, updates)`로 수정 초안을 생성하세요.
   - 기존 일감 삭제 요청 시 `daouoffice_get_team_worklogs`로 `doc_id`를 확인한 뒤 `daouoffice_draft_delete_worklog(doc_ids, reason)`로 삭제 초안을 생성하고 `daouoffice_submit_worklog(draft_id)`로 승인 후 삭제하세요.
3. **`[계획]` 일간 보고 작성 · 조회 · 사후 업데이트 규칙**:
   - 일간 보고 작성, 조회, 또는 업데이트 요청 시 먼저 `daouoffice_get_daily_report_context`를 호출하고 `profiles/daily_report_guidelines.md`를 따릅니다.
   - 일반 팀원(`user`)이 일간 보고 조회를 요청하면 `existing_daily_reports`의 내용과 원문 링크를 안내합니다(미등록 시 안내 후 당일 진행 요약 제공).
   - 기존 일간 보고 문서가 있으면 팀장 수동 문구·이슈 섹션을 보존하고 추가·변경된 팀원 실적/계획만 반영해 `daouoffice_draft_update_worklog`로 수정 초안을 생성합니다.
   - `DAILY_REPORT_SLACK_CHANNEL`이 설정되어 있으면 승인 완료 시 지정된 Slack 공용 채널에도 자동 공유됩니다.
   - 제목에는 `[계획]` 접두어를 붙입니다(`is_plan=True` 또는 `planned_next_items` 전달 시 자동 부여).
   - 하단 `명일 업무 진행 계획` 표(`planned_next_items`)에는 **작성자 본인 담당 예정 업무만** 기입합니다.
4. **승인 없는 직접 저장 금지**:
   - 반드시 `daouoffice_draft_worklog` 또는 `daouoffice_draft_update_worklog`로 초안을 생성하고 `daouoffice_submit_worklog(draft_id)`를 호출해 **요청자의 현재 채널에서 `[✅ 승인]`**을 받은 뒤에만 등록·수정하세요.
   - `daouoffice_draft_worklog`는 요청자→부서/유관부서 구분, 이력 DB/표준 규칙 기반 `Keyword` 등 고신뢰 항목을 자동 유추(`auto_inferred`)해 채우며, 자동 유추가 어려운 모호한 누락(`needs_clarification: true`, `missing_fields` 존재 — 소요시간·요청부서/요청자·2차 구분·`진행중` 진행률 등)이 있으면 `daouoffice_submit_worklog` 호출 전에 누락 항목만 한 번에 되물어 추가 입력을 받은 뒤 승인 요청을 진행하세요(사용자가 생략을 명시한 경우 제외).

## 4. 요청 및 토큰 사용 이력 조회
- 게이트웨이의 모든 명령과 AI 요청은 로컬 SQLite DB(`request_history.db`)에 실측 토큰(또는 추정치)과 함께 저장됩니다.
- 사용자가 이력/사용량을 물어보면 `bot_usage_history` 도구를 호출하세요(`user` 역할은 본인 이력만 조회 가능).

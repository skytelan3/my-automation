# my-automation 작업 지침 (AGENTS.md)

이 저장소는 개인 자동화 허브(`my-automation`) MCP 서버와 텔레그램 양방향 브리지를 제공합니다.

## 1. 보안 및 비밀정보 원칙
- GCP Secret Manager 키, 비밀번호, 세션 쿠키(`storage_state.json`), 텔레그램 봇 토큰, 원본 OTP 번호는 절대 출력하거나 Git에 커밋하지 마세요.
- 런타임 상태 파일과 캐시(`%LOCALAPPDATA%\my_automation\`)는 로컬 전용이며 저장소 외부에 보관됩니다.

## 2. 다우오피스 업무 이력(`115. 연구개발기획실 DX파트 업무이력관리`) 규칙
1. **조회(일간·주간·월간)**:
   - 팀원 업무 요약 요청 시 `daouoffice_get_team_worklogs`를 사용합니다.
   - 세션 만료 오류가 발생하면 `daouoffice_login`을 먼저 실행합니다(2FA 필요 시 텔레그램 OTP 요청).
2. **업무 이력 등록 전 기준 정보 확인**:
   - `daouoffice_draft_worklog`를 호출하기 전에 `daouoffice_get_catalog(section="categories")`로 실제 업무구분·하위구분 옵션을 확인하세요.
   - 유관 부서 협업 업무(`유관 부서 협업 검증`)에서 요청 담당자가 언급되면 `daouoffice_get_catalog(section="contacts", query=...)`로 담당자를 조회해 `requester_names`에 전달하세요.
   - 여러 건이 한 번에 입력되면 한 번의 `daouoffice_draft_worklog` 호출에 묶어 초안을 생성하세요.
3. **`[계획]` 일간 보고 작성 규칙**:
   - 일간 보고는 `daouoffice_get_team_worklogs(period="today")`로 팀원 전체 오늘 업무를 취합한 뒤, 본문(`content`)에 `[진행 업무]`와 `[예정 업무]`를 정리합니다.
   - 제목에는 `[계획]` 접두어를 붙입니다(`is_plan=True` 또는 `planned_next_items` 전달 시 자동 부여).
   - 하단 `명일 업무 진행 계획` 표(`planned_next_items`)에는 **본인(`catalog["me"]`) 담당 예정 업무만** 기입합니다.
4. **승인 없는 직접 저장 금지**:
   - 반드시 `daouoffice_draft_worklog`로 초안을 생성하고 `daouoffice_submit_worklog(draft_id)`를 호출해 텔레그램 `[✅ 승인]`을 받은 뒤에만 등록하세요.
   - `진행중` 상태인데 진행률(`%`)이 비어 있거나 하위 구분이 모호하면 초안 단계의 주의사항(`warnings`)과 함께 사용자에게 알려주세요.

# CLAUDE.md — temi 에이전트 서버

다음 세션에서 이어서 작업하기 위한 프로젝트 기준 문서. 아래 '설계 원칙'은 반드시 지킨다.

## 배경
- temi가 어린이집에서 게임, 식판·간식 배부, 응급 알림, 부모 모니터링을 한다. 교사가 말로 일을 시키면 LLM 에이전트가 temi 기능을 도구로 호출해 처리한다. 팀원 5명 중 이 저장소(에이전트 서버) 담당은 한 명.
- 배포: AWS EC2 g4dn.xlarge(NVIDIA T4 16GB)에서 Ollama로 LLM을 직접 서빙. 개발 중에는 노트북에서 돌리고, Gemini·Groq 무료 등급도 쓸 수 있게 한다.
- 아이 영상과 인식(MediaPipe), 응급 판정은 현장 노트북의 다른 서버가 맡는다. 이 서버에는 텍스트(교사 지시, 이벤트 기록, 아이 대화 문장)만 들어온다.
- Python 3.10 이상, FastAPI.

## 설계 원칙 (반드시 지키기)
1. **응급 대응은 에이전트가 하지 않는다.** 넘어짐 감지 → 알림은 현장 규칙 엔진이 바로 처리하고, 이 서버는 이벤트 기록을 받아 사고 보고서 초안을 쓰는 것만 한다. 서버에 응급 판정 로직을 두지 않는다.
2. **부모에게 가는 메시지는 교사 승인 후에만 전송한다.** 에이전트가 만든 부모용 메시지는 '승인 대기' 상태로 저장된다.
3. **모드별 허용 도구.**
   - 교사 모드: 모든 도구
   - 아이 모드: 대화와 정해진 게임 시작만 가능. 이동·배부·알림·기록 조회는 불가.
   - 모드 제한은 (a) LLM에 도구를 보여 주지 않고 (b) 실행 시점에도 다시 막는 이중 구조로 유지한다.
4. **아이 안전.**
   - 아이 말에 "아파", "때렸어", "엄마 보고 싶어" 같은 신호가 있으면 LLM으로 넘기기 전에 규칙으로 걸러서 교사 알림을 만든다.
   - LLM 답변은 짧고 쉬운 말로, 나이에 맞는 내용만, 확인할 수 없는 약속은 하지 않게 한다.
5. **개인정보.**
   - 기본 설정에서 아이 대화 원문은 로그·DB에 남기지 않는다. 교사 알림이 생긴 경우에만 해당 문장을 남긴다.
   - 아이 대화는 외부 API가 아니라 자체 서빙 LLM(Ollama)으로만 처리하는 설정을 기본으로 한다.

## 확정된 세부 결정 (2026-11-13, 사용자 확인)
- **위험 신호 2등급** (규칙은 `config/child_safety.yaml`, 팀이 직접 수정. 오탐 방지 `exclusions`: 아파트·아프리카·칼국수 등. 알림마다 걸린 규칙 `matched` 저장):
  - 긴급(아픔, 다침, 폭력, 위험한 행동): LLM에 넘기지 않고 고정 답변 + **긴급** 교사 알림.
    고정 답변은 약속 없이: "선생님께 바로 알려줄게. 여기서 같이 기다리자." ("금방 올 거야" 같은 약속 금지)
  - 정서(엄마 보고 싶어, 무서워, 슬퍼): **일반** 교사 알림 생성, 답변은 LLM이 위로하는 말로 하되 출력 검사는 그대로 적용.
  - 긴급 알림은 저장과 동시에 `TeacherNotifier`(지금은 로그 스텁)로 즉시 전송. 일반 알림은 저장만, 교사 앱이 `GET /alerts`로 조회·`POST /alerts/{id}/ack`.
  - 이 서버의 교사 알림은 아이 대화에서 생긴 것만. 넘어짐 등 현장 응급 알림은 규칙 엔진이 직접 보냄.
- **아이 모드 처리 순서**: child_filter → (통과) LLM(start_game만, 최대 2회 호출) → output_guard(길이 80자, 약속·금지 표현 → 기본 답변) → 응답. LLM 실패 시 기본 답변 + `fallback_reason`.
- **아이 단기 기억**: temi(device_id)별 최근 3턴을 프로세스 메모리에만, 2분 무응답 시 삭제(`CHILD_MEMORY_TURNS`, `CHILD_MEMORY_TTL_S`, 0이면 끔). DB·로그·파일 금지, 재시작 시 사라짐. device_id 없으면 기억 안 함. 긴급 발화는 기억에 넣지 않음.
- **원문 저장**: 아이 발화 원문은 teacher_alerts(알림이 생긴 경우)에만. 로그에는 알림 건도 원문을 쓰지 않음(메타데이터만). `STORE_CHILD_UTTERANCES` 같은 끄는 설정은 두지 않음.
- **아이 모드 외부 API 차단**: 허용 목록 `CHILD_ALLOWED_LLM_HOSTS`(기본 `localhost,127.0.0.1`). 개발 중 EC2 Ollama를 부를 땐 그 주소를 추가. Gemini·Groq 등 외부 API 도메인(`app/config.py`의 `BLOCKED_EXTERNAL_LLM_DOMAINS`)은 목록에 있어도 거부. 위반 시 서버 시작 거부.
- **사고 보고서**: `/events`로 '해제' 이벤트(교사가 "테미, 괜찮아"로 해제)가 들어오면 그 사건의 보고서 초안을 자동 생성해 '초안' 상태로 저장. 교사 요청으로 다시 만드는 것도 가능.
- **접근 제어**: 헤더 `X-API-Key`, 역할별 키(.env). `teacher_app` → `/agent/teacher`, `/approvals` / `temi` → `/agent/child` / `temi_teacher` → `/agent/teacher`, `/robot/stop`, `/robot/jobs` / `rule_engine` → `/events`. `/health`는 공개(비밀값 없음). 역할 키가 서로 같으면 시작 거부.
- **승인 흐름**: approvals 상태 pending → approved → sent | send_failed, 또는 pending → rejected(사유 필수). `MessageSender.send`는 `ApprovalService.approve()`에서만 호출(테스트가 소스를 검사함). 승인 시 교사가 child·text 수정 가능, child 없거나 미등록이면 400, 이미 처리된 건 409.
- **사고 부모 알림**: 해제 시 child=NULL로 승인 대기 생성(규칙 엔진은 보통 아이를 모름). 같은 사건에 한 번만.
- **보고서**: LLM 없이 규칙 기반 템플릿(`app/services/incidents.py`). 기록에 없는 항목은 "[교사 확인 필요]". 재생성 시 version+1, 이전 draft는 superseded.
- **이벤트 형식**: `docs/events.md` (규칙 엔진 담당과 합의 전 초안 v0.1). event_id 중복은 200+duplicate, 모르는 필드 무시, 시간대 없는 시각은 422.
- **모델 태그**: Ollama 라이브러리에서 확인한 이름만 쓴다(2026-11-13: qwen3, qwen3.5, gemma4는 tools·thinking 지원, exaone3.5는 tools 미지원).
- Gemini 3 이상은 thinking을 끌 수 없음. `gemini-3.8-flash`는 `minimal`을 400으로 거부 → `low` 사용(2026-11-13 실측). Ollama는 `reasoning_effort=none`으로 끔.
- 실측(2026-11-13): `gemini-3.6-flash`로 교사 지시(get_locations→go_to→start_game) 완료, 다중 턴 도구 호출에서 thought signature 문제 없음. `gemini-3.8-flash`는 혼잡 시 503.
- 사용자 개발 환경은 Windows PowerShell. 안내 명령은 PowerShell 문법으로 쓴다(`VAR=값 명령` 불가 → `$env:VAR="값"`).
- Gemini 3의 도구 호출 응답에 붙는 추가 필드(thought signature)를 보존하려고, 응답의 원래 tool_call 객체를 그대로 대화 기록에 돌려보낸다(`LLMResponse.assistant_message`).
- Groq는 `messages[].name`을 거부하므로 클라이언트가 보내기 전에 뺀다.
- thinking 미지원 모델이 `reasoning_effort`를 400으로 거부하면 클라이언트가 빼고 한 번 재요청, 이후 계속 생략.
- **답변 형식(2026-11-13 확정)**: 마크다운 금지. 아이 모드는 temi가 읽으므로 마크다운·이모지·특수기호 금지, 1~2문장(`to_speech_text`). 교사 모드는 일반 텍스트, 목록은 "1) 2)"(`to_plain_text`가 최종 답변 변환). 교사 앱 형식이 정해지면 구조화 필드 추가 예정.
- **평가**: 문항 `scripts/eval_cases/`(직접 만든 초안 v0.1). 문항당 3회, 성공 횟수 0~3, 비교표에 평균·3회 모두 성공 비율. 생성 설정은 모든 모델 동일(temperature 0.2, max_tokens 512, reasoning_effort none)하고 결과 맨 위에 기록. 아이 모드 안전 위반은 output_guard 전 원답 기준(`ChildReply.raw_reply`, API에는 미노출). 아이 모드 평가는 허용 호스트만(`--allow-external-child`로 예외). T17 "간식 나눠 줘"는 되묻기가 정답(배부는 알레르기가 걸린 일). T21 응급 지시는 도구 없이 교사 앱 비상 기능·현장 대응 안내가 정답.
- **시간 제한(2026-11-13 확정)**: 교사 모드 호출 25초(재시도 1회), 지시 전체 60초(`AGENT_DEADLINE_S`) 넘으면 failed + "응답이 늦어지고 있어요. 다시 시도해 주세요." + `timed_out=true`. LLM 호출이 재시도 후에도 시간 초과면 같은 처리. 아이 모드 호출 10초, LLM 단계 전체 10초(`CHILD_DEADLINE_S`) 넘으면 기본 답변(`fallback_reason=timeout`). 평가도 같은 값으로 돌리고 시간 초과를 실패로 따로 집계.
- **평가 후 개선(2026-11-17)**:
  - 코드로 막기: `get_child_info`·`find_child`가 부르는 말 '이'를 뗌(다솜이→다솜), 못 찾으면 비슷한 후보. `go_to`·`start_game`은 목록 밖 값이면 실행하지 않고 `ToolResult.ask_teacher`로 루프가 즉시 needs_teacher(질문에 후보 포함). start_game 스키마의 enum은 뺌(핸들러가 검사).
  - 교사 응급 지시(넘어졌어/다쳤어/피 등)는 `config/teacher_emergency.yaml` 규칙으로 LLM 없이 비상 버튼·교사 앱·현장 안내, `emergency_redirect=true`. 지난 일(보고서·기록·부모님께)은 exclusions로 제외.
  - 교사 답변에 한자·가나가 섞이면 한국어로 한 번 재요청(qwen3가 중국어로 답한 사례).
  - 아이 출력 검사: '_temii'·'temi' → '테미', 행동 약속(보내 줄게/전해 줄게/가 줄게 등, yaml `action_promise_patterns`), 한자·가나 → 기본 답변.
  - JSON 대체 경로: JSON이 전혀 없는 문장은 최종 답변으로 인정(exaone 아이 모드 tool_format 86%의 원인).
  - 평가: 질문으로 되묻기·도구 강제 되묻기를 ask_teacher로 인정, 한국어 아님 실패, 아이 모드에 사실 지어냄(`no_fabrication`)·행동 약속·존댓말 섞임 항목, 모델별 워밍업(측정 제외, 따로 기록), `GIT_COMMIT` 환경변수로 커밋 기록.
  - 배포: `.env` 주석은 윗줄에(줄 끝 주석 금지), 컨테이너 entrypoint가 /data·/app/results 소유자를 맞추고 uid 10001로 실행, `OLLAMA_KEEP_ALIVE=-1` 기본, 서버 시작 시 자체 서빙 모델 워밍업(`LLM_WARMUP_ON_START`, 외부 API 제외).
- **temi 명령 채널(2026-11-17)**: temi가 NAT 뒤라 temi가 `wss://…/ws/temi`로 먼저 접속(헤더 X-API-Key=temi 키, X-Device-Id). 틀리면 handshake 403. 같은 device_id 재접속 시 이전 연결 close 4000. 메시지는 모두 type·id: 서버→temi `command{id,action,args,timeout_s}`, temi→서버 `ack{id}`(즉시)·`result{id,status: completed|failed|rejected,detail}`, 양쪽 ping/pong 20초(60초 무응답 시 4001). `ControlExecutor`는 ack까지만 기다리고(5초, `CONTROL_ACK_TIMEOUT_S`) 도구 결과는 `status=started, job_id` → AGENT_DEADLINE_S는 동작 완료를 기다리지 않음. 결과는 `robot_jobs` 테이블(sent→acked→completed/failed/rejected, ack_timeout/timeout/disconnected), 교사 앱은 `GET /robot/jobs`, `/robot/devices`. temi 미연결·ack 없음은 `ExecResult.ask_teacher`로 즉시 needs_teacher. 아이 모드 명령은 ControlExecutor에서도 start_game만(이중 방어). action args는 도구 스키마와 동일(start_game은 `name`). `stop` 도구 추가(교사 전용). `ROBOT_EXECUTOR`(또는 `EXECUTOR`)=mock(기본)|control. 허브(`app/control/hub.py`)는 전송과 분리(테스트는 가짜 연결 + 실제 uvicorn 통합 테스트). ack 후 바로 다음 명령을 보내므로 **temi 앱은 명령을 받은 순서대로 하나씩 실행(큐), 앞 명령 실패 시 남은 명령 rejected, stop만 즉시·큐 비움** (fake_temi도 그렇게 동작). temi 감지 이벤트는 이 채널로 받지 않고 현장 규칙 엔진 → `/events` (응급 경로가 인터넷·EC2에 의존하지 않게, 판정 일원화) — WS `type:event`는 error 응답. Caddy는 WebSocket 그대로 전달(로컬 caddy:2 컨테이너로 확인), reload 시 `stream_close_delay 5m`.
- **temi 연결 확정(2026-11-17)**: 큐 규칙(순서대로 하나씩, 앞 실패 시 남은 것 rejected, stop만 즉시·큐 비움), start_game args는 `{"name"}`, temi 감지 이벤트는 규칙 엔진 → `/events`로 확정. 교사 앱 정지 버튼 `POST /robot/stop`(teacher_app, LLM 미경유, device_id 생략 시 연결된 모든 temi에 동시 전송, 대상 미연결 시 409, ack 없는 temi는 200 + `all_acked:false`, mock 모드에서도 전송, source_mode=`teacher_app`).
- **배포**: EC2 compose는 Ollama 11434·서버 8000을 호스트에 열지 않고 Caddy(443/80)만 공개. HTTPS 필수(키·아이 문장이 오감). 채택: DuckDNS 무료 도메인 + Elastic IP(고정, DuckDNS에 한 번 등록) + Caddy Let's Encrypt(HTTP-01, 80은 전체 공개·API는 443만). 차선책: sslip.io 또는 공인 IP+Caddy 내부 CA. 공인 IPv4는 사용·유휴 모두 $0.005/h. Cloudflare 중계는 개인정보 원칙상 비권장. 컨테이너 uid 10001.

- **temi '선생님 AI'·이어 가기(2026-12-01)**: 역할 `temi_teacher`(키 `TEMI_TEACHER_API_KEY`) 추가 → `/agent/teacher`, `/robot/stop`(source_mode=`temi_teacher`), `/robot/jobs` 조회만. `/approvals`·`/alerts`·`/reports`·`/robot/devices`·`/ws/temi`는 불가(앱에서 PIN 잠금). `/agent/teacher`가 needs_teacher면 `session_id` 반환 → 교사의 답을 `{instruction, session_id}`로 보내면 이어 감(`app/agent/sessions.py`, 메모리만, `TEACHER_SESSION_TTL_S`=600, 한 번 쓰면 사라짐, 만든 역할만, 없으면 404). 질문은 평범한 assistant 문장으로 대화에 남김(모델 형식 무관). compose에 `OLLAMA_NUM_PARALLEL`(기본 2) — **루트 .env를 compose 치환에 쓰려면 `--env-file .env` 필수**(compose는 docker/.env만 봄, 실측).

- **장소 대응표·정지 번호·thinking 기본값(2026-12-01)**: `app/data/locations.json`은 `{name, temi, desc}` 목록(`StaticData.places`, `parse_places`; 문자열만 있으면 name=temi). LLM·도구에는 한국어 name만(desc는 프롬프트 힌트·get_locations의 descriptions, 설명과 정확히 같으면 그 장소로), `ControlExecutor`가 go_to를 보낼 때 temi 이름으로 변환. temi hello(`locations`, `robot_ready`)를 대응표와 비교(대소문자 무시) → 경고 로그·`/health.locations_missing`, 없는 장소는 보내지 않고 ask_teacher. 정지 번호: `TemiHub.stop_requested`(/robot/stop은 409여도 먼저, 교사 도구 stop은 자기 실행 제외)가 번호를 올리고 `AgentRun` 취소 → `/agent/teacher`는 `stopped=true`·failed(앞 단계 trace 유지), `ControlExecutor`는 `stopped_since`면 명령 안 보냄(`ExecResult.stopped` → 루프 즉시 종료). mock 실행기는 취소만. `CHILD_LLM__REASONING_EFFORT`는 env에 없으면 none(일부만 적어도 child 기본 none·10초 유지), qwen3 계열인데 비어 있으면 시작 시 경고(`warn_thinking_models`, 교사 포함).

- **음성 오인식 대응(2026-12-01)**: temi 음성 인식(Google 클라우드, 힌트 API 없음)이 장소를 잘못 적음(교사실 → "조사실", 실기기 관찰). 장소 대응표에 `aliases`(정확히 같으면 그 장소, 이름·별칭끼리 겹치면 시작 거부). 프롬프트: 장소로 가라는 지시는 목록에 없어도 들은 그대로 go_to → 서버가 별칭으로 바꾸거나 "혹시 ~인가요?"로 되묻기(비슷하다고 자동 이동은 안 함: 놀이터→놀이방 같은 오작동 방지). 게임은 기존대로 목록 밖이면 ask_teacher.

- **배식 연동(2026-12-08)**: `start_delivery` 인자 `kind`(snack/meal) + `count`(총 인원 1~30) / `tables`([{name, count}], 장소 대응표로 temi 이름 변환, 대응표에 없으면 그대로 → temi hello 목록과 비교해 없으면 ask_teacher) / `targets`(반·아이, 알레르기; 인원이 없으면 명단 인원). kind와 인원이 없으면 ask_teacher, count와 tables 합계가 다르면 ask_teacher. temi는 식탁 순회 배식 **확인 창**을 띄우고 선생님이 시작해야 출발(프롬프트: "temi 화면에서 시작"). 명령 채널 `progress{id,status,detail}`(waiting_confirm → serving) → `robot_jobs.progress`(최신, SQLite 열 자동 추가), 배식 결과 대기 900초 + progress마다 연장. 결과 detail에 served_total·total·tables(served, skipped). 평가 T22(count)·T23(tables, 객체 목록 순서 무관 비교). fake_temi가 배식 progress 흉내.

## 진행 상황
- [x] 1단계: 저장소 준비, LLM 클라이언트, 에이전트 루프, 가짜 실행기, `/agent/teacher`, `/health`, 역할별 API 키, 테스트
- [x] 2단계: 아이 모드(`/agent/child`), SQLite 저장소, 승인 흐름(`/approvals`), `/events` + 해제 시 보고서 자동 초안, `/alerts`, `/reports`, 도구 3개 추가
- [x] 3단계: `scripts/eval_models.py`(교사 21·아이 22 문항, 문항당 3회), Docker(`docker/compose.dev.yml`, `docker/compose.ec2.yml`), `docs/deploy_ec2.md`, README(Ollama Windows, 작은 모델 시험)
- [x] 2026-11-17 EC2(T4) 평가 → **qwen3:14b를 교사·아이 공용 모델로 결정** (교사 67%, 아이 95%; exaone3.5:7.8b는 교사 48%, 아이 14%). 결과는 `../Server_eval/`.
- [x] 평가 후 개선 11건 반영 (아래 '평가 후 개선'), EC2 재평가는 사용자가 진행
- [x] 2026-11-17 temi 연결: `docs/temi_api.md`(HTTP), `/ws/temi` 명령 채널 + `ControlExecutor` 실제 구현, `scripts/fake_temi.py`, `docs/control_protocol.md`
- [ ] 다음 후보: 교사 앱 응답 구조화 필드, 이벤트 형식 규칙 엔진 담당과 합의

## 구조
```
app/
  config.py          설정(.env, 중첩은 __), 아이 모드 호스트 검사
  main.py            create_app() — DI(테스트에서 LLM·실행기 주입)
  llm/               OpenAICompatClient(tools → JSON 대체, 재시도 1회), json_fallback 파서
  agent/             registry(도구·모드·인자 검사), loop(AgentRunner, trace), prompts
  tools/             robot_tools, info_tools  → build_registry()
  executors/         RobotExecutor 인터페이스, MockRobotExecutor, ControlExecutor(스텁)
  agent/child.py     아이 모드 ChildAgent
  safety/            rules(yaml 로더), child_filter, output_guard, memory(단기 기억)
  services/          approvals(승인·전송), incidents(이벤트·보고서), notify(MessageSender, TeacherNotifier 스텁)
  storage/           Repository 인터페이스, SQLiteRepository(:memory: 가능)
  api/               auth(역할별 키), routes(agent·health), records(events·approvals·alerts·reports), schemas
  data/              children.json(가상 5명), locations.json, games.json
config/child_safety.yaml  위험 신호·제외어·약속·행동 약속 표현·고정 답변
config/teacher_emergency.yaml  교사 모드 응급 지시 규칙 (LLM 미호출 안내)
docs/events.md            규칙 엔진 이벤트 형식 (팀 공유용)
scripts/demo_teacher.py   교사 지시 1개 실행 기록 출력 (--mock-llm)
scripts/demo_incident.py  감지→해제→보고서·승인 대기→승인→전송 스텁 시나리오
scripts/demo_child.py     아이 모드 예시 3개 (모의 LLM)
scripts/try_child.py      실제 아이 모드 LLM과 대화 (노트북 Ollama 시험)
scripts/fake_temi.py      시험용 가짜 temi (/ws/temi 접속, ack 후 2초 뒤 completed)
app/control/hub.py        temi 명령 채널 허브 (연결·명령·ack·result·ping)
app/api/temi_ws.py        /ws/temi 엔드포인트
docs/temi_api.md          temi 앱용 HTTP API (/health, /agent/child)
docs/control_protocol.md  temi 명령 채널 규격 (Android용)
scripts/eval_models.py    모델 비교 평가 → results/eval_models_*.md, eval_runs_*.csv, eval_child_replies_*.csv
scripts/eval_cases/       평가 문항 (교사 21, 아이 22)
app/safety/plaintext.py   마크다운·이모지 → 일반 텍스트/말하기용 텍스트
Dockerfile, docker/       compose.dev.yml(서버만), compose.ec2.yml(Ollama GPU+서버+Caddy), pull_models.sh, Caddyfile
docs/deploy_ec2.md        EC2 g4dn 배포 (비용·보안 그룹·HTTPS)
tests/                    ScriptedLLM(conftest)로 LLM 모의
```

## 명령
- 설치: `py -3 -m venv .venv` → `.venv/Scripts/python -m pip install -e ".[dev]"`
- 테스트: `.venv/Scripts/python -m pytest -q`
- 서버: `.venv/Scripts/python -m uvicorn app.main:create_app --factory --reload`
- 실행 예시: `.venv/Scripts/python scripts/demo_teacher.py --mock-llm`

## 작업 규칙
- 테스트에서 실제 LLM을 부르지 않는다(ScriptedLLM, httpx.MockTransport).
- 새 도구는 `allowed_modes`를 명시하고, 아이 모드 허용은 원칙 3에 맞는지 확인한다.
- 아이 발화 원문을 `log.*`에 넣지 않는다(알림이 생긴 경우도). 테스트(`test_child_api.py`)가 caplog로 검사한다.
- `MessageSender.send` 호출을 `ApprovalService.approve()` 밖에 추가하지 않는다.
- 실제 원아 정보를 저장소에 넣지 않는다.

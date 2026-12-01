"""temi_teacher 역할과 needs_teacher 뒤 이어 가기(session_id)."""

import pytest

from app.agent.sessions import TeacherSessions

from .conftest import RULE_KEY, TEACHER_KEY, TEMI_KEY, TEMI_TEACHER_KEY, call, text_reply, tools_reply

T = {"X-API-Key": TEACHER_KEY}
TT = {"X-API-Key": TEMI_TEACHER_KEY}


# --- 권한 ---

def test_temi_teacher_can_use_teacher_agent(client, teacher_llm):
    teacher_llm.script.append(text_reply("네"))
    r = client.post("/agent/teacher", json={"instruction": "안녕"}, headers=TT)
    assert r.status_code == 200 and r.json()["answer"] == "네"


@pytest.mark.parametrize("method,path", [
    ("get", "/approvals"),
    ("post", "/approvals/1/approve"),
    ("post", "/approvals/1/reject"),
    ("get", "/alerts"),
    ("get", "/reports"),
    ("get", "/robot/devices"),
])
def test_temi_teacher_blocked_from_teacher_app_only_apis(client, method, path):
    kw = {"json": {"reason": "x"}} if path.endswith("reject") else {}
    r = getattr(client, method)(path, headers=TT, **kw)
    assert r.status_code == 403


def test_temi_teacher_cannot_use_child_or_events(client):
    assert client.post("/agent/child", json={"text": "안녕"}, headers=TT).status_code == 403
    assert client.post("/events", json={}, headers=TT).status_code == 403


@pytest.mark.parametrize("key", [TEMI_KEY, RULE_KEY])
def test_other_roles_still_cannot_read_jobs(client, key):
    assert client.get("/robot/jobs", headers={"X-API-Key": key}).status_code == 403


def test_temi_teacher_can_read_jobs(client):
    assert client.get("/robot/jobs", headers=TT).status_code == 200
    assert client.get("/robot/jobs/nope", headers=TT).status_code == 404


# --- 이어 가기 ---

def test_needs_teacher_then_continue(client, teacher_llm, executor):
    teacher_llm.script += [
        tools_reply(call("ask_teacher", question="어느 장소로 갈까요?")),
        tools_reply(call("go_to", location="식당")),
        text_reply("식당으로 갔습니다."),
    ]
    first = client.post("/agent/teacher", json={"instruction": "저기로 가 줘"}, headers=TT).json()
    assert first["status"] == "needs_teacher" and first["question"] == "어느 장소로 갈까요?"
    sid = first["session_id"]
    assert sid

    second = client.post("/agent/teacher", json={"instruction": "식당", "session_id": sid}, headers=TT).json()
    assert second["status"] == "completed" and second["session_id"] is None
    assert executor.current_location == "식당"
    # 이어 간 요청에는 앞 지시, 질문, 교사의 답이 차례로 들어 있다
    msgs = teacher_llm.requests[1]["messages"]
    assert msgs[0]["role"] == "system"
    assert [m.get("content") for m in msgs[1:]] == ["저기로 가 줘", "어느 장소로 갈까요?", "식당"]
    assert second["trace"][0]["type"] == "teacher_answer"


def test_session_used_once(client, teacher_llm):
    teacher_llm.script += [tools_reply(call("ask_teacher", question="몇 시요?")), text_reply("알겠습니다.")]
    sid = client.post("/agent/teacher", json={"instruction": "알려 줘"}, headers=T).json()["session_id"]
    assert client.post("/agent/teacher", json={"instruction": "3시", "session_id": sid}, headers=T).status_code == 200
    r = client.post("/agent/teacher", json={"instruction": "3시", "session_id": sid}, headers=T)
    assert r.status_code == 404 and "다시 지시" in r.json()["detail"]


def test_session_not_shared_between_roles(client, teacher_llm):
    teacher_llm.script.append(tools_reply(call("ask_teacher", question="어디요?")))
    sid = client.post("/agent/teacher", json={"instruction": "가 줘"}, headers=TT).json()["session_id"]
    assert client.post("/agent/teacher", json={"instruction": "식당", "session_id": sid},
                       headers=T).status_code == 404


def test_unknown_session_404(client):
    r = client.post("/agent/teacher", json={"instruction": "식당", "session_id": "nope"}, headers=T)
    assert r.status_code == 404


def test_completed_has_no_session(client, teacher_llm):
    teacher_llm.script.append(text_reply("네"))
    assert client.post("/agent/teacher", json={"instruction": "안녕"}, headers=T).json()["session_id"] is None


def test_unknown_location_ask_then_continue(client, teacher_llm, executor):
    """도구가 목록 밖 장소로 되물은 경우에도 이어 갈 수 있다 (남은 도구 호출은 실행 안 함으로 기록)."""
    teacher_llm.script += [
        tools_reply(call("go_to", location="우주정거장"), call("speak", text="출발!")),
        tools_reply(call("go_to", location="식당")),
        text_reply("식당으로 갔습니다."),
    ]
    first = client.post("/agent/teacher", json={"instruction": "우주정거장 가"}, headers=T).json()
    assert first["status"] == "needs_teacher" and first["session_id"]
    second = client.post("/agent/teacher", json={"instruction": "식당으로", "session_id": first["session_id"]},
                         headers=T).json()
    assert second["status"] == "completed" and executor.current_location == "식당"
    msgs = teacher_llm.requests[1]["messages"]
    tool_ids = {m["tool_call_id"] for m in msgs if m["role"] == "tool"}
    assistant_calls = [c["id"] for m in msgs if m["role"] == "assistant" for c in m.get("tool_calls", [])]
    assert set(assistant_calls) <= tool_ids  # 모든 도구 호출에 결과가 있음


def test_emergency_answer_still_redirected(client, teacher_llm):
    teacher_llm.script.append(tools_reply(call("ask_teacher", question="무슨 일인가요?")))
    sid = client.post("/agent/teacher", json={"instruction": "좀 와 봐"}, headers=T).json()["session_id"]
    body = client.post("/agent/teacher", json={"instruction": "아이가 넘어졌어", "session_id": sid},
                       headers=T).json()
    assert body["emergency_redirect"] is True and len(teacher_llm.requests) == 1


# --- 저장소 ---

class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def test_sessions_expire():
    c = Clock()
    s = TeacherSessions(ttl_s=600, clock=c)
    sid = s.save([{"role": "user", "content": "x"}], "temi_teacher")
    c.t = 599
    assert s.take(sid, "temi_teacher") is not None
    sid = s.save([], "temi_teacher")
    c.t += 601
    assert s.take(sid, "temi_teacher") is None and len(s) == 0


def test_sessions_cap_drops_oldest():
    s = TeacherSessions(ttl_s=600, max_sessions=2)
    a = s.save([], None)
    b = s.save([], None)
    c = s.save([], None)
    assert s.take(a, None) is None and s.take(b, None) == [] and s.take(c, None) == []


def test_sessions_disabled():
    assert TeacherSessions(ttl_s=0).save([], None) is None

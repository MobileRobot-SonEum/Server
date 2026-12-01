"""장소 대응표(한국어 이름 ↔ temi 저장 이름)와 정지 번호(stop epoch) 단위 테스트."""

import asyncio

import pytest

from app.control.hub import AgentRun
from app.data import Place, StaticData, parse_places
from app.executors import ControlExecutor

from .conftest import TEACHER_KEY, TEMI_TEACHER_KEY, call, text_reply, tools_reply
from .test_control_hub import FakeConnIO, make_hub, wait_for_command

PLACES = [Place("놀이방", "playroom", "블록 코너"), Place("충전기", "home base", "충전 위치"), Place("식당", "식당")]


# --- 대응표 ---

def test_parse_places_accepts_objects_and_strings():
    ps = parse_places([{"name": "놀이방", "temi": "playroom", "desc": "블록 코너"}, "식당"])
    assert ps == [Place("놀이방", "playroom", "블록 코너"), Place("식당", "식당", "")]


@pytest.mark.parametrize("raw", [
    [{"name": "a", "temi": "x"}, {"name": "a", "temi": "y"}],
    [{"name": "a", "temi": "X"}, {"name": "b", "temi": "x"}],  # temi 이름은 대소문자 무시로 겹침
    [{"name": "", "temi": "x"}],
])
def test_parse_places_rejects_duplicates_and_blank(raw):
    with pytest.raises(ValueError):
        parse_places(raw)


def test_static_data_lookup_by_name_or_desc():
    d = StaticData(places=PLACES)
    assert d.locations == ["놀이방", "충전기", "식당"]
    assert d.temi_name("놀이방") == "playroom"
    assert d.place("블록 코너").name == "놀이방"  # 설명이 정확히 같으면 그 장소
    assert d.place("playroom") is None  # temi 이름으로는 찾지 않음 (LLM에 안 보임)
    assert "놀이방=블록 코너" in d.place_hints()


def test_shipped_locations_json_loads():
    d = StaticData.load()
    assert d.temi_name("충전기") == "home base"
    assert len(d.locations) == len(d.places) >= 1


# --- hello 위치 비교 ---

def test_hello_reports_missing_places():
    async def scenario():
        hub, _ = make_hub(places=PLACES)
        io = FakeConnIO()
        conn = await hub.connect("temi-1", io.send, io.close)
        assert hub.locations_missing("temi-1") is None  # hello 전에는 모름
        await hub.handle_message(conn, {"type": "hello", "id": "h1", "locations": ["Home Base", "a", "b"],
                                        "robot_ready": True})
        assert [p.name for p in hub.locations_missing("temi-1")] == ["놀이방", "식당"]  # 대소문자 무시
        # temi 준비 전(빈 목록·robot_ready=false)이면 다시 모름
        await hub.handle_message(conn, {"type": "hello", "id": "h2", "locations": [], "robot_ready": False})
        assert hub.locations_missing("temi-1") is None
        await hub.handle_message(conn, {"type": "hello", "id": "h3", "locations": ["playroom", "home base", "식당"]})
        assert hub.locations_missing("temi-1") == []
        await hub.shutdown()
    asyncio.run(scenario())


def test_old_app_empty_list_without_ready_flag_is_unknown():
    async def scenario():
        hub, _ = make_hub(places=PLACES)
        io = FakeConnIO()
        conn = await hub.connect("temi-1", io.send, io.close)
        await hub.handle_message(conn, {"type": "hello", "id": "h1", "locations": []})
        assert hub.locations_missing("temi-1") is None
        await hub.shutdown()
    asyncio.run(scenario())


# --- ControlExecutor: 한국어 → temi 이름 ---

def test_executor_sends_temi_name():
    async def scenario():
        hub, repo = make_hub(places=PLACES)
        io = FakeConnIO()
        conn = await hub.connect("temi-1", io.send, io.close)
        ex = ControlExecutor(hub, PLACES)
        assert ex.locations == ["놀이방", "충전기", "식당"]
        task = asyncio.create_task(ex.go_to("놀이방"))
        cmd = await wait_for_command(io)
        assert cmd["args"] == {"location": "playroom"}
        await hub.handle_message(conn, {"type": "ack", "id": cmd["id"]})
        r = await task
        assert r.ok and "playroom" not in str(r.detail)  # LLM에 가는 결과에 temi 이름 없음
        assert (await ex.get_locations()).detail["locations"] == ["놀이방", "충전기", "식당"]
        await hub.shutdown()
    asyncio.run(scenario())


def test_executor_refuses_place_missing_on_temi():
    async def scenario():
        hub, _ = make_hub(places=PLACES)
        io = FakeConnIO()
        conn = await hub.connect("temi-1", io.send, io.close)
        await hub.handle_message(conn, {"type": "hello", "id": "h", "locations": ["home base"], "robot_ready": True})
        r = await ControlExecutor(hub, PLACES).go_to("놀이방")
        assert not r.ok and "저장돼 있지 않아요" in r.ask_teacher and "playroom" in r.ask_teacher
        assert "playroom" not in r.error  # LLM에는 temi 이름을 보이지 않음
        assert io.commands() == []
        await hub.shutdown()
    asyncio.run(scenario())


# --- 정지 번호 ---

def test_stop_blocks_commands_of_runs_started_before():
    async def scenario():
        hub, _ = make_hub(places=PLACES)
        io = FakeConnIO()
        await hub.connect("temi-1", io.send, io.close)
        run = hub.start_run(None)
        ex = ControlExecutor(hub, PLACES).bind(None, "teacher", run)
        hub.stop_requested("temi-1")
        assert run.stopped
        r = await ex.speak("안녕")
        assert not r.ok and r.stopped and io.commands() == []
        hub.end_run(run)

        # 정지 뒤 새 실행은 정상
        run2 = hub.start_run(None)
        ex2 = ControlExecutor(hub, PLACES).bind(None, "teacher", run2)
        task = asyncio.create_task(ex2.speak("다시"))
        cmd = await wait_for_command(io)
        assert cmd["action"] == "speak"
        await hub.handle_message(hub._conns["temi-1"], {"type": "ack", "id": cmd["id"]})
        assert (await task).ok
        await hub.shutdown()
    asyncio.run(scenario())


def test_stop_other_device_does_not_block():
    hub, _ = make_hub()
    run = hub.start_run("temi-1")
    hub.stop_requested("temi-2")
    assert not run.stopped and not hub.stopped_since(run, "temi-1")
    hub.stop_requested(None)  # 전체 정지
    assert run.stopped and hub.stopped_since(run, "temi-1")


def test_stop_cancels_running_task():
    async def scenario():
        hub, _ = make_hub()
        run = hub.start_run(None)
        run.task = asyncio.create_task(asyncio.sleep(10))
        hub.stop_requested(None)
        with pytest.raises(asyncio.CancelledError):
            await run.task
    asyncio.run(scenario())


def test_teacher_stop_tool_keeps_own_run_going():
    """교사 도구 stop("멈추고 충전기로 가"): 자기 실행은 이어서, 다른 실행은 취소."""
    async def scenario():
        hub, _ = make_hub(places=PLACES)
        io = FakeConnIO()
        conn = await hub.connect("temi-1", io.send, io.close)
        other = hub.start_run(None)
        mine = hub.start_run(None)
        ex = ControlExecutor(hub, PLACES).bind(None, "teacher", mine)

        async def ack_all():
            seen = set()
            while True:
                for c in io.commands():
                    if c["id"] not in seen:
                        seen.add(c["id"])
                        await hub.handle_message(conn, {"type": "ack", "id": c["id"]})
                await asyncio.sleep(0.005)
        acker = asyncio.create_task(ack_all())
        assert (await ex.stop()).ok
        assert other.stopped and not mine.stopped
        r = await ex.go_to("충전기")
        assert r.ok and [c["action"] for c in io.commands()] == ["stop", "go_to"]
        assert io.commands()[1]["args"] == {"location": "home base"}
        acker.cancel()
        await hub.shutdown()
    asyncio.run(scenario())


def test_agent_run_dataclass_identity():
    a, b = AgentRun(None, 0), AgentRun(None, 0)
    assert a != b and len({a, b}) == 2  # 같은 값이어도 다른 실행


# --- API ---

def test_health_locations_missing_empty_without_temi(client):
    assert client.get("/health").json()["locations_missing"] == {}


def test_stop_cancels_mock_mode_agent_and_reports_stopped(client, teacher_llm, app):
    """mock 실행기에서도 /robot/stop은 진행 중인 교사 에이전트를 취소한다 (temi 미연결이면 409지만 취소는 됨)."""
    from .conftest import Delayed
    teacher_llm.script += [tools_reply(call("speak", text="안녕")), Delayed(2.0, text_reply("끝"))]
    import threading
    result = {}

    def run_agent():
        result["body"] = client.post("/agent/teacher", json={"instruction": "인사해"},
                                     headers={"X-API-Key": TEMI_TEACHER_KEY}).json()
    t = threading.Thread(target=run_agent)
    t.start()
    for _ in range(200):  # 두 번째 LLM 호출(2초 지연) 중일 때 정지
        if len(teacher_llm.requests) >= 2:
            break
        import time
        time.sleep(0.01)
    r = client.post("/robot/stop", headers={"X-API-Key": TEACHER_KEY})
    assert r.status_code == 409  # 연결된 temi 없음
    t.join(5)
    body = result["body"]
    assert body["status"] == "failed" and body["stopped"] is True and "정지" in body["answer"]
    assert [s["name"] for s in body["trace"] if s["type"] == "tool"] == ["speak"]  # 앞 단계 기록은 남음
    assert any(s["type"] == "stopped" for s in body["trace"])


# --- 음성 인식 오인식 (별칭) ---

def test_alias_maps_to_place():
    d = StaticData(places=parse_places([{"name": "교사실", "temi": "교사실", "aliases": ["조사실"]}, "놀이방"]))
    assert d.place("조사실").name == "교사실"
    assert d.place("조사 실") is None  # 정확히 같을 때만


def test_alias_must_not_clash_with_names():
    with pytest.raises(ValueError):
        parse_places([{"name": "교사실", "temi": "a", "aliases": ["놀이방"]}, {"name": "놀이방", "temi": "b"}])


def test_shipped_table_has_observed_misrecognition():
    assert StaticData.load().place("조사실").name == "교사실"


def test_misheard_place_goes_via_alias(client, teacher_llm, executor):
    teacher_llm.script += [tools_reply(call("go_to", location="조사실")), text_reply("교사실로 갑니다")]
    body = client.post("/agent/teacher", json={"instruction": "조사실로 가줘"},
                       headers={"X-API-Key": TEACHER_KEY}).json()
    assert body["status"] == "completed" and executor.current_location == "교사실"


def test_unknown_similar_place_asks_with_suggestion(client, teacher_llm, executor):
    teacher_llm.script.append(tools_reply(call("go_to", location="교사싱")))
    body = client.post("/agent/teacher", json={"instruction": "교사싱으로 가줘"},
                       headers={"X-API-Key": TEACHER_KEY}).json()
    assert body["status"] == "needs_teacher" and "혹시 교사실" in body["question"] and body["session_id"]

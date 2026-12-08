"""배식(start_delivery): 인자(count·tables·targets), 되묻기, 명령 채널 progress."""

import asyncio

import pytest

from app.data import Place, StaticData, parse_places
from app.executors import ControlExecutor

from .conftest import TEACHER_KEY, call, text_reply, tools_reply
from .test_control_hub import FakeConnIO, make_hub, wait_for_command

H = {"X-API-Key": TEACHER_KEY}


def deliver(client, teacher_llm, **args):
    teacher_llm.script += [tools_reply(call("start_delivery", **args)), text_reply("temi 화면에서 시작을 눌러 주세요")]
    return client.post("/agent/teacher", json={"instruction": "배식"}, headers=H).json()


def tool_step(body):
    return next(s for s in body["trace"] if s["type"] == "tool" and s["name"] == "start_delivery")


def test_count_only(client, teacher_llm, executor):
    body = deliver(client, teacher_llm, kind="snack", count=5)
    assert body["status"] == "completed"
    step = tool_step(body)
    assert step["ok"] and step["result"]["count"] == 5 and "시작" in step["result"]["note"]
    assert executor.calls[-1] == ("start_delivery", {"kind": "snack", "targets": [], "count": 5, "tables": None})


def test_tables_translated_and_hidden(client, teacher_llm, executor, app):
    app.state.data.places = parse_places([{"name": "해님 식탁", "temi": "table-sun"}, "식탁2"])
    body = deliver(client, teacher_llm, kind="meal", tables=[{"name": "해님 식탁", "count": 3}, {"name": "식탁2", "count": 2}])
    step = tool_step(body)
    assert step["ok"] and step["result"]["count"] == 5
    assert step["result"]["tables"] == [{"name": "해님 식탁", "count": 3}, {"name": "식탁2", "count": 2}]
    assert "table-sun" not in str(step["result"])  # LLM에는 temi 이름이 안 보임
    sent = executor.calls[-1][1]["tables"]
    assert sent[0] == {"name": "해님 식탁", "location": "table-sun", "count": 3}
    assert sent[1]["location"] == "식탁2"  # 대응표에 없으면 그대로 (temi가 확인)


def test_targets_only_uses_roster(client, teacher_llm, executor, data):
    body = deliver(client, teacher_llm, kind="snack", targets=["햇살반"])
    step = tool_step(body)
    n = len(data.children_in_class("햇살반"))
    assert step["ok"] and step["result"]["count"] == n and step["result"]["count_from"] == "반 명단"
    assert "allergy_notes" in step["result"]


def test_missing_count_asks(client, teacher_llm, executor):
    teacher_llm.script.append(tools_reply(call("start_delivery", kind="snack")))
    body = client.post("/agent/teacher", json={"instruction": "간식 나눠 줘"}, headers=H).json()
    assert body["status"] == "needs_teacher" and "몇 명" in body["question"]
    assert not any(c[0] == "start_delivery" for c in executor.calls)


def test_count_tables_mismatch_asks(client, teacher_llm, executor):
    teacher_llm.script.append(tools_reply(call("start_delivery", kind="snack", count=5,
                                               tables=[{"name": "식탁1", "count": 3}])))
    body = client.post("/agent/teacher", json={"instruction": "배식"}, headers=H).json()
    assert body["status"] == "needs_teacher" and "5명" in body["question"] and "3명" in body["question"]


@pytest.mark.parametrize("args,err", [
    ({"kind": "snack", "count": 31}, "1~30"),
    ({"kind": "snack", "tables": [{"name": "식탁1", "count": 0}]}, "1~30"),
    ({"kind": "snack", "count": "5"}, "integer"),
])
def test_bad_counts_rejected(client, teacher_llm, executor, args, err):
    teacher_llm.script += [tools_reply(call("start_delivery", **args)), text_reply("다시 확인해 주세요")]
    body = client.post("/agent/teacher", json={"instruction": "배식"}, headers=H).json()
    step = tool_step(body)
    assert not step["ok"] and err in step["error"]
    assert not any(c[0] == "start_delivery" for c in executor.calls)


def test_duplicate_table_asks(client, teacher_llm, executor):
    teacher_llm.script.append(tools_reply(call("start_delivery", kind="snack",
                                               tables=[{"name": "식탁1", "count": 1}, {"name": "식탁1", "count": 2}])))
    body = client.post("/agent/teacher", json={"instruction": "배식"}, headers=H).json()
    assert body["status"] == "needs_teacher" and "두 번" in body["question"]


def test_prompt_rule(client, teacher_llm):
    teacher_llm.script.append(text_reply("네"))
    client.post("/agent/teacher", json={"instruction": "안녕"}, headers=H)
    system = teacher_llm.requests[0]["messages"][0]["content"]
    assert "count=5" in system and "tables" in system and "temi 화면에서 '시작'" in system


# --- ControlExecutor + 허브 progress ---

def test_executor_checks_tables_against_temi_locations():
    async def scenario():
        hub, _ = make_hub(places=[Place("충전기", "home base")])
        io = FakeConnIO()
        conn = await hub.connect("temi-1", io.send, io.close)
        await hub.handle_message(conn, {"type": "hello", "id": "h", "locations": ["home base", "식탁1"],
                                        "robot_ready": True})
        ex = ControlExecutor(hub, hub.places)
        r = await ex.start_delivery("snack", [], tables=[{"name": "식탁9", "location": "식탁9", "count": 2}])
        assert not r.ok and "식탁9" in r.ask_teacher and io.commands() == []
        task = asyncio.create_task(ex.start_delivery("snack", [], tables=[{"name": "식탁1", "location": "식탁1",
                                                                            "count": 2}]))
        cmd = await wait_for_command(io)
        assert cmd["action"] == "start_delivery" and cmd["timeout_s"] == 900.0
        assert cmd["args"]["tables"] == [{"name": "식탁1", "location": "식탁1", "count": 2}]
        await hub.handle_message(conn, {"type": "ack", "id": cmd["id"]})
        assert (await task).ok
        await hub.shutdown()
    asyncio.run(scenario())


def test_progress_recorded_and_extends_deadline():
    async def scenario():
        hub, repo = make_hub(action_timeouts={"start_delivery": 0.3}, result_grace_s=0.0)
        io = FakeConnIO()
        conn = await hub.connect("temi-1", io.send, io.close)
        task = asyncio.create_task(hub.send_command("temi-1", "start_delivery", {"kind": "snack", "count": 2}, "teacher"))
        cmd = await wait_for_command(io)
        # ack 없이 progress가 먼저 와도 ack로 처리
        await hub.handle_message(conn, {"type": "progress", "id": cmd["id"], "status": "waiting_confirm",
                                        "detail": {"total": 2}})
        job = await task
        assert job["status"] == "acked"
        assert repo.get_job(cmd["id"])["progress"]["status"] == "waiting_confirm"
        for _ in range(3):  # progress가 계속 오면 0.3초 제한을 넘어도 timeout 되지 않음
            await asyncio.sleep(0.2)
            await hub.handle_message(conn, {"type": "progress", "id": cmd["id"], "status": "serving",
                                            "detail": {"index": 0, "tables": 1}})
        assert repo.get_job(cmd["id"])["status"] == "acked"
        p = repo.get_job(cmd["id"])["progress"]
        assert p["status"] == "serving" and p["detail"] == {"index": 0, "tables": 1} and p["at"]
        await hub.handle_message(conn, {"type": "result", "id": cmd["id"], "status": "completed",
                                        "detail": {"message": "배식 완료", "served_total": 2, "total": 2}})
        done = repo.get_job(cmd["id"])
        assert done["status"] == "completed" and done["detail"]["served_total"] == 2
        # 끝난 뒤 progress는 무시
        await hub.handle_message(conn, {"type": "progress", "id": cmd["id"], "status": "serving"})
        assert repo.get_job(cmd["id"])["progress"]["status"] == "serving" and repo.get_job(cmd["id"])["status"] == "completed"
        await hub.shutdown()
    asyncio.run(scenario())


def test_progress_timeout_without_updates():
    async def scenario():
        hub, repo = make_hub(action_timeouts={"start_delivery": 0.2}, result_grace_s=0.0)
        io = FakeConnIO()
        conn = await hub.connect("temi-1", io.send, io.close)
        task = asyncio.create_task(hub.send_command("temi-1", "start_delivery", {"kind": "snack", "count": 1}, "teacher"))
        cmd = await wait_for_command(io)
        await hub.handle_message(conn, {"type": "ack", "id": cmd["id"]})
        await task
        await asyncio.sleep(0.35)
        assert repo.get_job(cmd["id"])["status"] == "timeout"
        await hub.shutdown()
    asyncio.run(scenario())


def test_bad_progress_messages():
    async def scenario():
        hub, _ = make_hub()
        io = FakeConnIO()
        conn = await hub.connect("temi-1", io.send, io.close)
        await hub.handle_message(conn, {"type": "progress", "id": "nope", "status": "serving"})
        await hub.handle_message(conn, {"type": "progress", "id": "x", "status": ""})
        errors = [m for m in io.sent if m["type"] == "error"]
        assert len(errors) == 2
        await hub.shutdown()
    asyncio.run(scenario())


def test_jobs_api_shows_progress(client, repo):
    repo.add_job("j1", "temi-1", "start_delivery", {"kind": "snack"}, "teacher")
    repo.update_job("j1", "acked", acked=True)
    repo.update_job_progress("j1", "serving", {"index": 1, "tables": 3})
    j = client.get("/robot/jobs/j1", headers=H).json()
    assert j["progress"]["status"] == "serving" and j["progress"]["detail"]["index"] == 1


def test_old_db_gets_progress_column(tmp_path):
    import sqlite3
    from app.storage import SQLiteRepository
    from .test_control_hub import now
    db = tmp_path / "old.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE robot_jobs (id TEXT PRIMARY KEY, device_id TEXT NOT NULL, action TEXT NOT NULL, "
              "args TEXT NOT NULL, source_mode TEXT NOT NULL, status TEXT NOT NULL, detail TEXT, created_at TEXT NOT NULL, "
              "acked_at TEXT, finished_at TEXT)")
    c.commit()
    c.close()
    repo = SQLiteRepository(str(db), now)
    repo.add_job("a", "t", "go_to", {}, "teacher")
    assert repo.get_job("a")["progress"] is None
    repo.close()


def test_count_zero_means_missing(client, teacher_llm, executor):
    teacher_llm.script.append(tools_reply(call("start_delivery", kind="snack", count=0)))
    body = client.post("/agent/teacher", json={"instruction": "간식 배식 해줘"}, headers=H).json()
    assert body["status"] == "needs_teacher" and "몇 명" in body["question"]
    assert not any(c[0] == "start_delivery" for c in executor.calls)


@pytest.mark.parametrize("heard,expected", [
    ("식탁 일", "식탁1"), ("식탁 이", "식탁2"), ("식탁 삼", "식탁3"), ("식탁 사", "식탁4"),
    ("1번 식탁", "식탁1"), ("일 번 식탁", "식탁1"), ("식탁 2번", "식탁2"), ("두 번째 식탁", "식탁2"),
    ("첫 번째 식탁", "식탁1"), ("식탁3", "식탁3"), ("식탁 4", "식탁4"),
])
def test_table_number_from_speech(client, teacher_llm, executor, heard, expected):
    body = deliver(client, teacher_llm, kind="snack", tables=[{"name": heard, "count": 2}])
    step = tool_step(body)
    assert step["ok"] and step["result"]["tables"] == [{"name": expected, "count": 2}]
    assert executor.calls[-1][1]["tables"][0]["location"] == expected


@pytest.mark.parametrize("heard", ["식탁 위", "식탁의", "식탁에"])
def test_unclear_table_asks(client, teacher_llm, executor, heard):
    teacher_llm.script.append(tools_reply(call("start_delivery", kind="snack", tables=[{"name": heard, "count": 2}])))
    body = client.post("/agent/teacher", json={"instruction": "배식"}, headers=H).json()
    assert body["status"] == "needs_teacher" and "몇 번 식탁" in body["question"]
    assert not any(c[0] == "start_delivery" for c in executor.calls)


def test_table_normalize_keeps_named_tables():
    from app.data import table_from_speech
    assert table_from_speech("창가 식탁") == (None, False)
    assert table_from_speech("식탁") == (None, False)
    assert table_from_speech("놀이방") == (None, False)

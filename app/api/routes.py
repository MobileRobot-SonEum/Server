from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException, Request

from app.agent.child import ChildAgent
from app.agent.loop import AgentRunner
from app.agent.prompts import build_teacher_prompt
from app.agent.registry import CHILD, TEACHER, ToolContext

from .auth import require_role
from .schemas import AgentResponse, ChildRequest, ChildResponse, HealthResponse, ModelInfo, TeacherRequest

log = logging.getLogger(__name__)
router = APIRouter()


@router.post("/agent/teacher", response_model=AgentResponse)
async def agent_teacher(req: TeacherRequest, request: Request,
                        role: str | None = Depends(require_role("teacher_app", "temi_teacher"))) -> AgentResponse:
    st = request.app.state
    sessions = st.teacher_sessions
    history = None
    if req.session_id:
        history = sessions.take(req.session_id, role)
        if history is None:
            raise HTTPException(404, "이어 갈 대화가 없거나 시간이 지나 사라졌습니다. 처음부터 다시 지시해 주세요.")
    # 정지 번호: /robot/stop이 오면 이 실행을 취소하고, 실행기는 정지 뒤 명령을 보내지 않는다
    hub = st.temi_hub
    run = hub.start_run(None)
    ctx = ToolContext(executor=_bind(st.executor, None, TEACHER, run), data=st.data, mode=TEACHER,
                      services=st.services)
    runner = AgentRunner(
        llm=st.teacher_llm,
        registry=st.registry,
        ctx=ctx,
        system_prompt=build_teacher_prompt(st.data.locations, st.data.games,
                                           today=st.services["now"]().date().isoformat(),
                                           place_hints=st.data.place_hints()),
        max_steps=st.settings.agent_max_steps,
        deadline_s=st.settings.agent_deadline_s,
        emergency_rules=st.teacher_emergency_rules,
        stopped=lambda: run.stopped,
    )
    task = asyncio.create_task(runner.run(req.instruction, history=history))
    run.task = task
    try:
        result = await task  # 요청이 끊겨 이 함수가 취소되면 task도 함께 취소된다
    finally:
        hub.end_run(run)
    session_id = None
    if result.status == "needs_teacher" and result.continuation:
        session_id = sessions.save(result.continuation, role)
    log.info("teacher agent: role=%s status=%s steps=%d model=%s emergency=%s continued=%s stopped=%s", role,
             result.status, result.steps, result.model, result.emergency_redirect, history is not None, result.stopped)
    return AgentResponse(
        status=result.status, answer=result.answer, question=result.question,
        steps=result.steps, model=result.model, timed_out=result.timed_out,
        emergency_redirect=result.emergency_redirect, session_id=session_id, stopped=result.stopped,
        trace=result.trace,
    )


@router.post("/agent/child", response_model=ChildResponse, dependencies=[Depends(require_role("temi"))])
async def agent_child(req: ChildRequest, request: Request) -> ChildResponse:
    st = request.app.state
    agent = ChildAgent(
        llm=st.child_llm,
        registry=st.registry,
        # 이 아이와 이야기 중인 temi에만, 아이 모드 제한(start_game만)으로
        ctx=ToolContext(executor=_bind(st.executor, req.device_id, CHILD), data=st.data, mode=CHILD,
                        services=st.services),
        rules=st.safety_rules,
        repo=st.services["repo"],
        notifier=st.services["notifier"],
        memory=st.child_memory,
        deadline_s=st.settings.child_deadline_s,
    )
    r = await agent.handle(req.text, req.device_id)
    return ChildResponse(reply=r.reply, alert_created=r.alert_created, alert_level=r.alert_level,
                         alert_id=r.alert_id, game_started=r.game_started, fallback_reason=r.fallback_reason,
                         model=r.model, latency_ms=r.latency_ms)


@router.get("/health", response_model=HealthResponse)
async def health(request: Request, check_llm: bool = False) -> HealthResponse:
    st = request.app.state
    models: dict[str, ModelInfo] = {}
    for mode, cfg, client in (("teacher", st.settings.teacher_llm, st.teacher_llm),
                              ("child", st.settings.child_llm, st.child_llm)):
        reachable = None
        if check_llm and hasattr(client, "ping"):
            reachable = (await client.ping()).get("ok", False)
        models[mode] = ModelInfo(model=cfg.model, host=cfg.host, tool_mode=cfg.tool_mode,
                                 reasoning_effort=cfg.reasoning_effort, reachable=reachable)
    hub = st.temi_hub
    connected = [d["device_id"] for d in hub.connected_devices()]
    missing = {}
    for dev in connected:
        m = hub.locations_missing(dev)
        missing[dev] = None if m is None else [{"name": p.name, "temi": p.temi} for p in m]
    return HealthResponse(status="ok", executor=st.executor.name, models=models, temi_connected=connected,
                          locations_missing=missing)


def _bind(executor, device_id: str | None, mode: str, run=None):
    """요청마다 대상 temi·모드·정지 번호를 정한다 (ControlExecutor). 가짜 실행기 등 bind가 없으면 그대로."""
    return executor.bind(device_id, mode, run) if hasattr(executor, "bind") else executor

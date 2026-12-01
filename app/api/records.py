"""이벤트(rule_engine), 승인·알림·보고서(teacher_app) API."""

from __future__ import annotations

import asyncio
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status

from app.control import AckTimeout, TemiNotConnected
from app.services import ApprovalError

from .auth import require_role
from .schemas import (AckIn, AlertOut, ApprovalOut, ApproveIn, EventIn, EventOut, RejectIn, ReportOut,
                      RobotJobOut, RobotStopIn, RobotStopOut, RobotStopResult, TemiDeviceOut)

router = APIRouter()
teacher_only = [Depends(require_role("teacher_app"))]
# temi 화면의 '선생님 AI'(temi_teacher)도 쓸 수 있는 것: 정지, 로봇 작업 조회
teacher_or_temi = [Depends(require_role("teacher_app", "temi_teacher"))]


# ------------------------------------------------------------------ events
@router.post("/events", response_model=EventOut, status_code=201,
             dependencies=[Depends(require_role("rule_engine"))])
async def post_event(ev: EventIn, request: Request, response: Response) -> EventOut:
    out = request.app.state.services["incidents"].record_event(ev.to_row())
    if out["duplicate"]:
        response.status_code = status.HTTP_200_OK
    return EventOut(**out)


# ------------------------------------------------------------------ approvals
@router.get("/approvals", response_model=list[ApprovalOut], dependencies=teacher_only)
async def list_approvals(request: Request,
                         status_: Literal["pending", "approved", "sent", "send_failed", "rejected", "all"] = Query(
                             "pending", alias="status")) -> list[ApprovalOut]:
    repo = request.app.state.services["repo"]
    return [ApprovalOut(**a) for a in repo.list_approvals(None if status_ == "all" else status_)]


def _approval_error(e: ApprovalError) -> HTTPException:
    return HTTPException(e.status_code, e.message)


@router.post("/approvals/{approval_id}/approve", response_model=ApprovalOut, dependencies=teacher_only)
async def approve(approval_id: int, request: Request, body: ApproveIn | None = None) -> ApprovalOut:
    body = body or ApproveIn()
    try:
        a = await request.app.state.services["approvals"].approve(
            approval_id, child=body.child, text=body.text, decided_by=body.decided_by)
    except ApprovalError as e:
        raise _approval_error(e) from e
    return ApprovalOut(**a)


@router.post("/approvals/{approval_id}/reject", response_model=ApprovalOut, dependencies=teacher_only)
async def reject(approval_id: int, body: RejectIn, request: Request) -> ApprovalOut:
    try:
        a = request.app.state.services["approvals"].reject(approval_id, body.reason, decided_by=body.decided_by)
    except ApprovalError as e:
        raise _approval_error(e) from e
    return ApprovalOut(**a)


# ------------------------------------------------------------------ alerts (아이 대화에서 생긴 교사 알림)
@router.get("/alerts", response_model=list[AlertOut], dependencies=teacher_only)
async def list_alerts(request: Request, level: Literal["urgent", "normal"] | None = None,
                      unacked_only: bool = False) -> list[AlertOut]:
    repo = request.app.state.services["repo"]
    return [AlertOut(**a) for a in repo.list_alerts(level=level, unacked_only=unacked_only)]


@router.post("/alerts/{alert_id}/ack", response_model=AlertOut, dependencies=teacher_only)
async def ack_alert(alert_id: int, request: Request, body: AckIn | None = None) -> AlertOut:
    a = request.app.state.services["repo"].ack_alert(alert_id, (body or AckIn()).by)
    if a is None:
        raise HTTPException(404, f"알림 {alert_id}이(가) 없습니다")
    return AlertOut(**a)


# ------------------------------------------------------------------ reports
@router.get("/reports", response_model=list[ReportOut], dependencies=teacher_only)
async def list_reports(request: Request, incident_id: str | None = None) -> list[ReportOut]:
    return [ReportOut(**r) for r in request.app.state.services["repo"].list_reports(incident_id)]


@router.get("/reports/{report_id}", response_model=ReportOut, dependencies=teacher_only)
async def get_report(report_id: int, request: Request) -> ReportOut:
    r = request.app.state.services["repo"].get_report(report_id)
    if r is None:
        raise HTTPException(404, f"보고서 {report_id}이(가) 없습니다")
    return ReportOut(**r)


# ------------------------------------------------------------------ robot jobs (서버 → temi 명령 기록)
@router.get("/robot/jobs", response_model=list[RobotJobOut], dependencies=teacher_or_temi)
async def list_robot_jobs(request: Request, status_: str | None = Query(None, alias="status"),
                          device_id: str | None = None, limit: int = Query(50, ge=1, le=500)) -> list[RobotJobOut]:
    repo = request.app.state.services["repo"]
    return [RobotJobOut(**j) for j in repo.list_jobs(status=status_, device_id=device_id, limit=limit)]


@router.get("/robot/jobs/{job_id}", response_model=RobotJobOut, dependencies=teacher_or_temi)
async def get_robot_job(job_id: str, request: Request) -> RobotJobOut:
    j = request.app.state.services["repo"].get_job(job_id)
    if j is None:
        raise HTTPException(404, f"작업 {job_id}이(가) 없습니다")
    return RobotJobOut(**j)


@router.get("/robot/devices", response_model=list[TemiDeviceOut], dependencies=teacher_only)
async def list_temi_devices(request: Request) -> list[TemiDeviceOut]:
    return [TemiDeviceOut(**d) for d in request.app.state.temi_hub.connected_devices()]


@router.post("/robot/stop", response_model=RobotStopOut)
async def robot_stop(request: Request, body: RobotStopIn | None = None,
                     role: str | None = Depends(require_role("teacher_app", "temi_teacher"))) -> RobotStopOut:
    """교사 앱·temi '선생님 AI' 정지 버튼. LLM을 거치지 않고 바로 stop 명령을 보낸다 (실행기 mock/control과 상관없이).

    device_id가 없으면 연결된 모든 temi에. 대상 temi가 연결돼 있지 않으면 409.
    """
    hub = request.app.state.temi_hub
    connected = [d["device_id"] for d in hub.connected_devices()]
    target = (body or RobotStopIn()).device_id
    # 정지 번호를 먼저 올린다: 진행 중인 교사 에이전트 실행을 취소하고, 그 뒤 명령은 보내지 않게 (temi가 끊겨 있어도)
    hub.stop_requested(target)
    if target:
        if target not in connected:
            raise HTTPException(409, f"temi '{target}'가 서버에 연결되어 있지 않아 정지 명령을 보낼 수 없습니다. "
                                     "temi 화면에서 직접 멈춰 주세요.")
        devices = [target]
    else:
        if not connected:
            raise HTTPException(409, "서버에 연결된 temi가 없어 정지 명령을 보낼 수 없습니다. temi 화면에서 직접 멈춰 주세요.")
        devices = connected

    async def stop_one(device_id: str) -> RobotStopResult:
        try:
            job = await hub.send_command(device_id, "stop", {}, source_mode=role or "teacher_app")
            return RobotStopResult(device_id=device_id, ok=True, job_id=job["id"], status=job["status"])
        except AckTimeout as e:
            return RobotStopResult(device_id=device_id, ok=False, status="ack_timeout", error=str(e))
        except TemiNotConnected as e:
            return RobotStopResult(device_id=device_id, ok=False, status="disconnected", error=str(e))

    results = await asyncio.gather(*(stop_one(d) for d in devices))  # 여러 대면 동시에
    return RobotStopOut(all_acked=all(r.ok for r in results), results=list(results))

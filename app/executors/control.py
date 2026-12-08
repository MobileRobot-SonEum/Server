"""temi 앱과 WebSocket(/ws/temi)으로 연결된 실제 실행기.

- 명령을 보내고 temi의 ack까지만 기다린다(기본 5초). 도구 결과는 "started + job_id".
  완료·실패는 temi가 나중에 result로 보내고 robot_jobs에 기록된다(GET /robot/jobs).
  그래서 에이전트의 지시 처리 시간(AGENT_DEADLINE_S)은 로봇 동작 완료를 기다리지 않는다.
- temi가 연결돼 있지 않으면 즉시 실패하고, 에이전트는 교사에게 알린다(ask_teacher).
- 아이 모드에서 온 명령은 여기서 한 번 더 막는다: start_game만 통과.
- go_to: 한국어 장소 이름을 장소 대응표로 temi 저장 이름으로 바꿔 보낸다. temi가 hello로 알려 준 목록에
  그 이름이 없으면 보내지 않고 교사에게 묻는다.
- 정지 번호: 에이전트 실행(run)이 시작된 뒤 정지가 있었으면 명령을 보내지 않는다(stopped).
  교사 도구 stop은 정지 번호를 올리고 다른 교사 에이전트 실행을 취소한다(자기 자신은 이어서 진행).
규격: docs/control_protocol.md
"""

from __future__ import annotations

from app.control import AckTimeout, TemiAmbiguous, TemiHub, TemiNotConnected
from app.control.hub import AgentRun
from app.data import Place

from .base import ExecResult

NOT_CONNECTED_Q = "temi가 서버에 연결되어 있지 않아요. temi 앱이 켜져 있고 와이파이에 연결돼 있는지 확인해 주세요. 연결된 뒤 다시 지시해 주시겠어요?"
CHILD_ALLOWED_ACTIONS = ("start_game",)
STOPPED_ERROR = "선생님이 정지해서 명령을 보내지 않았습니다"


class ControlExecutor:
    name = "control"

    def __init__(self, hub: TemiHub, places: list[Place] | list[str], device_id: str | None = None,
                 mode: str = "teacher", run: AgentRun | None = None):
        self.hub = hub
        self.places = [p if isinstance(p, Place) else Place(p, p) for p in places]
        self.locations = [p.name for p in self.places]  # 한국어 이름만 (LLM에 보임)
        self._by_name = {p.name: p for p in self.places}
        self.device_id = device_id
        self.mode = mode
        self.run = run

    def bind(self, device_id: str | None, mode: str, run: AgentRun | None = None) -> "ControlExecutor":
        """요청마다 대상 temi·모드·에이전트 실행(정지 번호)을 정한 실행기."""
        return ControlExecutor(self.hub, self.places, device_id, mode, run)

    async def _run(self, action: str, args: dict) -> ExecResult:
        if self.mode == "child" and action not in CHILD_ALLOWED_ACTIONS:
            return ExecResult(ok=False, error=f"아이 모드에서는 {action} 명령을 보낼 수 없습니다 (start_game만 허용)")
        try:
            device = self.hub.resolve_device(self.device_id)
        except TemiNotConnected as e:
            return ExecResult(ok=False, error=f"temi 연결 안 됨: {e}", ask_teacher=NOT_CONNECTED_Q)
        except TemiAmbiguous as e:
            return ExecResult(ok=False, error=str(e), ask_teacher=f"{e}. 어느 temi에 시킬까요?")
        if self.run is not None:
            if action == "stop":
                # 교사 도구 stop: 정지 번호를 올리고 다른 교사 에이전트 실행을 취소 (이 실행은 이어서 진행)
                self.hub.stop_requested(device, by=self.run)
            elif self.run.stopped or self.hub.stopped_since(self.run, device):
                return ExecResult(ok=False, error=STOPPED_ERROR, stopped=True)
        if action == "go_to":
            place = self._by_name.get(str(args.get("location", "")).strip())
            if place is None:
                return ExecResult(ok=False, error=f"장소 대응표에 없는 장소입니다: {args.get('location')}",
                                  ask_teacher=f"'{args.get('location')}'은(는) 장소 목록에 없어요. 어디로 갈까요?")
            missing = self.hub.locations_missing(device)
            if missing is not None and place in missing:
                return ExecResult(
                    ok=False, error=f"temi에 '{place.name}' 위치가 저장돼 있지 않아 이동하지 않았습니다",
                    ask_teacher=f"temi에 '{place.name}' 위치가 저장돼 있지 않아요(temi 저장 이름 '{place.temi}'). "
                                "temi에서 그 이름으로 위치를 저장하거나 다른 장소를 알려 주세요.")
            args = {"location": place.temi}
        if action == "start_delivery" and args.get("tables"):
            saved = self.hub.saved_locations(device)
            if saved is not None:
                missing = [t["name"] for t in args["tables"] if t["location"].strip().lower() not in saved]
                if missing:
                    return ExecResult(
                        ok=False, error=f"temi에 저장되지 않은 식탁: {', '.join(missing)}",
                        ask_teacher=f"temi에 {', '.join(missing)} 위치가 저장돼 있지 않아요. "
                                    "temi에 식탁 위치를 저장했는지 확인하거나 다른 식탁을 알려 주세요.")
        try:
            job = await self.hub.send_command(device, action, args, source_mode=self.mode)
        except TemiNotConnected as e:
            return ExecResult(ok=False, error=f"temi 연결 안 됨: {e}", ask_teacher=NOT_CONNECTED_Q)
        except AckTimeout as e:
            return ExecResult(ok=False, error=str(e),
                              ask_teacher="temi가 명령에 응답하지 않아요. temi 화면 상태를 확인한 뒤 다시 지시해 주시겠어요?")
        return ExecResult(ok=True, detail={
            "status": "started", "job_id": job["id"], "device_id": device, "action": action,
            "note": "temi가 명령을 받아 시작했습니다. 완료 여부는 아직 모릅니다(작업 기록에서 확인).",
        })

    async def get_locations(self) -> ExecResult:
        return ExecResult(ok=True, detail={"locations": self.locations})

    async def go_to(self, location: str) -> ExecResult:
        return await self._run("go_to", {"location": location})

    async def speak(self, text: str) -> ExecResult:
        return await self._run("speak", {"text": text})

    async def start_delivery(self, kind: str, targets: list[str], count: int | None = None,
                             tables: list[dict] | None = None) -> ExecResult:
        """temi에 배식 확인 창을 띄운다. tables는 [{name(한국어), location(temi 저장 이름), count}]"""
        args: dict = {"kind": kind}
        if targets:
            args["targets"] = targets
        if count is not None:
            args["count"] = count
        if tables:
            args["tables"] = [{"name": t["name"], "location": t["location"], "count": t["count"]} for t in tables]
        return await self._run("start_delivery", args)

    async def start_game(self, name: str) -> ExecResult:
        return await self._run("start_game", {"name": name})

    async def stop(self) -> ExecResult:
        return await self._run("stop", {})

    async def aclose(self) -> None:
        return None

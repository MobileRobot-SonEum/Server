"""temi 동작 도구: go_to, speak, get_locations, start_delivery, start_game."""

from __future__ import annotations

from app.agent.registry import CHILD, TEACHER, Tool, ToolContext, ToolRegistry, ToolResult
from app.data import StaticData, similar, table_from_speech
from app.executors import ExecResult

TEACHER_ONLY = frozenset({TEACHER})
BOTH = frozenset({TEACHER, CHILD})


def _from_exec(r: ExecResult) -> ToolResult:
    return ToolResult(ok=r.ok, data=r.detail if r.ok else None, error=r.error, retryable=r.retryable,
                      ask_teacher=r.ask_teacher, stopped=r.stopped)


async def _get_locations(args: dict, ctx: ToolContext) -> ToolResult:
    res = _from_exec(await ctx.executor.get_locations())
    if res.ok and isinstance(res.data, dict):
        # 설명만 덧붙인다. temi 저장 이름은 LLM에 보이지 않는다
        desc = {p.name: p.desc for p in ctx.data.places if p.desc}
        if desc:
            res.data = {**res.data, "descriptions": desc}
    return res


async def _go_to(args: dict, ctx: ToolContext) -> ToolResult:
    loc = args["location"].strip()
    place = ctx.data.place(loc)  # 장소 대응표 기준 (한국어 이름, 또는 설명이 정확히 같은 장소)
    if place is None:
        # 실행기 종류와 상관없이 목록 밖 장소로는 움직이지 않는다
        sug = similar(loc, ctx.data.locations)
        hint = f" 혹시 {', '.join(sug)}인가요?" if sug else ""
        return ToolResult(
            ok=False,
            error=f"목록에 없는 장소입니다: {loc}. 이동하지 않았습니다.",
            data={"locations": ctx.data.locations, "suggestions": sug},
            ask_teacher=f"'{loc}'은(는) 저장된 장소 목록에 없어요.{hint} 저장된 장소: {', '.join(ctx.data.locations)}. 어디로 갈까요?",
        )
    # 실행기에는 한국어 이름을 넘긴다. temi 저장 이름으로 바꾸는 것은 ControlExecutor가 보낼 때 한다
    return _from_exec(await ctx.executor.go_to(place.name))


async def _speak(args: dict, ctx: ToolContext) -> ToolResult:
    return _from_exec(await ctx.executor.speak(args["text"].strip()))


async def _stop(args: dict, ctx: ToolContext) -> ToolResult:
    return _from_exec(await ctx.executor.stop())


async def _start_game(args: dict, ctx: ToolContext) -> ToolResult:
    name = args["name"].strip()
    if name not in ctx.data.games:
        sug = similar(name, ctx.data.games)
        hint = f" 혹시 {', '.join(sug)}인가요?" if sug else ""
        return ToolResult(
            ok=False,
            error=f"목록에 없는 게임입니다: {name}. 시작하지 않았습니다. 할 수 있는 게임: {', '.join(ctx.data.games)}",
            data={"games": ctx.data.games, "suggestions": sug},
            ask_teacher=f"'{name}'은(는) 게임 목록에 없어요.{hint} 할 수 있는 게임: {', '.join(ctx.data.games)}. 어떤 걸 시작할까요?",
        )
    return _from_exec(await ctx.executor.start_game(name))


MAX_PER_DELIVERY = 30
WAIT_CONFIRM_NOTE = "temi 화면에 배식 확인 창을 띄웠습니다. 선생님이 temi 화면에서 '시작'을 눌러야 출발합니다."


async def _start_delivery(args: dict, ctx: ToolContext) -> ToolResult:
    """배식: 종류 + 인원(count 총 인원 / tables 식탁별 / targets 반·아이 명단). temi는 확인 창을 띄우고 선생님이 시작한다."""
    kind = args["kind"]
    targets = [t.strip() for t in args.get("targets") or [] if isinstance(t, str) and t.strip()]
    count = args.get("count")
    raw_tables = args.get("tables") or []

    # 대상(반·아이)은 알레르기 확인용. 확인되지 않은 대상이 있으면 시작하지 않는다.
    children: list[dict] = []
    unknown: list[str] = []
    for t in targets:
        if (c := ctx.data.find_child(t)):
            children.append(c)
        elif (in_class := ctx.data.children_in_class(t)):
            children.extend(in_class)
        else:
            unknown.append(t)
    if unknown:
        return ToolResult(ok=False, error=f"확인되지 않은 배부 대상: {', '.join(unknown)} (아이 이름이나 반 이름을 쓰세요)")

    if count == 0:
        count = None  # LLM이 인원을 모를 때 0을 넣기도 한다 → 인원 없음으로 보고 되묻는다
    if count is not None and not 1 <= count <= MAX_PER_DELIVERY:
        return ToolResult(ok=False, error=f"count는 1~{MAX_PER_DELIVERY}명이어야 합니다: {count}")
    tables: list[dict] = []
    seen: set[str] = set()
    for t in raw_tables:
        name = str(t.get("name", "")).strip()
        n = t.get("count")
        if not 1 <= n <= MAX_PER_DELIVERY:
            return ToolResult(ok=False, error=f"식탁 '{name}'의 인원은 1~{MAX_PER_DELIVERY}명이어야 합니다: {n}")
        place = ctx.data.place(name)  # 장소 대응표(별칭 포함)에 있으면 temi 저장 이름으로
        if place is None:
            fixed, unclear = table_from_speech(name)  # 음성 인식: "식탁 일"·"1번 식탁" → 식탁1
            if unclear:
                q = f"'{name}'이(가) 몇 번 식탁인지 모르겠어요. 식탁 번호와 인원을 다시 알려 주세요. (예: 1번 식탁에 2명)"
                return ToolResult(ok=False, error=f"식탁 번호를 알 수 없습니다: {name}", ask_teacher=q)
            if fixed:
                name = fixed
                place = ctx.data.place(name)
        label, temi_name = (place.name, place.temi) if place else (name, name)
        if temi_name.lower() in seen:
            return ToolResult(ok=False, error=f"같은 식탁이 두 번 있습니다: {label}",
                              ask_teacher=f"'{label}'이(가) 두 번 나왔어요. 식탁별 인원을 다시 알려 주세요.")
        seen.add(temi_name.lower())
        tables.append({"name": label, "location": temi_name, "count": n})

    if tables and count is not None and sum(t["count"] for t in tables) != count:
        total = sum(t["count"] for t in tables)
        q = f"총 {count}명이라고 하셨는데 식탁별 인원을 더하면 {total}명이에요. 어느 쪽으로 할까요?"
        return ToolResult(ok=False, error=q, ask_teacher=q)
    from_roster = False
    if count is None and not tables:
        if children:
            count, from_roster = len(children), True  # 반·아이 이름만 있으면 명단 인원
        else:
            q = "몇 명에게 나눠 줄까요? 총 인원이나 식탁별 인원을 알려 주세요."
            return ToolResult(ok=False, error="인원(count 또는 tables)이 없습니다", ask_teacher=q)

    r = await ctx.executor.start_delivery(kind, targets, count=count, tables=tables or None)
    if not r.ok:
        return _from_exec(r)
    data = dict(r.detail)
    data["note"] = WAIT_CONFIRM_NOTE
    data["count"] = sum(t["count"] for t in tables) if tables else count
    if from_roster:
        data["count_from"] = "반 명단"
    if tables:
        data["tables"] = [{"name": t["name"], "count": t["count"]} for t in tables]  # temi 이름은 LLM에 보이지 않음
    if children:
        data["children"] = [c["name"] for c in children]
        data["allergy_notes"] = [  # 배부 전에 교사가 확인해야 할 알레르기
            {"name": c["name"], "allergies": c["allergies"]} for c in children if c.get("allergies")]
    return ToolResult(ok=True, data=data)


def register_robot_tools(reg: ToolRegistry, data: StaticData) -> None:
    reg.register(Tool(
        name="get_locations",
        description="temi에 저장된 위치 목록과 현재 위치를 조회한다.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        allowed_modes=TEACHER_ONLY,
        handler=_get_locations,
    ))
    reg.register(Tool(
        name="go_to",
        description="temi를 저장된 위치로 이동시킨다. 위치 이름은 저장된 위치 목록과 정확히 같아야 하며, 목록에 없으면 이동하지 않는다.",
        input_schema={
            "type": "object",
            "properties": {"location": {"type": "string", "minLength": 1, "description": "저장된 위치 이름"}},
            "required": ["location"],
            "additionalProperties": False,
        },
        allowed_modes=TEACHER_ONLY,
        handler=_go_to,
    ))
    reg.register(Tool(
        name="speak",
        description="temi가 현재 위치에서 문장을 소리 내어 말한다. 아이들이 듣기 쉬운 짧은 문장으로 쓴다.",
        input_schema={
            "type": "object",
            "properties": {"text": {"type": "string", "minLength": 1, "description": "말할 문장"}},
            "required": ["text"],
            "additionalProperties": False,
        },
        allowed_modes=TEACHER_ONLY,
        handler=_speak,
    ))
    reg.register(Tool(
        name="start_delivery",
        description=("식판(meal) 또는 간식(snack) 배식을 준비한다. temi가 식탁을 순서대로 돈다. "
                     "인원은 count(총 인원) 또는 tables(식탁별 인원) 중 하나로 넣는다. targets(반·아이 이름)는 알레르기 확인용이며 "
                     "인원이 없으면 명단 인원으로 채운다. temi 화면에 확인 창이 뜨고 선생님이 '시작'을 눌러야 출발한다. "
                     "결과의 allergy_notes를 교사에게 꼭 알린다."),
        input_schema={
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["meal", "snack"], "description": "meal=식판, snack=간식"},
                "count": {"type": "integer", "description": "총 인원 (1~30). 예: '총 5명' → 5"},
                "tables": {
                    "type": "array", "minItems": 1,
                    "description": "식탁별 인원. 예: '식탁1에 3명, 식탁2에 2명' → [{name: 식탁1, count: 3}, {name: 식탁2, count: 2}]",
                    "items": {
                        "type": "object",
                        "properties": {"name": {"type": "string", "minLength": 1, "description": "식탁(장소) 이름"},
                                       "count": {"type": "integer", "description": "그 식탁 인원 (1~30)"}},
                        "required": ["name", "count"],
                        "additionalProperties": False,
                    },
                },
                "targets": {"type": "array", "items": {"type": "string"}, "minItems": 1,
                            "description": "반 이름 또는 아이 이름 (알레르기 확인용, 선택)"},
            },
            "required": ["kind"],
            "additionalProperties": False,
        },
        allowed_modes=TEACHER_ONLY,
        handler=_start_delivery,
    ))
    reg.register(Tool(
        name="stop",
        description="temi가 하던 동작(이동, 배부, 게임, 말하기)을 멈춘다.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        allowed_modes=TEACHER_ONLY,
        handler=_stop,
    ))
    reg.register(Tool(
        name="start_game",
        description=f"정해진 게임 중 하나를 시작한다. 게임 목록: {', '.join(data.games)}. 목록에 없는 게임은 시작되지 않는다.",
        input_schema={
            "type": "object",
            "properties": {"name": {"type": "string", "minLength": 1, "description": "게임 목록의 이름 그대로"}},
            "required": ["name"],
            "additionalProperties": False,
        },
        allowed_modes=BOTH,
        handler=_start_game,
    ))

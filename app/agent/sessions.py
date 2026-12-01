"""교사 지시 이어 가기: needs_teacher(되묻기) 뒤 교사의 답을 받아 같은 대화로 계속한다.

- 대화(LLM 메시지 목록)는 프로세스 메모리에만 둔다. DB·로그·파일에 쓰지 않고, 서버가 재시작하면 사라진다.
- TTL(기본 10분) 동안 답이 없으면 지운다. 한 번 이어 가면(take) 그 session_id는 없어지고,
  다시 needs_teacher가 되면 새 session_id를 준다 (같은 답이 두 번 들어와도 한 번만 실행).
- session_id는 만든 역할(teacher_app / temi_teacher)만 이어 갈 수 있다.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable

from app.llm import Message


@dataclass
class _Entry:
    messages: list[Message]
    owner: str | None
    expires_at: float


class TeacherSessions:
    def __init__(self, ttl_s: float = 600.0, max_sessions: int = 50,
                 clock: Callable[[], float] = time.monotonic):
        self.ttl_s = ttl_s
        self.max_sessions = max(1, max_sessions)
        self._clock = clock
        self._items: OrderedDict[str, _Entry] = OrderedDict()
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return self.ttl_s > 0

    def _purge(self, now: float) -> None:
        for sid in [k for k, e in self._items.items() if e.expires_at <= now]:
            del self._items[sid]

    def save(self, messages: list[Message], owner: str | None) -> str | None:
        """대화를 보관하고 session_id를 돌려준다. 꺼져 있으면 None."""
        if not self.enabled:
            return None
        sid = uuid.uuid4().hex
        with self._lock:
            now = self._clock()
            self._purge(now)
            self._items[sid] = _Entry(list(messages), owner, now + self.ttl_s)
            while len(self._items) > self.max_sessions:
                self._items.popitem(last=False)  # 가장 오래된 것
        return sid

    def take(self, session_id: str, owner: str | None) -> list[Message] | None:
        """보관한 대화를 꺼낸다(꺼내면 지워짐). 없거나 만료됐거나 다른 역할이 만든 것이면 None."""
        with self._lock:
            self._purge(self._clock())
            e = self._items.get(session_id)
            if e is None or e.owner != owner:
                return None
            del self._items[session_id]
            return e.messages

    def __len__(self) -> int:
        with self._lock:
            self._purge(self._clock())
            return len(self._items)

"""정적 데이터(아이 정보, 위치, 게임) 로더."""

from __future__ import annotations

import difflib
import json
from dataclasses import dataclass, field
from pathlib import Path

DATA_DIR = Path(__file__).parent


def _load(name: str) -> dict:
    return json.loads((DATA_DIR / name).read_text(encoding="utf-8"))


@dataclass(frozen=True)
class Place:
    """장소 대응표 한 줄 (locations.json). name은 LLM·도구·교사에게, temi는 temi에 보낼 때만 쓴다."""

    name: str
    temi: str
    desc: str = ""
    # 음성 인식이 자주 잘못 적는 말 (예: 교사실 ← "조사실"). 정확히 같으면 이 장소로 본다
    aliases: tuple[str, ...] = ()


def parse_places(raw: list) -> list[Place]:
    """locations.json의 locations. 문자열만 있으면 한국어 이름 = temi 이름으로 본다."""
    out: list[Place] = []
    seen_names: set[str] = set()
    seen_temi: set[str] = set()
    for item in raw:
        if isinstance(item, str):
            p = Place(item.strip(), item.strip())
        else:
            name = str(item["name"]).strip()
            aliases = tuple(a for a in (str(x).strip() for x in item.get("aliases") or []) if a)
            p = Place(name, str(item.get("temi") or name).strip(), str(item.get("desc") or "").strip(), aliases)
        if not p.name or not p.temi:
            raise ValueError(f"locations.json: 이름이 빈 장소가 있습니다: {item!r}")
        if p.name in seen_names or p.temi.lower() in seen_temi:
            raise ValueError(f"locations.json: 이름이 겹칩니다: {p.name} / {p.temi}")
        for a in p.aliases:
            if a in seen_names:
                raise ValueError(f"locations.json: 별칭 '{a}'이(가) 다른 장소 이름·별칭과 겹칩니다")
            seen_names.add(a)
        seen_names.add(p.name)
        seen_temi.add(p.temi.lower())
        out.append(p)
    return out


@dataclass
class StaticData:
    children: list[dict] = field(default_factory=list)
    locations: list[str] = field(default_factory=list)  # 한국어 장소 이름 (LLM·도구용)
    games: list[str] = field(default_factory=list)
    places: list[Place] = field(default_factory=list)  # 장소 대응표 (비면 locations 이름 그대로)

    def __post_init__(self) -> None:
        if not self.places:
            self.places = [Place(n, n) for n in self.locations]
        elif not self.locations:
            self.locations = [p.name for p in self.places]

    @classmethod
    def load(cls) -> "StaticData":
        places = parse_places(_load("locations.json")["locations"])
        return cls(
            children=_load("children.json")["children"],
            locations=[p.name for p in places],
            games=_load("games.json")["games"],
            places=places,
        )

    def place(self, name: str) -> Place | None:
        """한국어 이름 → 별칭(음성 인식 오인식) → 설명(desc)이 정확히 같은 장소 순으로 찾는다."""
        name = name.strip()
        for p in self.places:
            if p.name == name:
                return p
        for p in self.places:
            if name in p.aliases:
                return p
        for p in self.places:
            if p.desc and p.desc == name:
                return p
        return None

    def temi_name(self, name: str) -> str | None:
        p = self.place(name)
        return p.temi if p else None

    def place_hints(self) -> str:
        """프롬프트용 장소 설명: '놀이방=블록 코너, …' (설명이 있는 것만)"""
        return ", ".join(f"{p.name}={p.desc}" for p in self.places if p.desc)

    def find_child(self, name: str) -> dict | None:
        """정확히 같은 이름, 없으면 부를 때 붙는 '이'를 뗀 이름(다솜이 → 다솜)으로 찾는다."""
        name = name.strip()
        for candidate in _name_variants(name):
            for c in self.children:
                if c["name"] == candidate:
                    return c
        return None

    def similar_names(self, name: str, n: int = 3) -> list[str]:
        """아이·반 이름 중 비슷한 후보."""
        pool = [c["name"] for c in self.children] + sorted({c["class"] for c in self.children})
        out: list[str] = []
        for v in _name_variants(name.strip()):
            for m in difflib.get_close_matches(v, pool, n=n, cutoff=0.5):
                if m not in out:
                    out.append(m)
        return out[:n]

    def children_in_class(self, class_name: str) -> list[dict]:
        return [c for c in self.children if c["class"] == class_name.strip()]


def _name_variants(name: str) -> list[str]:
    variants = [name]
    # 부를 때 붙는 말: 다솜이, 다솜이네, 다솜이가 ...
    for suffix in ("이네", "이가", "이는", "이도", "이랑", "이"):
        if name.endswith(suffix) and len(name) - len(suffix) >= 1:
            variants.append(name[: -len(suffix)])
    return variants


def similar(value: str, options: list[str], n: int = 3) -> list[str]:
    return difflib.get_close_matches(value.strip(), options, n=n, cutoff=0.4)


# ---------------------------------------------------------------- 식탁 번호 (음성 인식 보정)
# temi 음성 인식(Google)은 "식탁 일/이"를 "식탁 위", "식탁의"처럼 적기도 한다. temi에는 "식탁1"처럼 저장한다.
_TABLE_WORD = "식탁"
_NUM_WORDS = {
    "일": 1, "이": 2, "삼": 3, "사": 4, "오": 5, "육": 6, "칠": 7, "팔": 8, "구": 9, "십": 10,
    "하나": 1, "한": 1, "둘": 2, "두": 2, "셋": 3, "세": 3, "넷": 4, "네": 4, "다섯": 5,
    "여섯": 6, "일곱": 7, "여덟": 8, "아홉": 9, "열": 10,
    "첫": 1, "첫째": 1, "둘째": 2, "셋째": 3, "넷째": 4, "다섯째": 5,
}
_ORDINAL_SUFFIXES = ("번째", "째", "번")


def _table_number(word: str) -> int | None:
    for suf in _ORDINAL_SUFFIXES:
        if word.endswith(suf) and len(word) > len(suf):
            word = word[: -len(suf)]
            break
    if word.isdigit():
        return int(word)
    return _NUM_WORDS.get(word)


def table_from_speech(name: str) -> tuple[str | None, bool]:
    """식탁 이름을 temi 저장 이름("식탁N")으로 맞춘다.

    반환 (이름, 모호함):
      - ("식탁3", False): "식탁 삼", "3번 식탁", "식탁 3번", "세 번째 식탁" 등
      - (None, True)    : "식탁 위", "식탁의"처럼 식탁 + 번호로 읽을 수 없는 한 글자 → 되묻기
      - (None, False)   : 식탁 이야기가 아님 / 이미 "식탁" 그대로 → 손대지 않음
    """
    s = "".join(name.split())
    if _TABLE_WORD not in s or s == _TABLE_WORD:
        return None, False
    rest = s.replace(_TABLE_WORD, "", 1)
    n = _table_number(rest)
    if n is not None and 1 <= n <= 99:
        return f"{_TABLE_WORD}{n}", False
    return None, len(rest) == 1  # "창가 식탁" 같은 이름은 그대로 (temi 저장 목록과 비교)

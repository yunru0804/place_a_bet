"""掃描 pk/games/ 裡每個模組，組出選單與引擎對照表。"""

import importlib
import pkgutil

from pk.base import BaseGame


def _load():
    import pk.games as pkg
    specs = []
    for info in pkgutil.iter_modules(pkg.__path__):
        if info.name.startswith("_"):
            continue
        mod = importlib.import_module(f"pk.games.{info.name}")
        for val in vars(mod).values():
            if not isinstance(val, type):
                continue
            if val.__module__ != mod.__name__:
                continue
            if not getattr(val, "key", None):
                continue
            specs.append(val)
    specs.sort(key=lambda c: (getattr(c, "order", 50), c.key))
    return specs


def game_rule(key: str, setting: int | None = None) -> dict:
    """回傳遊戲的精簡規則（玩什麼、玩幾局、該做什麼、怎樣算贏），會套用該場設定。"""
    c = SPEC_BY_KEY[key]
    if hasattr(c, "rule"):
        return c.rule(setting)
    length = getattr(c, "LENGTH_FMT", "")
    prize = getattr(c, "PRIZE_TEXT", "")
    sep = "· " if length.endswith("）") else " · "
    head = f"{length}{sep}{prize}" if length and prize else length or prize
    return {
        "title": c.title,
        "length": length,
        "prize": prize,
        "head": head,
        "short_length": "",
        "how": getattr(c, "how", ""),
        "win": getattr(c, "win", ""),
    }


def game_describe(key: str, setting: int | None = None) -> str:
    c = SPEC_BY_KEY[key]
    if hasattr(c, "describe"):
        return c.describe(setting)
    r = game_rule(key, setting)
    body = "，".join(p for p in (r["how"], r["win"]) if p)
    return f"{r['head']}。{body}。" if r["head"] and body else body or r["head"]


def game_rules_meta() -> dict[str, dict]:
    """給前端 JS 動態組規則（選角、後台調局數時即時更新）。每次呼叫讀取最新預設值。"""
    out = {}
    for c in SPECS:
        st = getattr(c, "SETTING", None)
        m = {
            "title": c.title,
            "how": getattr(c, "how", ""),
            "win": getattr(c, "win", ""),
            "length_fmt": getattr(c, "LENGTH_FMT", ""),
            "prize": getattr(c, "PRIZE_TEXT", ""),
            "setting_fmt": st["fmt"] if st else "",
            "default": st["default"] if st else None,
        }
        out[c.key] = m
    return out


SPECS = _load()
SPEC_BY_KEY = {c.key: c for c in SPECS}
GAMES = {c.key: c for c in SPECS if getattr(c, "engine", True) and issubclass(c, BaseGame)}
PK_GAMES = {c.key: (c.title, getattr(c, "description", "") or game_describe(c.key)) for c in SPECS
            if not getattr(c, "team", False) and not getattr(c, "solo", False)}
TEAM_GAMES = {c.key: (c.title, getattr(c, "description", "") or game_describe(c.key)) for c in SPECS if getattr(c, "team", False)}
SOLO_GAMES = {c.key: (c.title, getattr(c, "description", "") or game_describe(c.key)) for c in SPECS if getattr(c, "solo", False)}   # 全員賽
GAME_INFO = {**PK_GAMES, **TEAM_GAMES, **SOLO_GAMES}
TAGS = {c.key: getattr(c, "tag", "") for c in SPECS}
HOW = {c.key: c.how for c in SPECS}      # 手機上的一句話玩法；完整規則是 game_rule()
NOBET_GAMES = {**TEAM_GAMES, **SOLO_GAMES}      # 不開放下注的（團體賽、全員賽）
# 可以在開盤時調整關卡數／時間的遊戲：{key: SETTING}
SETTINGS = {c.key: c.SETTING for c in SPECS if getattr(c, "SETTING", None)}


def client_js() -> str:
    parts = []
    for c in SPECS:
        js = getattr(c, "CLIENT_JS", "") or ""
        if js.strip():
            parts.append(js.strip())
    return "\n\n".join(parts)

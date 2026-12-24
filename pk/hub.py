"""WebSocket 廣播與一場進行中的遊戲。"""

import asyncio
import json

import db

from pk.base import BaseGame
from pk.registry import GAMES


class Hub:
    def __init__(self):
        self.clients: dict = {}
        self.game: BaseGame | None = None
        self._task: asyncio.Task | None = None
        self.versus: dict | None = None       # 後台正在選的團體賽隊伍，大螢幕同步顯示

    async def send(self, ws, msg: dict) -> None:
        try:
            await ws.send_text(json.dumps(msg))
        except Exception:
            self.clients.pop(ws, None)

    async def broadcast(self, msg: dict) -> None:
        data = json.dumps(msg)
        for ws in list(self.clients):
            try:
                await ws.send_text(data)
            except Exception:
                self.clients.pop(ws, None)

    async def to_screen(self, msg: dict) -> None:
        """只傳給大螢幕（管理員的連線），不佔玩家手機的流量。"""
        for ws, uid in list(self.clients.items()):
            if uid is None:
                await self.send(ws, msg)

    def handle(self, user_id: int | None, raw: str) -> None:
        g = self.game
        if g is None or (user_id is not None and user_id not in g.sides):
            return
        try:
            data = json.loads(raw)
        except ValueError:
            return
        if isinstance(data, dict) and user_id is None:       # 大螢幕（管理員的連線）
            g.screen(data)
        elif isinstance(data, dict):
            if data.get("a") == "ready":                      # 手機載入好了（開賽前等大家的時候）
                g.loaded.add(user_id)
                return g.mark()
            g.uid = user_id
            # PK：比賽中選手送來的每個操作都算一次動作（團體賽在各遊戲裡自己算有效的）
            # PK 遊戲的階段名稱各不相同（question、go、run、input…），倒數和結束以外都算比賽中
            if not getattr(g, "team", False) and not getattr(g, "solo", False) \
                    and g.phase not in ("countdown", "done"):
                g.count_act(user_id)
            g.handle(g.sides[user_id], data)

    async def start(self, rnd, pick: int | None = None) -> None:
        """pick：主持人指定的玩家（全員賽的出題者），沒指定 = None。"""
        self.game = GAMES[rnd["game"]](rnd, self)
        if pick is not None and hasattr(self.game, "fixed"):
            self.game.fixed = pick if pick in self.game.sides else None
        self._task = asyncio.create_task(self._run(self.game))

    async def _run(self, game: BaseGame) -> None:
        try:
            await game.run()
            if getattr(game, "solo", False):           # 全員賽：依名次發點數
                awards, summary = game.awards()
                ok = await asyncio.to_thread(db.finish_solo, game.round_id, awards)
                await self.broadcast({"type": "end", "round": game.round_id, "result": None, "solo": True,
                                      "summary": summary, "voided": not ok})
                return
            result, sa, sb, summary = game.outcome()
            final = await asyncio.to_thread(db.finish_pk, game.round_id, sa, sb, result)
            await self.broadcast({"type": "end", "round": game.round_id, "result": final,
                                  "summary": summary, "voided": final is None})
        finally:
            if self.game is game:
                self.game = None

    async def stop(self, round_id: int) -> None:
        """主持人在比賽中作廢：停止遊戲，不結算。"""
        if self.game and self.game.round_id == round_id:
            if self._task:
                self._task.cancel()
            self.game = None
            await self.broadcast({"type": "end", "round": round_id, "result": None,
                                  "summary": "本輪已作廢", "voided": True})


hub = Hub()

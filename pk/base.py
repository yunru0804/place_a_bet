"""PK 遊戲共用合約與工具。"""

import asyncio

COUNTDOWN = 3.0


class BaseGame:
    """一種手機小遊戲。子類別放在 pk/games/，會被自動掃描。

    必填 class 屬性：key、title、how、win。
    選填：tag（在考什麼，例如「記憶」，後台、大螢幕、手機都看得到）、LENGTH_FMT（玩幾局／多久，含 {} 時會代入 SETTING）、PRIZE_TEXT（獎勵說明）、
         description（純文字摘要，未填會自動組合）、
         team（團體賽）、engine（False = 只出現在選單、沒有即時引擎，如現場對決）、
         order（選單順序）、CLIENT_JS（擂台前端，寫入 G.<key>）。
    必實作：run()、handle()、public()、outcome()（engine=False 的除外）。
    """

    key = ""
    title = ""
    how = ""
    win = ""
    LENGTH_FMT = ""
    PRIZE_TEXT = ""
    description = ""
    tag = ""
    team = False
    engine = True
    order = 50
    CLIENT_JS = ""
    READY_LIMIT = 30.0      # 開賽前最多等選手的手機幾秒（主持人可以按「不等了」）
    # 主持人開盤時可以調整的一個參數（關卡數或遊玩時間）；None = 不能調。
    # attr：要覆寫的 class 屬性；fmt：顯示在盤名後面的文字，例如「15 秒」。
    # 例：{"attr": "DURATION", "label": "遊玩時間（秒）", "fmt": "{} 秒", "default": 10, "min": 5, "max": 60}
    SETTING: dict | None = None

    @classmethod
    def setting_value(cls, value: int | None = None) -> int | None:
        if not cls.SETTING:
            return None
        return cls.SETTING["default"] if value is None else int(value)

    @classmethod
    def setting_text(cls, value: int | None = None) -> str:
        val = cls.setting_value(value)
        return cls.SETTING["fmt"].format(val) if cls.SETTING and val is not None else ""

    @classmethod
    def length_text(cls, value: int | None = None) -> str:
        val = cls.setting_value(value)
        if cls.LENGTH_FMT:
            return cls.LENGTH_FMT.format(val) if cls.SETTING and val is not None else cls.LENGTH_FMT
        return cls.setting_text(val)

    @classmethod
    def rule(cls, value: int | None = None) -> dict:
        length = cls.length_text(value)
        prize = cls.PRIZE_TEXT
        sep = "· " if length.endswith("）") else " · "
        head = f"{length}{sep}{prize}" if length and prize else length or prize
        return {
            "title": cls.title,
            "length": length,
            "prize": prize,
            "head": head,
            "short_length": cls.setting_text(value),
            "how": cls.how,
            "win": cls.win,
        }

    @classmethod
    def describe(cls, value: int | None = None) -> str:
        r = cls.rule(value)
        body = "，".join(p for p in (r["how"], r["win"]) if p)
        return f"{r['head']}。{body}。" if r["head"] and body else body or r["head"]

    def apply_setting(self, value: int) -> None:
        """把主持人選的值套到這一場（只改這個物件，不影響預設值）。需要連動其他參數的遊戲可以覆寫。"""
        attr = self.SETTING["attr"]
        setattr(self, attr, type(getattr(self, attr))(value))

    def __init__(self, rnd, hub):
        self.hub = hub
        self.round_id = rnd["id"]
        self.sides = {rnd["player_a"]: "A", rnd["player_b"]: "B"}
        self.names = {rnd["player_a"]: rnd["option_a"], rnd["player_b"]: rnd["option_b"]}
        self.uid = None
        self.loaded: set[int] = set()       # 手機載入好、回報過的人
        self.holding = self.skipping = False
        self.phase = "countdown"
        self.phase_end: float | None = None
        self.dirty = False
        self.changed = asyncio.Event()
        self.acts: dict[int, int] = {}      # 每個人做了幾次動作，大螢幕用來讓那個人的角色動
        value = rnd["setting"] if "setting" in rnd.keys() else None
        if self.SETTING and value is not None:
            self.apply_setting(value)

    @staticmethod
    def now() -> float:
        return asyncio.get_running_loop().time()

    def message(self) -> dict:
        now = self.now()
        msg = {
            "type": "state", "round": self.round_id, "game": self.key, "phase": self.phase,
            "ends_in": None if self.phase_end is None else max(0, int((self.phase_end - now) * 1000)),
        }
        msg.update(self.public())
        if self.holding:
            msg["wait"] = self.missing()
        if self.acts:
            msg["acts"] = {str(u): n for u, n in self.acts.items()}
        return msg

    def count_act(self, uid: int) -> None:
        self.acts[uid] = self.acts.get(uid, 0) + 1
        self.mark()

    async def push(self) -> None:
        self.dirty = False
        await self.hub.broadcast(self.message())

    async def set_phase(self, phase: str, duration: float | None = None) -> None:
        self.phase = phase
        self.phase_end = None if duration is None else self.now() + duration
        await self.push()

    def missing(self) -> dict[int, str]:
        """手機還沒準備好的選手：{編號: 名字}。"""
        on = self.loaded & set(self.hub.clients.values())
        return {u: self.names[u] for u in self.sides if u not in on}

    def skip(self) -> None:
        """主持人按「不等了，直接開始」；全員賽是結束目前這個階段。"""
        self.skipping = True
        self.mark()

    async def countdown(self) -> None:
        """先等上場的人手機都載入好，再 3、2、1。網路慢的人才不會一進來就已經開打。"""
        self.holding = True
        await self.set_phase("countdown")
        await self.wait(lambda: self.skipping or not self.missing(), self.READY_LIMIT)
        self.holding = False
        await self.set_phase("countdown", COUNTDOWN)
        await asyncio.sleep(COUNTDOWN)

    def mark(self) -> None:
        """handle() 改了狀態後呼叫：讓 run() 立刻推送並重新檢查條件。"""
        self.dirty = True
        self.changed.set()

    async def wait(self, cond, timeout: float) -> bool:
        """等到 cond() 成立或逾時；期間有變化就推送。"""
        end = self.now() + timeout
        while True:
            self.changed.clear()
            if self.dirty:
                await self.push()
            if cond():
                return True
            remaining = end - self.now()
            if remaining <= 0:
                return False
            try:
                await asyncio.wait_for(self.changed.wait(), min(remaining, 0.5))
            except asyncio.TimeoutError:
                pass

    def host_status(self) -> str:
        """後台顯示的一行進度（後台不放比賽畫面）。"""
        if self.holding:
            return "等手機連線：" + "、".join(self.missing().values())
        return {"countdown": "倒數中", "done": "結算中"}.get(self.phase, "比賽進行中")

    def public(self) -> dict:
        return {}

    def handle(self, side: str, data: dict) -> None:
        pass

    def private(self) -> dict | None:
        """只給大螢幕的資料（大螢幕一連上就送）；沒有就 None。玩家的手機永遠收不到。"""
        return None

    def screen(self, data: dict) -> None:
        """大螢幕送來的訊息（例如影片播完了）。"""

    async def run(self) -> None:
        raise NotImplementedError

    def outcome(self) -> tuple[str | None, int, int, str]:
        raise NotImplementedError


class TeamGame(BaseGame):
    """團體賽：sides 是整隊隊員，不只有兩名選手。"""

    team = True
    PRIZE_TEXT = "勝隊每人 +1000"
    READY_LIMIT = 15.0      # 人多，不為了一支沒開的手機等太久

    def __init__(self, rnd, hub):
        super().__init__(rnd, hub)
        import db
        with db.read() as conn:
            members = {"A": db.team_members(conn, rnd["team_a"]), "B": db.team_members(conn, rnd["team_b"])}
        self.sides = {m["id"]: side for side, ms in members.items() for m in ms}
        self.names = {m["id"]: m["name"] for ms in members.values() for m in ms}
        self.here = set(self.sides)      # 算平均用的人：開打時手機有連上的。沒到的不拖累全隊，晚到的一動就算進來

    @property
    def size(self) -> dict[str, int]:
        return {k: max(1, sum(self.sides[u] == k for u in self.here)) for k in "AB"}

    async def countdown(self) -> None:
        await super().countdown()
        self.here &= set(self.hub.clients.values())

    def count_act(self, uid: int) -> None:
        self.here.add(uid)
        super().count_act(uid)


class SoloGame(BaseGame):
    """全員賽：所有玩家都參加（不分兩邊、不開放下注），結束時依名次直接發點數。
    sides 裡每個人都是 'S'。子類別要實作 awards() → (發放清單 [(uid, 點數, 原因)], 摘要文字)。"""

    solo = True
    FIRST_PRIZE = 1500
    STEP = 100
    MIN_PRIZE = 100
    PRIZE_TEXT = f"第 1 名 +{FIRST_PRIZE}，每名少 {STEP}"
    GRACE = 0.0            # 時間到後再等手機的資料幾秒
    READY_LIMIT = 15.0

    def __init__(self, rnd, hub):
        super().__init__(rnd, hub)
        self.sending: set[asyncio.Task] = set()
        import db
        with db.read() as conn:
            users = db.users(conn)
        self.sides = {u["id"]: "S" for u in users}
        self.names = {u["id"]: u["name"] for u in users}

    def online(self) -> list[int]:
        """目前有連線（開著頁面）的參賽者。"""
        on = {uid for uid in self.hub.clients.values() if uid in self.sides}
        return [u for u in self.sides if u in on]

    async def _stage(self, phase: str, seconds: float, done=lambda: False) -> None:
        self.skipping = False
        await self.set_phase(phase, seconds)
        await self.wait(lambda: self.skipping or done(), seconds + self.GRACE)

    def tell_screen(self, msg: dict) -> None:
        """handle() 裡用：馬上轉給大螢幕，不等 run()。"""
        task = asyncio.create_task(self.hub.to_screen({"round": self.round_id, **msg}))
        self.sending.add(task)
        task.add_done_callback(self.sending.discard)

    def _place(self, scores: dict[int, float]) -> list[dict]:
        """依分數排名次、算點數：同分同名次、同點數。"""
        out, prev, rank = [], None, 0
        for i, (score, u) in enumerate(sorted(((s, u) for u, s in scores.items()), reverse=True), start=1):
            if score != prev:
                rank, prev = i, score
            award = max(self.MIN_PRIZE, self.FIRST_PRIZE - self.STEP * (rank - 1))
            out.append({"uid": u, "name": self.names[u], "score": score, "rank": rank, "award": award})
        return out

    def awards(self) -> tuple[list[tuple[int, int, str]], str]:
        raise NotImplementedError

    def outcome(self):
        return None, 0, 0, ""


def winner(a, b, higher_wins=True):
    if a == b:
        return None
    return ("A" if a > b else "B") if higher_wins else ("A" if a < b else "B")


if __name__ == "__main__":          # python3 -m pk.base：人數不同、有人沒到、有人晚到，算平均的人數對不對
    from types import SimpleNamespace
    t = object.__new__(TeamGame)
    t.sides, t.acts, t.dirty = {**dict.fromkeys(range(5), "A"), **dict.fromkeys(range(5, 9), "B")}, {}, False
    t.here, t.hub, t.mark = set(t.sides), SimpleNamespace(clients=dict(enumerate([0, 1, 2, 3, 3, 5, 6, 7, 8, None]))), lambda: None
    assert t.size == {"A": 5, "B": 4}
    t.set_phase = t.push = lambda *a: asyncio.sleep(0)
    t.names, t.loaded = {u: str(u) for u in t.sides}, {0, 1, 2, 3, 5, 6, 7}
    COUNTDOWN = 0

    async def held(limit, act=lambda: None) -> float:          # 等了幾秒才開始倒數
        t.READY_LIMIT, t.skipping, t.changed, t0 = limit, False, asyncio.Event(), t.now()
        asyncio.get_running_loop().call_later(0.1, act)
        await t.countdown()
        return t.now() - t0
    assert set(t.missing()) == {4, 8}                          # 4 沒連線、8 連上了但還沒載入好
    assert 0.25 < asyncio.run(held(0.3)) < 0.6                 # 有人一直沒好：等到上限就開始
    assert asyncio.run(held(9, t.skip)) < 1                    # 主持人按「不等了」
    t.sides.pop(4)
    assert asyncio.run(held(9, lambda: t.loaded.add(8))) < 1    # 最後一個人好了就開始
    t.sides[4] = "A"
    assert t.size == {"A": 4, "B": 4}
    t.count_act(4)
    assert t.size == {"A": 5, "B": 4}
    print("OK")

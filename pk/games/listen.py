"""全員賽：聽廣告猜句子。

每一題：大螢幕載好影片 → 整段播一次，畫面一直看得到，字幕像 KTV 一個字一個字變亮；要猜的那一句只有空格，前面閃驚嘆號（手機上已經可以寫）
→ 停在最後的畫面等主持人：重播、播精華幾次都可以，按「開始倒數」才開始算 10 秒，時間到（或按「停止作答」）手機就不能再改
→ 按「揭曉」：馬上播那一句，字補回字幕，同時攤開大家寫的、一個一個加分 → 主持人按「下一題」才往下走。
最後依總字數排名發點數（跟聲音模仿一樣）。主持人的按鈕都在後台（controls／host），暫停的時候這一場的時間整個停住（now）。
題庫、檢查、算分在 pk/clips.py；每場開始才讀題庫，加了題目不用重開網站。

影片：YouTube 播放器嵌在大螢幕（templates/_yt.html），只有大螢幕會播。影片代號、秒數、大家打了幾個字走
private()／tell_screen()，只傳給大螢幕；答案到公布時才放進 public()。
每一步都等大螢幕回報「真的播了／播完了」才往下走，另外有時間上限，不會卡住。廣告、載入的時間不算在作答時間裡。
"""

import asyncio
import json

import db
from pk import clips
from pk.base import SoloGame


class ListenGame(SoloGame):
    key = "listen"
    title = "聽廣告猜句子"
    LENGTH_FMT = "共 {} 題"
    how = "聽大螢幕的廣告，把空格那句打在手機上"
    win = "打對 1 個字 1 分，多打會扣分，總分高的贏"
    order = 11
    COUNT = 5
    SETTING = {"attr": "COUNT", "label": "題數", "fmt": "{} 題", "default": 5, "min": 1, "max": 5}      # 最多幾題看題庫，見 refresh()

    LIVE_TEXT = False      # True = 大家正在打的字直接秀在大螢幕；False = 時間到以前只看得到打了幾個字（真的字不會傳出去）
    INTRO = 3.0            # 「第 N 題」至少停幾秒
    SKIP_PREP = 5.0        # 影片準備中按「下一題」：載好了就馬上開始；等超過這麼多秒還沒好，才換一題
    PREP_LIMIT = 25.0      # 影片這麼久還沒準備好（廣告、網路慢）就換一題
    SCREEN_LIMIT = 180.0   # 大螢幕沒開、還沒點開聲音：最多等幾秒
    SLACK = 8.0            # 一次播放最多 = 片段長度 + 這麼多秒
    ANSWER_TIME = 10.0     # 主持人按「開始倒數」以後，還可以寫幾秒
    HOST_LIMIT = 1800.0    # 等主持人按下一步：最多等這麼多秒
    GRACE = 0.8            # 時間到後再等手機把最後打的字送來
    REVEAL = 22.0          # 公布排名
    paused_at: float | None = None      # 主持人按了暫停：從什麼時候開始停
    lost = 0.0             # 這一場總共停了幾秒
    SHOW_SEC = 8.2         # 其中前面這幾秒：大螢幕從第 3 名公布到第 1 名（_scenes.html 的 SHOW.list）

    @classmethod
    def refresh(cls) -> tuple[list[dict], list[str]]:
        """重讀題庫，順便更新後台「題數」的上限。"""
        good, bad = clips.load()
        good = [c for c in good if c["use"]]
        if not good and not bad:
            bad = ["題目都關掉了：到「題庫」把要玩的題目打開"]
        cls.SETTING["max"] = max(1, len(good))
        cls.SETTING["default"] = min(5, cls.SETTING["max"])
        return good, bad

    @staticmethod
    def played() -> list[str]:
        """玩過的題目（網址）。"""
        with db.read() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = 'clips_played'").fetchone()
        return json.loads(row["value"]) if row else []

    @staticmethod
    def choose(urls: list[str]) -> None:
        """主持人自己選的題目，下一場就出這幾題；空的 = 隨機。"""
        with db.write() as conn:
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('clips_pick', ?)", (json.dumps(urls),))

    def __init__(self, rnd, hub):
        super().__init__(rnd, hub)
        self.bank, self.bad = self.refresh()
        self.pool = [c for c in self.bank if not c["demo"]] or self.bank      # 隨機從這裡抽：示範題不算
        self.total = min(self.COUNT, len(self.pool))
        self.n = 0
        self.clip: dict | None = None
        self.queue: list[dict] = []               # 這一場還沒出的題目
        self.used: list[dict] = []                # 這一場出過的（含播不出來的）
        self.done: list[dict] = []                # 真的玩完的題目
        self.play_id = 0                          # 每播一次 +1，大螢幕看到新編號才播
        self.mode = "all"                         # all 整段、best 只播那一句（前面留 2 秒）
        self.cmd: str | None = None               # 主持人按了、還沒處理的按鈕
        self.pressed = 0                          # 按過幾次；後台的按鈕帶著這個數字，連按兩下、按到舊畫面的都不算
        self.ready = self.started = self.ended = False
        self.broken = ""                          # 播不出來的原因
        self.sound: bool | None = None            # 大螢幕可以出聲嗎；None = 大螢幕還沒開
        self.until = 0.0
        self.text: dict[int, str] = {}            # 這一題每個人打的字
        self.sent: set[int] = set()               # 按了送出的人
        self.rows: list[dict] = []
        self.totals: dict[int, tuple[int, int]] = {}      # 有寫過的人：（猜中幾個字, 負的錯字數）。同分的話錯字少的贏
        self.ranking: list[dict] = []
        self.locked = False                       # 停止作答：手機不能再改，重播也不會打開
        self.note = ""                            # 給主持人看的一句話

    def now(self) -> float:
        """這一場的時間：暫停的時候不會走，所以倒數、逾時全部一起停。"""
        return (super().now() if self.paused_at is None else self.paused_at) - self.lost

    def _pause(self, on: bool) -> None:
        if on:
            self.paused_at = super().now()
        elif self.paused_at is not None:
            self.lost += super().now() - self.paused_at
            self.paused_at = None

    @property
    def quiet(self) -> bool:
        """出題到公布答案之間不收彈幕和表情：不擋畫面，也不能洩漏答案。"""
        return self.phase != "reveal"

    def host_status(self) -> str:
        s = {"prep": f"第 {self.n}／{self.total} 題：影片準備中", "listen": f"第 {self.n}／{self.total} 題：{'播精華' if self.mode == 'best' else '播影片'}",
             "type": f"第 {self.n}／{self.total} 題：{'已停止作答，等你按「揭曉」' if self.locked else '等你按「開始倒數」' if self.phase_end is None else '倒數中'}（{len(self._handed())}／{len(self.online())} 人送出）",
             "answer": f"第 {self.n}／{self.total} 題：已揭曉，等你按「{'看排名' if self.n >= self.total else '下一題'}」", "reveal": "公布排名"}.get(self.phase) or super().host_status()
        warn = "" if self.phase in ("countdown", "reveal", "done") else \
            "大螢幕還沒打開：請開「大螢幕」那一頁。" if self.sound is None else \
            "大螢幕還沒有聲音：請到大螢幕上點一下畫面。" if not self.sound else ""
        return f"{warn}{'已暫停。' if self.paused_at is not None else ''}{s}{'・' + self.note if self.note else ''}"

    # ---------------- 主持人的按鈕（後台） ----------------

    def controls(self) -> dict:
        """現在有哪些按鈕、按了有沒有用。at 要原樣送回來。"""
        p, free = self.phase, self.cmd is None
        asking, shown = p in ("listen", "type"), p == "answer"
        play = free and self.ready and not self.broken and (asking or shown)
        last = "結束排名" if p == "reveal" else "看排名" if shown and self.n >= self.total else "下一題"
        return {"at": f"{len(self.used)}.{'q' if asking else 'a' if shown else p}.{self.pressed}", "buttons": [
            {"do": "all", "label": "重播", "on": play}, {"do": "best", "label": "播精華", "on": play},
            {"do": "pause", "label": "暫停" if self.paused_at is None else "繼續", "on": free and (p in ("listen", "answer") and not self.ended or p == "type" and self.phase_end is not None and not self.locked)},
            {"do": "count", "label": f"開始倒數 {self.ANSWER_TIME:g} 秒", "on": free and p == "type" and self.phase_end is None and not self.locked},
            {"do": "stop", "label": "停止作答", "on": free and p == "type" and not self.locked},
            {"do": "open", "label": "揭曉", "on": free and asking}, {"do": "next", "label": last, "on": free and (shown or p in ("prep", "reveal"))}]}

    def host(self, do: str, at: str) -> bool:
        c = self.controls()
        if at != c["at"] or not any(b["do"] == do and b["on"] for b in c["buttons"]):
            return False
        self.pressed += 1
        self._pause(do == "pause" and self.paused_at is None)             # 暫停中按別的按鈕：一起結束暫停
        self.cmd = do if do != "pause" else None
        self.skipping = do == "next"                                      # 排名那一段用的是共用的 _stage
        self.mark()
        return True

    # ---------------- 送出去的資料 ----------------

    def public(self):
        d = {"k": len(self.used), "n": self.n, "total": self.total, "mode": self.mode, "play_id": self.play_id, "paused": self.paused_at is not None, "max": clips.MAX_TEXT,
             "sent": sorted(self._handed()), "locked": self.locked, "secs": self.ANSWER_TIME}
        if self.clip:                             # 有幾個字、前一句是故意給大家看的；答案、影片代號不行
            d["blanks"], d["lead"] = clips.groups(self.clip["answer"]), clips.lead(self.clip)
        if self.phase == "answer":
            d["rows"], d["sums"] = self.rows, {u: a for u, (a, _) in self.totals.items()}
            d["answer"], d["product"] = self.clip["answer"], self.clip["product"]
        if self.phase == "reveal":
            d["ranking"], d["unit"], d["ask"] = self.ranking, "個字", "誰聽得最準？"
            d["answers"] = [{"answer": c["answer"], "product": c["product"], "url": clips.url(c)} for c in self.done]
            gone = self.REVEAL - (self.phase_end - self.now())
            d["reveal_in"] = max(0, int((self.SHOW_SEC - gone) * 1000)) if self.ranking else 0
        return d

    def _handed(self) -> set[int]:
        """送出的人。停止作答以後，有寫字的都算：沒按送出的，目前打的字就是他的答案。"""
        return self.sent | {u for u, t in self.text.items() if self.locked and clips.letters(t)}

    def _peek(self, uid: int) -> dict:
        t = clips.letters(self.text.get(uid, ""))
        return {"uid": uid, "c": len(t), "s": uid in self._handed(), **({"t": t} if self.LIVE_TEXT else {})}

    def private(self):
        if self.clip is None:
            return None
        return {"type": "clip", "round": self.round_id, "k": len(self.used), "typing": [self._peek(u) for u in self.text],
                "clip": clips.for_screen(self.clip)}

    # ---------------- 收進來的資料 ----------------

    def handle(self, side, data):
        """手機：{a: 't', k: 第幾支影片, v: 目前打的字, s: 按了送出}。每次改字都會送，時間到時寫了什麼就算什麼。"""
        if data.get("a") != "t" or data.get("k") != len(self.used) or self.phase not in ("listen", "type") or self.locked or not isinstance(data.get("v"), str):
            return
        self.text[self.uid] = data["v"][:clips.MAX_TEXT]
        sent = bool(data.get("s")) and bool(clips.letters(self.text[self.uid]))
        if sent != (self.uid in self.sent):
            (self.sent.add if sent else self.sent.discard)(self.uid)
            self.mark()
        self.tell_screen({"type": "typing", **self._peek(self.uid)})

    def screen(self, data):
        """大螢幕（k = 第幾支影片，換題前的舊消息不理）：sound 能不能出聲、ready 影片停在開頭等著了、playing／ended 這一次播放、error 播不出來。"""
        a = data.get("a")
        if a == "sound":
            self.sound = bool(data.get("ok"))
            self.until = max(self.until, self.now() + self.SLACK)          # 播到一半重新整理：等它重新載入
        elif self.clip is None or data.get("k") != len(self.used):
            return
        elif a == "ready":
            self.ready = True
            self._extend()
        elif a == "playing" and data.get("id") == self.play_id:
            self.started = True
        elif a == "ended" and data.get("id") == self.play_id:
            self.ended = True
        elif a == "error":
            self.broken = f"代碼 {str(data.get('code'))[:12]}"
        self.mark()

    # ---------------- 流程 ----------------

    def _extend(self) -> None:
        self.until = self.now() + self.clip["to"] - self.clip["from"] + self.SLACK

    def _line_up(self) -> None:
        with db.read() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = 'clips_pick'").fetchone()
        pick = json.loads(row["value"]) if row else []
        if pick := [c for c in self.bank if clips.url(c) in pick]:              # 自己選的：就這幾題，播不出來也不拿別題補
            self.queue, self.total = pick, len(pick)
            return
        played = self.played()
        self.queue = clips.line_up(self.pool, self.total, played)
        # 後面放備用的：有影片播不出來就拿來補，一樣是沒玩過的先
        self.queue += sorted((c for c in self.pool if c not in self.queue), key=lambda c: clips.url(c) in played)

    def _remember(self) -> None:
        """記下玩過的題目（全部玩過一輪就從頭記）。"""
        with db.write() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = 'clips_played'").fetchone()
            here = clips.url(self.clip)
            played = [u for u in (json.loads(row["value"]) if row else []) if u != here] + [here]
            if {clips.url(c) for c in self.pool} <= set(played):
                played = [clips.url(c) for c in self.done] + [here]
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('clips_played', ?)", (json.dumps(played),))

    async def _deal(self) -> bool:
        """發下一題給大螢幕去載入。"""
        self.clip = self.queue.pop(0) if self.queue else None
        if self.clip is None:
            return False
        self.used.append(self.clip)
        self.ready, self.broken, self.locked = False, "", False
        self.text, self.sent, self.rows = {}, set(), []
        await self.hub.to_screen(self.private())
        return True

    async def _prepare(self) -> bool:
        """「第 N 題」：等大螢幕說影片真的播得動，而且已經停在開頭。"""
        self.cmd = None
        await self.set_phase("prep")
        t0 = self.now()

        def done():
            t = self.now() - t0
            return self.broken or (self.ready and self.sound and t >= self.INTRO) \
                or (self.cmd == "next" and (self.ready or t >= self.SKIP_PREP)) \
                or (self.sound is not None and not self.ready and t >= self.PREP_LIMIT)
        await self.wait(done, self.SCREEN_LIMIT)
        if not self.ready and not self.broken:
            self.broken = "主持人換題" if self.cmd else "等太久"
        self.cmd = None
        return self.ready and not self.broken

    async def _play(self, phase: str, mode: str) -> bool:
        """播一次，等大螢幕說播完，或主持人按了別的。回傳有沒有真的播出來。"""
        self.play_id += 1
        self.mode, self.cmd = mode, None
        self.started = self.ended = False
        self._extend()
        await self.set_phase(phase)
        await self.wait(lambda: self.ended or self.cmd or self.broken or self.now() > self.until, self.SCREEN_LIMIT)
        return self.started and not self.broken

    async def _question(self) -> bool:
        """一題。影片播不出來就回傳 False（換一題）。"""
        if not await self._prepare():
            return False
        self.cmd, played = "all", False                                   # 影片自己播第一次，之後都由主持人按
        while self.cmd != "open":
            if self.cmd in ("all", "best"):                               # 重播、播精華：倒數到一半按的話，倒數取消
                ok = await self._play("listen", self.cmd)
                if not ok and not self.cmd and not played:
                    self.broken = self.broken or "沒有播出來"
                    return False
                played = played or ok
            elif self.cmd in ("count", "stop"):
                secs, self.cmd = self.ANSWER_TIME if self.cmd == "count" else 0.0, None
                await self.set_phase("type", secs)                        # 都送出了也跑完；想快一點就按「停止作答」或「揭曉」
                await self.wait(lambda: secs and self.cmd, secs + self.GRACE)
                self.locked = self.cmd is None or self.now() >= self.phase_end
            else:                                                         # 停在最後的畫面等主持人，沒鎖住的話大家可以一直寫
                await self.set_phase("type")
                if not await self.wait(lambda: self.cmd, self.HOST_LIMIT):
                    break
        if not self.locked:                                               # 還沒停止作答就揭曉：等手機把最後打的字送來
            await self.set_phase("type", 0.0)
            await self.wait(lambda: False, self.GRACE)
            self.locked = True
        await asyncio.to_thread(self._remember)
        for u, t in self.text.items():
            if clips.letters(t):
                pts, hit = clips.score(t, self.clip)
                a, b = self.totals.get(u, (0, 0))
                self.totals[u] = a + pts, b - hit.count("0")
                self.rows.append({"uid": u, "text": clips.letters(t), "hit": hit, "pts": pts})
        self.done.append(self.clip)
        mode = "best"                                                     # 揭曉：馬上播那一句，同時攤開大家寫的、加分
        while mode != "next":
            await self._play("answer", mode)
            await self.wait(lambda: self.cmd, self.HOST_LIMIT)
            mode = self.cmd or "next"
        return True

    async def run(self):
        self.n = 1
        self._line_up()
        await self._deal()                                                # 倒數的時候就先載入第一題
        await self.countdown()
        while self.clip is not None:
            if await self._question():
                if self.n >= self.total:
                    break
                self.n += 1
                self.note = ""
                self.phase = "prep"                                       # 先離開「公布答案」才換題：這時候剛連上的人才不會收到下一題的答案
            elif self.sound is None:                                      # 大螢幕一直沒開：換題也沒用
                break
            else:
                self.total = min(self.total, self.n - 1 + len(self.queue))      # 自己選的題目沒有備用的：少一題
                self.note = f"「{self.clip['product']}」播不出來（{self.broken}），已經跳過"
            await self._deal()
        self.clip = None
        self.total = len(self.done)
        self.cmd = None
        self.ranking = [{**r, "score": r["score"][0], "wrong": -r["score"][1]} for r in self._place(self.totals)]
        await self._stage("reveal", self.REVEAL if self.done else 3.0)

    def awards(self):
        rows = [(r["uid"], r["award"], f"{self.title} 第 {r['rank']} 名（{r['score']} 個字）") for r in self.ranking]
        if not self.bank:
            return [], "；".join(self.bad)
        if not self.done:
            return [], "大螢幕沒有打開，本輪結束" if self.sound is None else "影片都播不出來，本輪結束"
        if not self.ranking:
            return [], "沒有人作答"
        top = self.ranking[0]
        names = "、".join(r["name"] for r in self.ranking if r["rank"] == 1)
        return rows, f"{names} 猜中 {top['score']} 個字！"

    CLIENT_JS = r"""
  // ---- 聽廣告猜句子：手機寫、大螢幕播影片＋看板 ----
  const LI = {k: 0, sent: false, view: '', sentAt: 0, last: '', t: null, clip: null, ready: false, played: 0, sound: null};
  // 每個字一格。hit = "1101"，沒有就是還沒對答案
  const liCells = (text, hit = '') => [...text].map((c, i) => `<i class="${hit ? (hit[i] === '1' ? 'yes' : 'no') : ''}">${esc(c)}</i>`).join('');

  // ---------- 手機 ----------
  const liPush = (now = false) => {                       // 打字中每 0.25 秒最多送一次；時間到、按送出馬上送
    clearTimeout(LI.t);
    const go = () => {
      const v = $('li-in').value, m = JSON.stringify([LI.k, v, LI.sent]);
      if (m === LI.last) return;
      LI.last = m; LI.sentAt = performance.now();
      send({a: 't', k: LI.k, v, s: LI.sent});
    };
    const wait = 250 - (performance.now() - LI.sentAt);
    now || wait <= 0 ? go() : LI.t = setTimeout(go, wait);
  };
  const liSend = () => {
    if (!$('li-in').value.trim()) return $('li-in').focus();
    LI.sent = true; liPush(true); $('li-in').blur(); buzz(30, 'coin'); G.listen.render(st);
  };
  const liPhone = s => {
    if (!$('li')) {
      el.prepend(Object.assign(document.createElement('div'), {id: 'li-dm', className: 'li-dm', ariaHidden: 'true'}));
      LI.fly = dmFly($('li-dm'), 4500);
      stage.innerHTML = '<div class="li" id="li"><b id="li-sec" hidden></b><p class="li-now" id="li-now"></p><div class="li-line" id="li-line"></div><textarea id="li-in" rows="2" enterkeyhint="send" autocomplete="off" autocapitalize="off" spellcheck="false" placeholder="把聽到的整句話打在這裡" aria-label="你聽到的句子"></textarea>' +
        '<button type="button" class="vo-btn big" id="li-go">送出</button><p class="li-rule" id="li-rule">順序對的字，一個字 1 分；寫太長會扣分</p><div id="li-out"></div></div>';
      const i = $('li-in');
      i.addEventListener('input', () => {                 // 只存、只送，不去改欄位的內容，注音選字才不會被打斷
        LI.sent = false; liPush(); G.listen.render(st);
        try { localStorage.setItem('listen', JSON.stringify([ROUND, LI.k, i.value])); } catch (e) {}
      });
      i.addEventListener('keydown', e => { if (e.key === 'Enter' && !e.isComposing && e.keyCode !== 229) { e.preventDefault(); liSend(); } });
      $('li-go').addEventListener('click', liSend);
    }
    const i = $('li-in'), writing = !s.locked && (s.phase === 'listen' || s.phase === 'type');
    i.maxLength = s.max || 25;
    if (s.k !== LI.k) {                                    // 新的一題：清空；重新整理的話把剛剛打的放回來
      LI.k = s.k; LI.last = '';
      let old = null; try { old = JSON.parse(localStorage.getItem('listen')); } catch (e) {}
      i.value = old && old[0] === ROUND && old[1] === s.k ? old[2] : '';
      LI.sent = (s.sent || []).includes(LI_ME);
      if (i.value && writing) liPush(true);
    }
    const now = {countdown: '準備好耳朵', prep: '影片準備中', listen: '停止作答', type: '停止作答', answer: '公布答案', reveal: ''}[s.phase] ?? '';
    let out = '';
    if (s.locked && s.phase !== 'answer' && s.phase !== 'reveal') out = i.value.trim() ? `<div class="li-mine"><p>${esc(i.value)}</p></div><p class="muted">${LI.sent ? '已送出 ✓' : '已經幫你送出 ✓'}</p>` : '<p class="muted">這一題你沒有寫</p>';
    else if (s.phase === 'answer') {
      const me = (s.rows || []).find(r => r.uid === LI_ME);
      out += me ? `<div class="li-mine"><p>${liCells(me.text, me.hit)}</p><b>+${me.pts}</b></div>` : '<p class="muted">這一題你沒有寫</p>';
    } else if (s.phase === 'reveal') {
      const wait = at(s.reveal_in || 0) - performance.now(), me = (s.ranking || []).find(r => r.uid === LI_ME);
      if (wait > 30) { clearTimeout(LI.t); LI.t = setTimeout(() => G.listen.render(st), wait + 20); out = '<p class="li-now">看大螢幕公布名次！</p>'; }
      else out = `<p class="li-now">${me ? `你第 <b>${me.rank}</b> 名 <b>+${me.award}</b>・猜中 <b>${me.score}</b> 個字` : side ? '你這場沒有寫，沒有點數' : ''}</p>` + liAnswers(s) + liRank(s);
    }
    const view = [s.phase, now, LI.sent, out].join('|');
    if (view === LI.view) return;
    LI.view = view;
    $('li').dataset.phase = s.phase;
    $('li-dm').hidden = s.phase === 'reveal';
    $('li-now').textContent = now; $('li-now').hidden = writing;
    let k = 0; const words = [...(s.answer || '')].filter(c => /[\p{L}\p{N}]/u.test(c));
    $('li-line').hidden = !s.blanks || s.phase === 'prep' || s.phase === 'countdown';      // 影片開始播才出現空格
    $('li-line').innerHTML = s.blanks ? (s.answer ? `<small>${esc(s.product)}</small>` : s.lead ? `<small>${esc(s.lead)}…</small>` : '') + s.blanks.map(n => '<span>' + Array.from({length: n}, () => `<i>${esc(words[k++] || '')}</i>`).join('') + '</span>').join('') + (s.answer ? '' : `<b>共 ${liLen(s)} 個字</b>`) : '';
    $('li-line').classList.toggle('full', !!s.answer);
    i.hidden = $('li-go').hidden = $('li-rule').hidden = !writing;
    $('li-go').textContent = LI.sent ? '已送出 ✓' : '送出';
    $('li-go').classList.toggle('ok', LI.sent);
    if (!writing) i.blur();
    $('li-out').innerHTML = out;
  };
  const liLen = s => (s.blanks || []).reduce((a, b) => a + b, 0);
  const liRank = s => '<ol class="vo-rank" id="vorank">' + (s.ranking || []).map(r => `<li class="${r.uid === LI_ME ? 'me' : ''}"><span class="vr-rank">${r.rank}</span><span class="vr-name">${esc(r.name)}</span>` +
    `<span class="li-pts">${r.score} 個字${r.wrong ? `<small>錯 ${r.wrong}</small>` : ''}</span><span class="vr-award">+${r.award}</span></li>`).join('') + '</ol>';
  const liAnswers = s => (s.answers || []).length ? '<div class="li-list"><h3>這場的答案</h3><ol>' + s.answers.map(a => `<li><b>${esc(a.answer)}</b><small>${esc(a.product)}</small></li>`).join('') + '</ol></div>' : '';
  const LI_ME = +(el.dataset.uid || 0) || null;

  // ---------- 大螢幕：左邊影片、右邊所有人寫的字，從第一次播到公布答案都在同一個位置 ----------
  let liTv = null;
  const liTell = (a, more = {}) => send({a, k: LI.k, ...more});
  const liBig = () => {
    if ($('ls')) return;
    const box = document.createElement('div'), n = CROWD.length;
    box.className = 'ls'; box.id = 'ls'; box.style.setProperty('--n', Math.max(8, n));
    box.innerHTML = '<div class="ls-tv"><div class="clip-tv" id="ls-yt"></div><strong class="ls-card" id="ls-card"></strong><b class="ls-time" id="ls-time" hidden></b></div>' +
      '<div class="ls-head"><b id="ls-n"></b></div>' +
      '<ol class="ls-board">' + CROWD.map(c => `<li data-uid="${esc(c.uid)}"><u></u><span class="ls-name">${esc(c.sp.el.parentNode.querySelector('.crowd-name').textContent)}</span><span class="ls-text"></span><b class="ls-pts"></b></li>`).join('') + '</ol>';
    el.appendChild(box);
    CROWD.forEach((c, i) => {                             // 臉：把舞台上的小人複製一份，停在正面站好那一格
      const f = c.sp.el.cloneNode(); f.removeAttribute('data-uid'); f.className = 'sprite hold' + (c.sp.el.classList.contains('noface') ? ' noface' : ''); f.style.setProperty('--row', 6);
      box.querySelectorAll('.ls-board u')[i].appendChild(f);
    });
    const un = document.createElement('button');
    un.type = 'button'; un.className = 'ls-unlock'; un.id = 'ls-unlock'; un.hidden = true;
    un.textContent = '點一下畫面';
    el.appendChild(un);
    liTv = clipPlayer($('ls-yt'), (what, code) => {
      if (what === 'playing') { LI.seen = LI.k; liCard(); }
      if (what === 'ready') { LI.ready = true; liTell('ready'); liCard(); liGo(); }
      else if (what === 'stuck') { LI.sound = null; liSound(); }
      else if (what === 'error') liTell('error', {code});
      else liTell(what, {id: LI.played});
    });
    // 瀏覽器規定：頁面被點過才准出聲。還不行就請主持人點一下，並告訴後台
    ['click', 'keydown', 'touchend'].forEach(ev => document.addEventListener(ev, () => setTimeout(liSound, 60), true));
    setInterval(liSound, 1000);
    liSound();
  };
  let liAc = null;
  const liSound = () => {
    liAc = liAc || new AudioContext();
    if (liAc.state !== 'running') liAc.resume().catch(() => {});
    const ok = liAc.state === 'running';
    $('ls-unlock').hidden = ok || ended;
    if (ok !== LI.sound && ws && ws.readyState === 1) { LI.sound = ok; liTell('sound', {ok}); }
  };
  const liGo = () => {                                    // 伺服器給了新的播放編號，而且影片停在開頭等著了：播
    if (!st || !LI.ready || st.paused || !['listen', 'answer'].includes(st.phase) || LI.played === st.play_id) return;
    LI.played = st.play_id;
    liTv.play(st.mode);
  };
  // 「第 N 題」的卡片：從換題蓋到影片真的開始動，才不會先看到下一題的定格畫面；之後就一直看得到影片
  const liCard = () => {
    $('ls').classList.toggle('card', !LI.ready || st && (st.phase === 'prep' || st.phase === 'listen' && LI.seen !== LI.k));
    if (st) $('ls-card').textContent = st.phase === 'answer' ? '' : `第 ${st.n} 題`;
  };
  const liRow = uid => $('ls').querySelector(`.ls-board li[data-uid="${uid}"]`);
  const liFit = (t, n) => { t.style.setProperty('--c', Math.max(8, n)); t.classList.toggle('long', n > 13); };      // 字越多字越小，太多就排兩行
  const liType = m => {                                   // 打字中：一個字一格，看得到打了幾個，看不到打什麼
    const li = liRow(m.uid); if (!li || !['listen', 'type'].includes(st && st.phase)) return;
    const t = li.querySelector('.ls-text'), text = m.t ?? '■'.repeat(m.c);
    if (t.textContent !== text) { t.innerHTML = liCells(text); liFit(t, m.c); }
    li.querySelector('.ls-pts').textContent = `${m.c}/${liLen(st)}`;
    li.classList.toggle('sent', m.s);
  };
  // 揭曉：一個人一個人加分，總分從原本的數上去
  const liPoints = (li, i, pts, sum) => {
    const box = li.querySelector('.ls-pts'), k = LI.k;
    box.innerHTML = `<em>+${pts}</em><small>共 <span>${sum - pts}</span></small>`;
    setTimeout(() => {
      if (LI.k !== k) return;
      box.classList.add('in');
      for (let n = 1; n <= pts; n++) setTimeout(() => { const t = box.querySelector('span'); if (LI.k === k && t) t.textContent = sum - pts + n; }, n * 60);
    }, 500 + i * 220);
  };
  const liBoard = (s, fresh) => {
    const q = $('ls'), rows = [...q.querySelectorAll('.ls-board li')], writing = s.phase === 'listen' || s.phase === 'type';
    q.dataset.phase = s.phase; q.dataset.play = s.play_id;
    $('ls-n').textContent = `第 ${s.n}／${s.total} 題`;
    if (fresh && (s.phase === 'prep' || s.phase === 'countdown')) rows.forEach(li => { li.className = ''; li.querySelector('.ls-text').textContent = ''; li.querySelector('.ls-pts').className = 'ls-pts'; li.querySelector('.ls-pts').textContent = s.blanks ? `0/${liLen(s)}` : ''; });
    if (writing) rows.forEach(li => li.classList.toggle('sent', (s.sent || []).includes(+li.dataset.uid)));
    if (s.rows && !q.querySelector('.ls-board .done')) {
      const best = Math.max(1, ...s.rows.map(r => r.pts));
      rows.forEach((li, i) => {
        const r = s.rows.find(r => r.uid === +li.dataset.uid), t = li.querySelector('.ls-text');
        li.className = 'done' + (r && r.pts === best ? ' best' : '');
        t.innerHTML = r ? liCells(r.text, r.hit) : '<em>沒寫</em>';
        liFit(t, r ? [...r.text].length : 0);
        liPoints(li, i, r ? r.pts : 0, s.sums[li.dataset.uid] || 0);
      });
      if (window.sfx) sfx.play('flip');
    }
    liTv.answer(s.answer || ''); liTv.pause(!!s.paused);
    if (s.phase === 'type') liTv.rest();
    if (s.phase === 'listen' || s.phase === 'answer') liGo(); else if (liTv.on) liTv.stop();
    liCard();
  };

  G.listen = {
    tickBig: true,
    prepare() { if (BIG) liBig(); },
    label: s => ({countdown: '準備…', reveal: '排行榜'})[s.phase] || `第 ${s.n}／${s.total} 題${s.phase === 'listen' ? '・播放中' : ''}`,
    panels: () => ({A: {big: ''}, B: {big: ''}}),
    render(s) {
      if (!BIG) return liPhone(s);
      liBig();
      const show = s.phase === 'reveal' && at(s.reveal_in || 0) - performance.now() <= 30 && (s.ranking || []).length;
      if (s.phase === 'reveal') {                         // 名次由舞台一名一名公布（_scenes.html 的 voice），公布完才放總表
        if (!show && !LI.t && (s.ranking || []).length) LI.t = setTimeout(() => G.listen.render(st), at(s.reveal_in) - performance.now() + 20);
        const html = show ? `<div class="vo li-end">${liRank(s)}${liAnswers(s)}</div>` : '';
        if (LI.view !== html) { stage.innerHTML = LI.view = html; if ($('vorank')) $('vorank').style.setProperty('--rows', Math.max(4, Math.ceil(s.ranking.length / 2))); }
        el.classList.toggle('ranked', !!show);
      } else stage.textContent = '';
      $('ls').classList.toggle('on', !['countdown', 'reveal', 'done'].includes(s.phase));
      liBoard(s, !prev || prev.phase !== s.phase);
    },
    on(m) {                                               // 彈幕大家都收得到（大螢幕自己有一條連線在畫），其他只有大螢幕收得到
      if (m.type === 'dm') return BIG || LI.fly?.(m);
      if (m.type === 'typing') return liType(m);
      if (m.type !== 'clip') return;
      LI.sound = null; liSound();
      if (m.k !== LI.k) { LI.k = m.k; LI.clip = m.clip; LI.ready = false; liCard(); setTimeout(() => { if (LI.k === m.k) liTv.load(m.clip); }, 300); }      // 先讓卡片蓋上去再換影片：YouTube 換得比我們的畫面快

      else if (LI.ready) liTell('ready');                 // 只是斷線重連：影片還在
      m.typing.forEach(liType);
    },
    tick(now) {
      const left = st.phase === 'type' && st.ends_in !== null && !st.locked ? st.paused ? st.ends_in : Math.max(0, at(st.ends_in) - now) : null;      // 主持人還沒按開始倒數：沒有數字
      const t = left === null ? BIG && st.locked && st.phase === 'type' ? '停止作答' : '' : String(Math.ceil(left / 1000)), e = $(BIG ? 'ls-time' : 'li-sec');
      if (e && e.textContent !== t) {
        e.textContent = t; e.hidden = !t; e.classList.toggle('hurry', !!t && +t <= 5);
        e.classList.toggle('stop', !!t && left === null);
        if (t && +t <= 5 && +t > 0) BIG ? window.sfx && sfx.play('tick') : buzz(20);
      }
      if (left !== null) e.style.setProperty('--p', left / st.secs / 1000);      // 圈圈、橫條跟著變短
      if (!BIG && st.phase === 'type') { timer.textContent = ''; if (left === 0 && $('li-in')) liPush(true); }        // 時間到：把最後打的字送出去
    },
  };
"""

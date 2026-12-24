import asyncio
from collections import deque
from fractions import Fraction

from pk.base import TeamGame


class TugGame(TeamGame):
    """團體拔河：兩隊全員一起點，先把繩結拉過線的隊伍贏；時間到還沒過線，繩結偏向哪隊就哪隊贏。"""
    key = "tug"
    title = "拔河"
    LENGTH_FMT = "1 局（限時 {} 秒）"
    how = "全隊一起狂點手機，把繩子拉過來"
    win = "繩結先過線的隊贏，時間到看繩結靠近哪隊"
    order = 10
    PULL = 2.0
    DURATION = 120.0
    SETTING = {"attr": "DURATION", "label": "限時（秒）", "fmt": "限時 {} 秒", "default": 120, "min": 30, "max": 600}
    MAX_PER_SEC = 20
    CLIENT_JS = r"""
  let tugLocal = 0;
  G.tug = {
    label: s => s.phase === 'play' ? '用力拉！' : (s.phase === 'done' ? '比賽結束' : '準備…'),
    panels(s) {
      const p = {};
      for (const k of ['A', 'B']) {
        let sub = `平均每人・${s.size[k]}人共${s.taps[k]}下`;
        if (s.phase === 'done' && s.mvp && s.mvp[k]) sub = `MVP ${s.mvp[k].name}（${s.mvp[k].taps} 下）`;
        p[k] = {big: s.avg[k].toFixed(1), sub};
      }
      return p;
    },
    render(s) {
      if (!$('rope')) {
        stage.innerHTML =
          `<div class="rope-wrap"><div class="rope-zone za ${$('panel-A').className.match(/team-\w+/)?.[0] || ''}"></div>` +
          `<div class="rope-zone zb ${$('panel-B').className.match(/team-\w+/)?.[0] || ''}"></div>` +
          '<div class="rope" id="rope"></div><div class="rope-mid"></div>' +
          '<div class="knot" id="knot"></div>' +
          `<span class="rope-end ea">${esc(NAMES.A)}</span><span class="rope-end eb">${esc(NAMES.B)}</span></div>` +
          (side ? `<button type="button" class="tap-btn tug-btn ${$('panel-' + side).className.match(/team-\w+/)?.[0] || ''}" id="tugbtn" disabled>準備…</button>` : '');
        if (ME.on) {                                    // 有角色：讓角色站在自己那一端、抓著繩子
          $('rope').parentNode.appendChild(ME.el.parentNode);
          $('rope').parentNode.classList.add('has-me');
        }
        if (CROWD.length) {                             // 大螢幕：兩隊所有角色排在繩子上
          const wrap = $('rope').parentNode;
          for (const c of CROWD) {
            const one = c.sp.el.parentNode;
            one.classList.add('on-rope');
            wrap.appendChild(one);
          }
          wrap.classList.add('has-crowd');
          $('crowd').hidden = true;
        }
        if (side) $('tugbtn').addEventListener('pointerdown', e => {
          e.preventDefault();
          if (!st || st.phase !== 'play') return;
          tugLocal++; send({a: 'tap'}); buzz(0, 'tap'); pop($('tugbtn'));
          ME.pulling();                                 // 有拉角色才拉
        });
      }
      $('knot').style.left = (50 + s.pos * 0.42) + '%';
      // 角色跟著繩子被拉動（跟繩結一樣的位移）
      // 最多拉到 20%／80%，不會整個人被拖出畫面（角色身體在圖的一側，太靠邊頭會被切掉）
      if (ME.on) ME.el.parentNode.style.left = Math.min(80, Math.max(20, (side === 'B' ? 72 : 28) + s.pos * 0.42)) + '%';
      // 大螢幕：第一個人站在靠中間的位置，其他人往後排；人多、或被拉到靠邊時就擠一點
      for (const k of ['A', 'B']) {
        const team = crowdSide(k), dir = k === 'A' ? -1 : 1;
        const front = 50 + dir * 11 + s.pos * 0.12;
        const room = k === 'A' ? front - 5 : 95 - front;
        const gap = Math.min(9, 32 / Math.max(1, team.length - 1), room / Math.max(1, team.length - 1));
        team.forEach((c, i) => { c.sp.el.parentNode.style.left = (front + dir * i * gap) + '%'; });
      }
      $('knot').classList.toggle('lead-a', s.pos < 0);
      $('knot').classList.toggle('lead-b', s.pos > 0);
      const b = $('tugbtn');
      if (b) {
        b.disabled = s.phase !== 'play';
        b.textContent = s.phase === 'play' ? (side === 'A' ? '← 拉！' : '拉！→') : (s.phase === 'done' ? '結束' : '準備…');
      }
    },
  };
"""

    def __init__(self, rnd, hub):
        super().__init__(rnd, hub)
        self.pos = Fraction(0)
        self.taps = {"A": 0, "B": 0}
        self.avg = {"A": Fraction(0), "B": Fraction(0)}      # 平均每人幾下。每一下照當時的人數算，中途有人進來也不會攤薄前面的
        self.per_user: dict[int, int] = {}
        self.recent: dict[int, deque] = {}

    def mvp(self):
        out = {}
        for side in "AB":
            best = max(((n, uid) for uid, n in self.per_user.items() if self.sides.get(uid) == side), default=None)
            out[side] = {"name": self.names[best[1]], "taps": best[0]} if best else None
        return out

    def public(self):
        d = {"pos": round(float(self.pos), 1), "taps": self.taps, "avg": {k: float(v) for k, v in self.avg.items()}, "size": self.size}
        if self.phase == "done":
            d["mvp"] = self.mvp()
        return d

    def handle(self, side, data):
        if data.get("a") != "tap" or self.phase != "play" or abs(self.pos) >= 100:
            return
        now, uid = self.now(), self.uid
        recent = self.recent.setdefault(uid, deque())
        while recent and now - recent[0] > 1.0:
            recent.popleft()
        if len(recent) >= self.MAX_PER_SEC:
            return
        recent.append(now)
        self.per_user[uid] = self.per_user.get(uid, 0) + 1
        self.count_act(uid)
        self.taps[side] += 1
        one = Fraction(1, self.size[side])
        self.avg[side] += one
        pull = Fraction(self.PULL) * one
        self.pos = max(Fraction(-100), min(Fraction(100), self.pos + (-pull if side == "A" else pull)))
        self.dirty = True

    async def run(self):
        await self.countdown()
        await self.set_phase("play", self.DURATION)
        while abs(self.pos) < 100 and self.now() < self.phase_end:
            await asyncio.sleep(0.1)
            if self.dirty:
                await self.push()
        self.timeout = abs(self.pos) < 100
        await self.set_phase("done")

    def outcome(self):
        # 繩結位置＝兩隊「平均每人拉的下數」的差，時間到也用它判定（0＝平手）
        w = "A" if self.pos < 0 else "B" if self.pos > 0 else None
        a, b = self.taps["A"], self.taps["B"]
        avg = lambda k: int(self.avg[k] * 10 + Fraction(1, 2)) / 10      # 跟計分板一樣四捨五入
        return w, a, b, f"{'時間到' if getattr(self, 'timeout', False) else '拉過線'}！平均每人 {avg('A')} 下 : {avg('B')} 下"

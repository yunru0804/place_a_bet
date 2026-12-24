import asyncio
import random

from pk.base import BaseGame, winner


class StopwatchGame(BaseGame):
    """停錶：每回合隨機一個目標秒數，碼表短暫顯示後隱藏，累計差距小的贏。"""
    key = "stopwatch"
    title = "停錶挑戰"
    tag = "時間感"
    LENGTH_FMT = "共 {} 回合（隨機 5～13 秒）"
    how = "看目標幾秒，心裡默數，到了就按 STOP"
    win = "碼表 2 秒後消失，按得最準的贏"
    order = 30
    TARGET_S = range(5, 14)          # 目標秒數從這裡抽，同一場不重複，所以回合數不能比它多
    ROUNDS = 3
    SETTING = {"attr": "ROUNDS", "label": "回合數", "fmt": "{} 回合", "default": 3, "min": 1, "max": 8}
    SHOW_MS = 2000
    EXTRA = 8.0
    MISS_PENALTY_MS = 8000
    ROUND_END = 3.0
    BETWEEN = 2.0
    CLIENT_JS = r"""
  let runStart = 0, myStop = null, myStopRound = 0;
  G.stopwatch = {
    tickBig: true,
    label: s => s.round_no ? `第 ${s.round_no}/${s.rounds} 回合 · 目標 ${s.target / 1000} 秒` : '準備…',
    panels(s) {
      const p = {};
      for (const k of ['A', 'B']) {
        const v = s.stopped[k];
        const tot = s.history.length ? `累計差 ${sec(s.total[k])} 秒` : '';
        if (s.phase === 'done') p[k] = {big: sec(s.total[k]), sub: '累計差距（秒）'};
        else if (s.phase === 'round_end') {
          p[k] = v === null ? {big: '沒按', sub: tot} : {big: sec(v) + ' 秒', sub: `差 ${sec(Math.abs(v - s.target))} 秒 · ${tot}`};
        } else p[k] = {big: v ? '已停 ✓' : (s.phase === 'run' ? '計時中' : '–'), sub: tot};
      }
      return p;
    },
    round(s) {
      if (s.phase !== 'round_end') return null;
      const off = k => s.stopped[k] === null ? Infinity : Math.abs(s.stopped[k] - s.target), a = off('A'), b = off('B');
      if (a === b && a < Infinity) return null;
      return Object.fromEntries([['A', a, b], ['B', b, a]].map(([k, me, he]) => [k, [me < he, me === Infinity ? '沒按到' : `差 ${sec(me)} 秒`]]));
    },
    render(s) {
      if (s.phase === 'run' && changed('phase', 'round_no')) { runStart = recvAt; myStop = null; myStopRound = s.round_no; }
      if (!$('clock')) {
        stage.innerHTML = '<div class="sw-target" id="swtarget"></div><div class="clock" id="clock">0.00</div>' +
          (side ? `<button type="button" class="tap-btn stop-btn ${myTeamCls}" id="stopbtn" disabled>準備…</button>` : '');
        if (side) $('stopbtn').addEventListener('pointerdown', e => {
          e.preventDefault();
          if (!st || st.phase !== 'run' || myStop !== null) return;
          myStop = Math.round(performance.now() - runStart);
          send({a: 'stop', ms: myStop}); buzz(30); G.stopwatch.render(st);
        });
      }
      $('swtarget').innerHTML = `數到<b>${s.target / 1000}</b>秒`;
      const b = $('stopbtn');
      if (b) {
        const stopped = myStop !== null && myStopRound === s.round_no;
        b.disabled = s.phase !== 'run' || stopped;
        b.textContent = stopped ? '已按停！' : (s.phase === 'run' ? 'STOP' : (s.phase === 'done' ? '結束' : '準備…'));
      }
      const c = $('clock');
      if (s.phase !== 'run') { c.textContent = ''; c.classList.remove('hidden-time'); }
    },
    tick(now) {
      const c = $('clock');
      if (!c || !st) return;
      if (st.phase === 'countdown') c.textContent = st.wait ? '' : count.textContent;      // 3、2、1 放在目標下面，開始前就看得到要數幾秒
      if (st.phase !== 'run') return;
      const ms = now - runStart;
      const hide = (myStop !== null && myStopRound === st.round_no) || ms >= st.show_ms;
      c.textContent = hide ? '碼表藏起來了，心裡數' : sec(ms);
      c.classList.toggle('hidden-time', hide);
    },
  };
"""

    def __init__(self, rnd, hub):
        super().__init__(rnd, hub)
        self.targets = [s * 1000 for s in random.sample(self.TARGET_S, self.ROUNDS)]
        self.round_no = 0
        self.stopped = {"A": None, "B": None}
        self.history = []
        self.total = {"A": 0, "B": 0}

    def target(self):
        return self.targets[max(self.round_no, 1) - 1]

    def err(self, ms, target):
        return self.MISS_PENALTY_MS if ms is None else abs(ms - target)

    def public(self):
        reveal = self.phase in ("round_end", "done")
        return {"round_no": self.round_no, "rounds": len(self.targets), "target": self.target(),
                "show_ms": self.SHOW_MS, "history": self.history, "total": self.total,
                "stopped": {s: (v if reveal else v is not None) for s, v in self.stopped.items()}}

    def handle(self, side, data):
        if data.get("a") != "stop" or self.phase != "run" or self.stopped[side] is not None:
            return
        try:
            ms = int(data.get("ms"))
        except (TypeError, ValueError):
            return
        cap_ms = self.target() + int(self.EXTRA * 1000)
        self.stopped[side] = max(0, min(ms, cap_ms + 500))
        self.mark()

    async def run(self):
        for i, target in enumerate(self.targets):
            self.round_no = i + 1
            self.stopped = {"A": None, "B": None}
            if i == 0:
                await self.countdown()
            else:
                await self.set_phase("countdown", self.BETWEEN)
                await asyncio.sleep(self.BETWEEN)
            await self.set_phase("run")
            await self.wait(lambda: None not in self.stopped.values(), target / 1000 + self.EXTRA)
            row = {"target": target, **self.stopped}
            self.history.append(row)
            for side in "AB":
                self.total[side] += self.err(self.stopped[side], target)
            await self.set_phase("round_end", self.ROUND_END)
            await asyncio.sleep(self.ROUND_END)
        await self.set_phase("done")

    def outcome(self):
        a, b = self.total["A"], self.total["B"]
        return winner(a, b, higher_wins=False), a, b, f"累計差距 {a / 1000:.2f} 秒 : {b / 1000:.2f} 秒"

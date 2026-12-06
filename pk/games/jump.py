"""團體跳繩：跟上繩拍點跳，連續與全員齊跳有加成。"""

import asyncio

from pk.base import TeamGame, winner


class JumpGame(TeamGame):
    """兩隊全員一起跳繩。繩子有節奏地轉，畫面提示「跳！」時按一下。
    跳過：個人連跳越高分（1→2→3…最高 COMBO_CAP）。
    漏跳或太早按：連跳歸零。
    同一拍全隊都跳過：齊跳加成，連續齊跳再加乘。
    分數依人數平均，人少不吃虧。時間到分數高的贏。"""

    key = "jump"
    title = "🤸 跳繩"
    description = (
        "拿著手機跟上繩拍一起跳（往上一頓就算跳，也可以按按鈕）！跳過就得分，連續跳過連跳加成；"
        "全隊同一拍都跳過再加齊跳分。時間到比總分，人少不吃虧。勝隊每人 +1000 點。"
    )
    order = 20
    DURATION = 20.0
    SETTING = {"attr": "DURATION", "label": "遊玩時間（秒）", "fmt": "{} 秒", "default": 20, "min": 10, "max": 120}
    PERIOD_START = 1.05
    PERIOD_END = 0.68
    WINDOW = 0.42          # 每拍最後這段比例會提示「跳！」
    JUDGE = 0.52           # 實際判定比提示寬一點：抓拍子稍微提早起跳也算
    LATE = 0.13            # 繩子到腳下之後這麼多秒內還算跳過
    GRACE = 0.3            # 一拍結束後再等這麼久，收網路比較慢的手機（要比下一拍的判定開始早）
    COMBO_CAP = 5
    TOGETHER = 4           # 齊跳基礎分（再乘連續齊跳次數，最後除人數）
    CLIENT_JS = r"""
  const jmDone = {};                     // 第幾拍 → 'ok' | 'early'
  let jmOn = false, jmDenied = false, jmShown = null, jmCued = 0, jmTried = 0;
  // 現在是不是在「該跳」的區間：用本機時間即時算（伺服器只在每拍開頭送一次狀態）
  const jmLeft = () => at(st.beat_in) - performance.now();
  const jmWindow = () => st && st.phase === 'play' && st.beat_in != null && jmLeft() <= st.window_ms;
  const jmPaint = () => {
    const on = jmWindow(), used = jmDone[st.beat];
    const key = `${st.beat}|${on}|${used}`;
    if (key === jmShown) return;
    jmShown = key;
    $('jr').classList.toggle('go', on);
    $('jr').classList.toggle('wait', !on);
    if ($('jrkid')) $('jrkid').textContent = on ? '🤸' : '🧍';
    const hint = $('jrhint'), b = $('jrbtn');
    if (side && used) hint.textContent = used === 'ok' ? '跳過！等下一拍' : '太早了！等「跳！」再跳';
    else hint.textContent = on ? (jmOn ? '跳！（往上一頓）' : '跳！') : '等繩子過來…';
    if (b) { b.disabled = !!used; b.textContent = used ? (used === 'ok' ? '跳過 ✓' : '太早了') : (on ? '跳！' : '等拍子'); }
  };
  const JUMP_IDLE = {phase: 'ready'};
  const JM_NEED_PERM = !!(typeof DeviceMotionEvent !== 'undefined' && DeviceMotionEvent.requestPermission);
  const JM_HTTP = JM_NEED_PERM && !window.isSecureContext;
  // 體感：只看「往上」的速度。先分出重力的方向，把往上的加速度累加成速度，超過門檻就是起跳。
  //   左右甩、走路晃動不會累積往上的速度；落地的撞擊只是把往下的速度抵銷掉，也不會誤判。
  const JM_V = 0.75;        // 往上的速度（公尺／秒）。真的跳約 1.5～2.5，把手機往上一頓約 1
  const JM_LAG = 70;        // 從起跳到累積夠速度大約慢這麼多毫秒，判定時還給玩家
  const jm = {g: null, v: 0, t: 0, air: 0, calm: 0, fused: false};
  const jmSense = e => {    // 偵測到起跳回 true
    const a = e.accelerationIncludingGravity, l = e.acceleration;
    if (!a || a.x == null) return false;
    let dt = (e.timeStamp - jm.t) / 1000;
    jm.t = e.timeStamp;
    if (!(dt > 0 && dt < 0.2)) { jm.v = 0; dt = 0.016; }
    const raw = [a.x, a.y, a.z];
    // 手機有陀螺儀就直接用它分好的重力；沒有（或一直回 0）就用平均慢慢追
    const lin = l && l.x != null ? [l.x, l.y, l.z] : null;
    if (lin && Math.hypot(...lin) > 0.3) jm.fused = true;
    if (lin && jm.fused) jm.g = raw.map((v, i) => v - lin[i]);
    else { const k = jm.g ? 1 - Math.exp(-dt / 1.0) : 1; jm.g = raw.map((v, i) => (jm.g ? jm.g[i] : v) * (1 - k) + v * k); }
    const gn = Math.hypot(...jm.g);
    if (gn < 4) return false;
    const up = raw.reduce((s, v, i) => s + (v - jm.g[i]) * jm.g[i], 0) / gn;     // iPhone 和 Android 的正負號相反，跟重力比就都一樣
    jm.v = (jm.v + up * dt) * Math.exp(-dt / 0.35);
    if (jm.air) {           // 在空中：等落地、站穩才接受下一次
      jm.calm = Math.abs(up) < 3.5 ? jm.calm + dt : 0;
      const ms = e.timeStamp - jm.air;
      if ((ms > 320 && jm.calm > 0.06) || ms > 620) { jm.air = 0; jm.v = 0; }
      return false;
    }
    if (jm.v < JM_V) return false;
    jm.air = e.timeStamp; jm.calm = 0;
    return true;
  };
  const doJump = (lag = 0) => {
    if (GAME !== 'jump' || !st || st.phase !== 'play' || st.beat_in == null) return;
    let beat = st.beat, left = jmLeft() + lag;
    const gone = st.period_ms - left;                  // 這一拍過了多久
    if (gone < st.late_ms && beat > 1 && !jmDone[beat - 1]) { beat--; left = -gone; }   // 剛好慢一點點：算上一拍
    else if (lag && gone < st.period_ms * 0.25) return;      // 體感：一拍剛開始的動作多半是上一跳的餘震
    if (jmDone[beat]) return;
    const ok = left <= st.judge_ms;
    jmDone[beat] = ok ? 'ok' : 'early';
    send({a: 'jump', b: beat, left: Math.round(left)});       // 附上「自己畫面上還剩幾毫秒」，網路慢也不吃虧
    buzz(18, ok ? 'jump' : 'bad');
    ME.hop();                                          // 有跳才讓角色跳一次
    const b = $('jrbtn'); if (b) pop(b);
    G.jump.render(st);
  };
  const onJumpMotion = e => {
    if (!jmSense(e)) return;
    if (st && st.phase === 'play') return doJump(JM_LAG);
    if (!st || st.phase === 'ready') {                 // 開賽前試跳：讓大家知道手機有感應到
      jmTried++; ME.hop(); buzz(18, 'jump');
      G.jump.render(st || JUMP_IDLE);
    }
  };
  const armJump = async () => {
    if (jmOn || JM_HTTP) return;
    try {
      if (JM_NEED_PERM && await DeviceMotionEvent.requestPermission() !== 'granted') throw 0;
    } catch (err) { jmDenied = true; G.jump.render(st || JUMP_IDLE); return; }
    window.addEventListener('devicemotion', onJumpMotion);
    jmOn = true;
    G.jump.render(st || JUMP_IDLE);
  };
  if (GAME === 'jump' && side && !JM_NEED_PERM) {     // Android：不用問權限，直接開
    window.addEventListener('devicemotion', onJumpMotion);
    jmOn = true;
  }
  G.jump = {
    // 開賽前就顯示「開啟體感」：iPhone 要先按一下、選允許
    prepare() { if (side) G.jump.render(JUMP_IDLE); },
    label: s => s.phase === 'play'
      ? (s.together && s.together[side || 'A'] > 1 ? `齊跳 ×${s.together[side || 'A']}！` : '跟著跳！')
      : (s.phase === 'done' ? '比賽結束' : '準備…'),
    panels(s) {
      const p = {};
      const top = Math.max(20, s.score.A, s.score.B) * 1.15;
      for (const k of ['A', 'B']) {
        let sub = `${s.size[k]} 人 · 連跳 ${s.combo[k]}`;
        if (s.together[k] > 1) sub += ` · 齊跳×${s.together[k]}`;
        if (s.phase === 'done' && s.mvp && s.mvp[k]) sub = `MVP ${s.mvp[k].name}（${s.mvp[k].pts} 分）`;
        p[k] = {big: s.score[k], bar: s.score[k] / top, sub};
      }
      return p;
    },
    render(s) {
      if (!$('jr')) {
        stage.innerHTML =
          '<div class="jr" id="jr">' +
            '<span class="jr-handle jh-l"></span><span class="jr-handle jh-r"></span>' +
            '<div class="jr-rope" id="jrarc"></div>' +
            '<div class="jr-kid" id="jrkid">🧍</div>' +
            '<div class="jr-floor"></div>' +
          '</div>' +
          '<div class="jr-hint" id="jrhint"></div>' +
          (side ? `<button type="button" class="tap-btn jr-btn ${$('panel-' + side).className.match(/team-\w+/)?.[0] || ''}" id="jrbtn">準備…</button>` : '');
        if (CROWD.length) {                             // 大螢幕：兩隊所有角色站進繩圈裡一起跳
          $('jr').appendChild($('crowd'));
          $('jrkid').remove();
          $('jr').classList.add('has-crowd');
        }
        if (ME.on) {                                    // 有角色：用自己的角色取代 emoji 小人
          $('jrkid').replaceWith(ME.el.parentNode);
          $('jr').classList.add('has-me');
        }
        if (side) {
          const jb = $('jrbtn');
          // iOS 只把 click 當成使用者手勢，權限一定要在 click 裡要
          jb.addEventListener('click', () => {
            if ((!st || st.phase !== 'play') && !jmOn && !JM_HTTP && !jmDenied) armJump();
          });
          // 比賽中按按鈕也算跳（備用）
          jb.addEventListener('pointerdown', e => {
            if (!st || st.phase !== 'play') return;
            e.preventDefault();
            doJump();
          });
        }
      }
      const hint = $('jrhint');
      const b = $('jrbtn');
      if (s.phase !== 'play') {
        $('jr').classList.remove('go', 'wait');
        if (hint) hint.textContent = s.phase === 'done' ? '時間到！'
          : !side ? '繩子要轉了…'
          : JM_HTTP ? '這個網址不能用體感，比賽時請按按鈕跳'
          : jmDenied ? '動作權限被拒絕：比賽時請按按鈕跳，或關掉分頁重開連結再開啟'
          : jmTried ? `感應到了 ✓（試跳 ${jmTried} 下）就是這樣跳！`
          : jmOn ? '體感已開啟！現在可以先試跳一下' : '先按「開啟體感」→ 選「允許」';
        if (b) {
          const canArm = s.phase !== 'done' && !jmOn && !JM_HTTP && !jmDenied;
          b.disabled = !canArm;
          b.textContent = s.phase === 'done' ? '結束' : (canArm ? '開啟體感' : '等開始');
        }
        return;
      }
      jmShown = null;
      jmPaint();
    },
    tick(now) {
      if (!st || st.phase !== 'play') return;
      const left = Math.max(0, at(st.beat_in) - now);
      const p = st.period_ms ? 1 - left / st.period_ms : 0;
      const arc = $('jrarc');
      if (arc) {
        const foot = p > 0.55;
        arc.style.transform = `scaleY(${(1 - p * 2).toFixed(3)})`;
        arc.classList.toggle('front', foot);
      }
      if ($('jr')) jmPaint();
      if (side && jmCued !== st.beat && jmWindow()) { jmCued = st.beat; if (window.sfx) sfx.play('tick'); }      // 該跳了：滴一聲，不用一直盯著螢幕
    },
  };
"""

    def __init__(self, rnd, hub):
        super().__init__(rnd, hub)
        self.score = {"A": 0.0, "B": 0.0}
        self.jumps = {"A": 0, "B": 0}
        self.together = {"A": 0, "B": 0}
        self.combo_user: dict[int, int] = {}
        self.pts_user: dict[int, int] = {}
        self.beat = 0
        self.period = self.PERIOD_START
        self.beat_end = 0.0
        self.jumped: set[int] = set()
        self.last = (0, 0.0, self.PERIOD_START, set())      # 上一拍：編號、結束時間、長度、跳過的人（還沒結算）

    def _add(self, side: str, raw: float) -> None:
        self.score[side] += raw / self.size[side]

    def combo_team(self, side: str) -> int:
        vals = [self.combo_user.get(uid, 0) for uid, s in self.sides.items() if s == side]
        return max(vals, default=0)

    def mvp(self):
        out = {}
        for side in "AB":
            best = max(((n, uid) for uid, n in self.pts_user.items() if self.sides.get(uid) == side), default=None)
            out[side] = {"name": self.names[best[1]], "pts": best[0]} if best else None
        return out

    def public(self):
        now = self.now()
        beat_in = None if self.phase != "play" else max(0, int((self.beat_end - now) * 1000))
        d = {
            "score": {s: round(self.score[s]) for s in "AB"},
            "jumps": self.jumps,
            "combo": {s: self.combo_team(s) for s in "AB"},
            "together": self.together,
            "size": self.size,
            "beat": self.beat,
            "period_ms": int(self.period * 1000),
            "window_ms": int(self.period * self.WINDOW * 1000),
            "judge_ms": int(self.period * self.JUDGE * 1000),
            "late_ms": int(self.LATE * 1000),
            "beat_in": beat_in,
        }
        if self.phase == "done":
            d["mvp"] = self.mvp()
        return d

    def handle(self, side, data):
        if data.get("a") != "jump" or self.phase != "play" or self.uid is None:
            return
        uid, now = self.uid, self.now()
        beat, end, period, jumped = self.beat, self.beat_end, self.period, self.jumped
        if data.get("b") == self.last[0] and beat > 1:       # 上一拍的跳躍，路上花了點時間才到
            beat, end, period, jumped = self.last
        if uid in jumped or now > end + self.GRACE:
            return
        # 以玩家自己畫面上的時間為準（看到的和送出的都會慢，加起來最多補 0.6 秒）
        left = end - now
        try:
            left = min(max(float(data["left"]) / 1000, left), left + 0.6)
        except (KeyError, TypeError, ValueError):
            pass
        if left < -self.LATE:
            return
        jumped.add(uid)
        self.count_act(uid)                     # 太早跳也算有跳（角色要跳起來）
        if left > period * self.JUDGE + 0.01:
            self.combo_user[uid] = 0
            return
        c = self.combo_user.get(uid, 0) + 1
        self.combo_user[uid] = c
        pts = min(c, self.COMBO_CAP)
        self.pts_user[uid] = self.pts_user.get(uid, 0) + pts
        self.jumps[side] += 1
        self._add(side, pts)

    def _resolve_beat(self, jumped: set[int]) -> None:
        for uid in self.sides:
            if uid not in jumped:
                self.combo_user[uid] = 0
        for side in "AB":
            members = [u for u, s in self.sides.items() if s == side]
            if members and all(u in jumped for u in members):
                self.together[side] += 1
                self._add(side, self.TOGETHER * self.together[side] * len(members))
            else:
                self.together[side] = 0
        self.dirty = True

    async def run(self):
        await self.countdown()
        end = self.now() + self.DURATION
        t = 0.0
        await self.set_phase("play", self.DURATION)
        while self.now() < end:
            t = min(1.0, 1.0 - max(0.0, end - self.now()) / self.DURATION)
            self.period = self.PERIOD_START + (self.PERIOD_END - self.PERIOD_START) * t
            self.beat += 1
            self.jumped = set()
            self.beat_end = self.now() + self.period
            await self.push()
            if self.beat > 1:                   # 先等一下還在路上的，再結算上一拍
                await self.wait(lambda: False, self.GRACE)
                self._resolve_beat(self.last[3])
            remain = self.beat_end - self.now()
            if remain > 0:
                await self.wait(lambda: False, remain)
            self.last = (self.beat, self.beat_end, self.period, self.jumped)
        await self.wait(lambda: False, self.GRACE)
        self._resolve_beat(self.last[3])
        self.score = {s: round(self.score[s]) for s in "AB"}
        await self.set_phase("done")

    def outcome(self):
        a, b = int(self.score["A"]), int(self.score["B"])
        return winner(a, b), a, b, f"{a} 分 : {b} 分（跳過 {self.jumps['A']} : {self.jumps['B']}）"

"""全員賽：聲音模仿大賽。

流程：輪盤抽一位出題者 → 出題者錄一段聲音 → 大家輪流模仿（每一輪大螢幕先播題目，再換那個人錄，
錄完馬上在大螢幕公布相似度；出題者最後一個）→ 依模仿度排名發點數
（第 1 名 1500、第 2 名 1400…每名少 100，最少 100；同分同名次同點數）。
主持人可以按「跳過等待」直接進到下一步。

相似度（手機抽特徵、伺服器比對）：
1. 手機把錄音轉成 16kHz，每 25 毫秒一格，記下音色（MFCC 第 1～12 維）、音量、音高。
   先用最安靜的幾格估計現場的背景雜音扣掉，再裁掉頭尾沒聲音的部分。
2. 每段錄音各自減掉自己的平均（CMN），抵消不同手機麥克風的差異；加上前後格的變化量，咬字才分得清楚。
3. 用 DTW 把快慢不同的兩段對齊。大聲的格子才算數，停頓、雜音的份量很小；一邊有聲音一邊沒有要扣分（節奏）。
4. 沿著對齊的結果比音高的起伏（先扣掉兩個人的音高差，男生學女生不吃虧），佔 35%。抓不到音高就只比音色。
5. 距離換成 0～100 分。參數用合成的人聲、怪叫加上雜音調過：同一句話不同人多半 60～95 分，不同句子多半 10 分上下。
"""

import asyncio
import math
import random
import secrets

import db
from pk.base import SoloGame

# ---------------- 相似度 ----------------
HOP_SEC = 0.025       # 一格幾秒（要跟前端 VX.HOP 一致）
SCORE_MID = 0.56      # 距離 = 這個值時 50 分
SCORE_SLOPE = 0.08    # 越小 → 分數對距離越敏感
PITCH_WEIGHT = 0.35   # 音高起伏佔的比例
PITCH_CAP = 5.0       # 音高差幾個半音以上就算完全不像
DELTA = 1.5           # 前後格變化量的份量
MIN_FRAMES = 10       # 有聲音的格數少於這個（約 0.25 秒）當作沒錄到


def _prep(x):
    """每格 → (單位向量, 份量 0.15～1, 音高)。"""
    n = len(x)
    w = [min(1.0, max(0.15, (r[12] + 25) / 15)) for r in x]
    tot = sum(w)
    mu = [sum(w[i] * x[i][j] for i in range(n)) / tot for j in range(12)]
    c = [[r[j] - mu[j] for j in range(12)] for r in x]
    out = []
    for i in range(n):
        a, b = c[max(0, i - 2)], c[min(n - 1, i + 2)]
        v = [c[i][j] + (b[j] - a[j]) * DELTA for j in range(12)]
        norm = math.sqrt(sum(t * t for t in v)) or 1e-9
        out.append([t / norm for t in v])
    return out, w, [r[13] for r in x]


def dtw_distance(a, b) -> float:
    (va, wa, pa), (vb, wb, pb) = _prep(a), _prep(b)
    n, m = len(a), len(b)
    inf = float("inf")
    reach = max(8, 0.3 * max(n, m))          # 只在對角線附近找，不會把整句硬拉成別句
    prev, back = [0.0] + [inf] * m, []
    for i in range(1, n + 1):
        cur, step = [inf] * (m + 1), bytearray(m + 1)
        v, w, mid = va[i - 1], wa[i - 1], i * m / n
        for j in range(max(1, int(mid - reach)), min(m, int(mid + reach)) + 1):
            u = wb[j - 1]
            cost = abs(w - u) + min(w, u) * (1.0 - sum(map(float.__mul__, v, vb[j - 1])))
            diag, up, left = prev[j - 1] + 2 * cost, prev[j] + cost, cur[j - 1] + cost
            if diag <= up and diag <= left:
                cur[j] = diag
            elif up <= left:
                cur[j], step[j] = up, 1
            else:
                cur[j], step[j] = left, 2
        back.append(step)
        prev = cur
    # 沿著最佳路徑走回來：算總份量、收集兩邊都有音高的格子
    i, j, total, gaps = n, m, 0.0, []
    while i > 0 and j > 0:
        k = back[i - 1][j]
        total += max(wa[i - 1], wb[j - 1]) * (1 if k else 2)
        if pa[i - 1] and pb[j - 1] and min(wa[i - 1], wb[j - 1]) > 0.3:
            gaps.append(pa[i - 1] - pb[j - 1])
        if k != 2:
            i -= 1
        if k != 1:
            j -= 1
    d = prev[m] / max(total, 1e-9)
    if len(gaps) >= 10:
        mid = sorted(gaps)[len(gaps) // 2]
        pitch = sum(min(abs(g - mid), PITCH_CAP) for g in gaps) / len(gaps) / PITCH_CAP
        d = d * (1 - PITCH_WEIGHT) + pitch * PITCH_WEIGHT
    ratio = max(n, m) / min(n, m)            # 長度差太多（例如只講半句）再加距離
    return d + min(0.4, 0.5 * max(0.0, ratio - 1.35))


def similarity(ref, imit) -> float:
    """0～100 分。"""
    if len(ref) < MIN_FRAMES or len(imit) < MIN_FRAMES:
        return 0.0
    return round(100 / (1 + math.exp((dtw_distance(ref, imit) - SCORE_MID) / SCORE_SLOPE)), 1)


def check_feats(feats) -> list | None:
    """前端送來的特徵：最多 10 秒、每格 14 個數字（12 維 MFCC、音量、音高）。"""
    if not isinstance(feats, list) or not (MIN_FRAMES <= len(feats) <= 400):
        return None
    out = []
    for row in feats:
        if not isinstance(row, list) or len(row) != 14:
            return None
        try:
            r = [float(v) for v in row]
        except (TypeError, ValueError):
            return None
        if not all(math.isfinite(v) and abs(v) < 1e4 for v in r):
            return None
        out.append(r)
    return out


class VoiceGame(SoloGame):
    key = "voice"
    title = "🎙 聲音模仿大賽"
    description = "輪盤抽一人出題（主持人也可以指定），大家輪流模仿那段聲音（出題者最後），大螢幕馬上公布每個人的相似度，越像名次越前：第 1 名 +1500，每名少 100。"
    order = 10
    CLIP_SEC = 5
    SETTING = {"attr": "CLIP_SEC", "label": "錄音長度（秒）", "fmt": "錄 {} 秒", "default": 5, "min": 3, "max": 10}

    FIRST_PRIZE = 1500
    STEP = 100
    MIN_PRIZE = 100
    SPIN = 6.0             # 輪盤轉幾秒
    RECORD_TIME = 25.0     # 出題時間
    TURN_TIME = 20.0       # 輪到的人：題目播完後，有這麼多秒可以錄
    LISTEN_PAD = 1.0       # 大螢幕播完題目後，再等一下才換人錄
    SCORE_SHOW = 4.5       # 錄完：大螢幕公布這個人的相似度幾秒
    REVEAL = 36.0          # 公布排名＋大家重聽
    SHOW_SEC = 8.2         # 其中前面這幾秒：大螢幕從第 3 名公布到第 1 名，之後才出現排行榜（_scenes.html 的 SHOW.list）
    IMIT_EXTRA = 1.5       # 模仿最長 = 題目長度 + 這麼多秒（不超過 CLIP_SEC）
    GRACE = 4.0            # 時間到後再等上傳
    MAX_SPINS = 3          # 抽到的人沒出題就重抽，最多抽幾次

    def __init__(self, rnd, hub):
        super().__init__(rnd, hub)
        self.wheel: list[int] = []
        self.pick = 0
        self.spins = 0
        self.questioner: int | None = None
        self.fixed: int | None = None             # 主持人指定的出題者：第一次輪盤一定停在他（沒出題才改用抽的）
        self.prompt: dict | None = None
        self.expected: list[int] = []
        self.imits: dict[int, dict] = {}          # uid -> {clip, score}（pending = 計算中）
        self.order: list[int] = []                # 輪流模仿的順序（出題者最後）
        self.turn = -1
        self.current: int | None = None           # 現在輪到誰
        self.listen_end = 0.0                     # 這一輪：大螢幕播題目播到什麼時候
        self.last: dict | None = None             # 剛錄完的人（公布相似度用）
        self.clips: dict[str, bytes] = {}
        self.ranking: list[dict] = []
        self.skipping = False
        self.sending: set[asyncio.Task] = set()

    def skip(self) -> None:
        """主持人按「跳過等待」：結束目前這個階段。"""
        self.skipping = True
        self.mark()

    async def _stage(self, phase: str, seconds: float, done=lambda: False) -> None:
        self.skipping = False
        await self.set_phase(phase, seconds)
        await self.wait(lambda: self.skipping or done(), seconds + self.GRACE)

    def host_status(self) -> str:
        done = sum(1 for v in self.imits.values() if not v.get("pending"))
        return {"roulette": "🎡 輪盤抽出題者", "record": f"🎙 {self.names.get(self.questioner, '')} 出題中",
                "imitate": f"🦜 輪到 {self.names.get(self.current, '')} 模仿（{self.turn + 1}/{len(self.order)}）",
                "score": f"📊 公布 {self.names.get(self.current, '')} 的相似度（{done} 人完成）",
                "reveal": "🏆 公布排行榜中"}.get(self.phase) or super().host_status()

    def _clip(self, wav: bytes) -> str:
        cid = secrets.token_urlsafe(8)
        self.clips[cid] = wav
        return cid

    def public(self):
        d = {
            "clip_sec": self.CLIP_SEC, "imit_sec": self.imit_sec(),
            "first": self.FIRST_PRIZE, "step": self.STEP,
            "wheel": [self.names[u] for u in self.wheel], "pick": self.pick, "spin": self.spins,
            "questioner": self.questioner,
            "questioner_name": self.names.get(self.questioner, "") if self.questioner else "",
            "prompt_ok": self.prompt is not None,
            "need": len(self.expected),
            "done_n": sum(1 for v in self.imits.values() if not v.get("pending")),
            "imitated": [u for u, v in self.imits.items() if not v.get("pending")],
            "turn": self.turn, "turns": len(self.order),
            "order_left": self.order[self.turn + 1:] if self.turn >= 0 else self.order[:],     # 還沒輪到的人
            "current": self.current, "current_name": self.names.get(self.current, "") if self.current else "",
            # 到目前為止的分數（大螢幕角色名字下面顯示）
            "scores": {str(u): v["score"] for u, v in self.imits.items() if not v.get("pending")},
        }
        if self.phase == "imitate":
            d["listen_in"] = max(0, int((self.listen_end - self.now()) * 1000))     # 幾毫秒後題目播完、換人錄
        if self.phase == "score":
            d["last"] = self.last
        if self.phase in ("imitate", "reveal") and self.prompt:
            d["prompt_clip"] = self.prompt["clip"]
        if self.phase == "reveal":
            d["ranking"] = self.ranking
            gone = self.REVEAL - (self.phase_end - self.now())
            d["reveal_in"] = max(0, int((self.SHOW_SEC - gone) * 1000)) if self.ranking else 0      # 幾毫秒後公布完
        return d

    def handle(self, side, data):
        # 手機開始錄音時送 {a: 'rec'}：大螢幕讓那個人的角色唱歌
        if data.get("a") == "rec" and self.phase in ("record", "imitate") and self.uid is not None \
                and (self.phase == "record" or self.uid == self.current):
            self.count_act(self.uid)
        # 錄音中的音量（0～100，-1 = 錄完）：轉給大螢幕，LED 的音波跟著真的聲音跳
        elif data.get("a") == "lv" and self.phase in ("record", "imitate") and self.uid is not None \
                and (self.phase == "record" or self.uid == self.current):
            try:
                v = max(-1, min(100, int(data.get("v"))))
            except (TypeError, ValueError):
                return
            task = asyncio.create_task(self.hub.to_screen({"type": "lv", "round": self.round_id, "uid": self.uid, "v": v}))
            self.sending.add(task)
            task.add_done_callback(self.sending.discard)

    async def submit(self, uid: int, role: str, wav: bytes, feats) -> str | None:
        if uid not in self.sides:
            return "你不是這場的玩家。"
        feats = check_feats(feats)
        if feats is None:
            return "沒有錄到有效的聲音，再錄一次。"
        if role == "prompt":
            if self.phase != "record":
                return "現在不是出題時間。"
            if uid != self.questioner:
                return "這場不是由你出題。"
            if self.prompt is not None:
                return "題目已經送出了。"
            # 題目長度（16kHz、16 位元單聲道 → 每秒 32000 位元組）：大螢幕每一輪播題目要等多久
            self.prompt = {"clip": self._clip(wav), "feats": feats, "sec": max(0.5, (len(wav) - 44) / 32000)}
        elif role == "imitate":
            if self.phase != "imitate":
                return "現在不是模仿時間。"
            if uid != self.current:
                return "還沒輪到你，等一下喔。"
            if uid in self.imits:
                return "只能模仿一次喔。"
            self.imits[uid] = {"pending": True}
            score = await asyncio.to_thread(similarity, self.prompt["feats"], feats)
            self.imits[uid] = {"clip": self._clip(wav), "score": score}
        else:
            return "動作不正確。"
        self.mark()
        return None

    def imit_sec(self) -> int:
        """模仿可以錄多久：題目長度 + 1.5 秒（題目只有 3 秒就不用等滿 10 秒）。"""
        if not self.prompt:
            return self.CLIP_SEC
        sec = len(self.prompt["feats"]) * HOP_SEC + self.IMIT_EXTRA
        return max(2, min(self.CLIP_SEC, math.ceil(sec)))

    def _rank(self):
        rows = sorted(((v["score"], u) for u, v in self.imits.items() if not v.get("pending")), reverse=True)
        out, prev, rank = [], None, 0
        for i, (score, u) in enumerate(rows, start=1):
            if score != prev:
                rank, prev = i, score
            award = max(self.MIN_PRIZE, self.FIRST_PRIZE - self.STEP * (rank - 1))
            out.append({"uid": u, "name": self.names[u], "score": score, "rank": rank, "award": award,
                        "clip": self.imits[u]["clip"]})
        self.ranking = out

    async def run(self):
        await self.countdown()
        tried: set[int] = set()
        while self.prompt is None and self.spins < self.MAX_SPINS:
            pool = [u for u in self.online() if u not in tried] or [u for u in self.sides if u not in tried]
            if not pool:
                break
            if self.fixed is not None and self.fixed not in tried and self.fixed not in pool:
                pool.append(self.fixed)              # 指定的人沒開頁面也照樣放上輪盤
            self.wheel = pool[:]
            random.shuffle(self.wheel)
            want = self.fixed if self.fixed is not None and self.fixed not in tried else None
            self.pick = self.wheel.index(want) if want is not None else random.randrange(len(self.wheel))
            self.questioner = self.wheel[self.pick]
            tried.add(self.questioner)
            self.spins += 1
            await self.set_phase("roulette", self.SPIN)
            await asyncio.sleep(self.SPIN + 0.6)
            await self._stage("record", self.RECORD_TIME, lambda: self.prompt is not None)
        if self.prompt is not None:
            on = set(self.online())
            self.expected = [u for u in self.sides if u in on or u == self.questioner]   # 出題者也要模仿
            others = [u for u in self.expected if u != self.questioner]
            random.shuffle(others)
            self.order = others + [self.questioner]                                   # 出題者最後一個
            for i, u in enumerate(self.order):
                if u != self.questioner and u not in self.online():                      # 中途離線：跳過
                    continue
                self.turn, self.current, self.last = i, u, None
                listen = self.prompt["sec"] + self.LISTEN_PAD
                self.listen_end = self.now() + listen
                done = lambda u=u: u in self.imits and not self.imits[u].get("pending")
                await self._stage("imitate", listen + self.TURN_TIME, done)
                if self.imits.get(u, {}).get("pending"):
                    await self.wait(done, 6)                                              # 還在算分數：等一下
                r = self.imits.get(u)
                self.last = {"uid": u, "name": self.names[u],
                             "score": r["score"] if r and not r.get("pending") else None}
                self.skipping = False                                                   # 公布分數：剛好 SCORE_SHOW 秒（不用等上傳）
                await self.set_phase("score", self.SCORE_SHOW)
                await self.wait(lambda: self.skipping, self.SCORE_SHOW)
            self.current = None
        self._rank()
        await self._stage("reveal", self.REVEAL)

    def awards(self):
        if self.prompt is None:
            return [], "沒有人出題，本輪結束"
        rows = [(r["uid"], r["award"], f"{self.title} 第 {r['rank']} 名（{r['score']} 分）") for r in self.ranking]
        if not self.ranking:
            return rows, f"{self.names[self.questioner]} 出題，但沒有人模仿"
        top = self.ranking[0]
        return rows, f"🥇 {top['name']} 模仿度 {top['score']} 分！共 {len(self.ranking)} 人模仿"

    CLIENT_JS = r"""
  // ---- 聲音模仿大賽：輪盤 → 出題 → 輪流模仿（每人錄完馬上公布相似度）→ 排名 ----
  const VX = {
    SR: 16000, N: 512, HOP: 400,         // 一格 25 毫秒（伺服器的 HOP_SEC）
    resample(pcm, from) {
      if (from === VX.SR) return pcm;
      const r = from / VX.SR, n = Math.floor(pcm.length / r), out = new Float32Array(n);
      for (let i = 0; i < n; i++) {
        const s = Math.floor(i * r), e = Math.max(s + 1, Math.floor((i + 1) * r));
        let a = 0; for (let j = s; j < e; j++) a += pcm[j];
        out[i] = a / (e - s);
      }
      return out;
    },
    power(re) {                           // 512 點 FFT → 能量頻譜
      const N = VX.N, im = new Float32Array(N);
      for (let i = 1, j = 0; i < N; i++) {
        let b = N >> 1; for (; j & b; b >>= 1) j ^= b; j ^= b;
        if (i < j) { const t = re[i]; re[i] = re[j]; re[j] = t; }
      }
      for (let len = 2; len <= N; len <<= 1) {
        const h = len >> 1, an = -2 * Math.PI / len;
        for (let k = 0; k < h; k++) {
          const wr = Math.cos(an * k), wi = Math.sin(an * k);
          for (let i = k; i < N; i += len) {
            const j = i + h, xr = re[j] * wr - im[j] * wi, xi = re[j] * wi + im[j] * wr;
            re[j] = re[i] - xr; im[j] = im[i] - xi; re[i] += xr; im[i] += xi;
          }
        }
      }
      const p = new Float32Array(N / 2 + 1);
      for (let i = 0; i <= N / 2; i++) p[i] = re[i] * re[i] + im[i] * im[i];
      return p;
    },
    // 音高（半音）：自相關，抓不到（氣音、雜音）回 0
    pitch(pcm, mid) {
      const W = 640, hi = 240, lo = 16, s = mid - (W + hi >> 1);      // 約 67～1000 Hz
      if (s < 0 || s + W + hi > pcm.length) return 0;
      const c = new Float32Array(hi + 2);
      let e0 = 1e-9, best = 0;
      for (let i = 0; i < W; i += 2) e0 += pcm[s + i] * pcm[s + i];
      for (let l = lo - 1; l <= hi; l++) {
        let x = 0, e = 1e-9;
        for (let i = 0; i < W; i += 2) { const b = pcm[s + i + l]; x += pcm[s + i] * b; e += b * b; }
        c[l] = x / Math.sqrt(e0 * e);
        if (l >= lo && l < hi && c[l] > best) best = c[l];
      }
      if (best < 0.6) return 0;
      for (let l = lo; l < hi; l++) if (c[l] >= best * 0.9 && c[l] >= c[l - 1] && c[l] >= c[l + 1]) {
        const d = c[l - 1] - 2 * c[l] + c[l + 1], f = d ? l + (c[l - 1] - c[l + 1]) / (2 * d) : l;
        return 12 * Math.log2(VX.SR / f / 55) + 12;
      }
      return 0;
    },
    // 每格 14 個數字：音色（MFCC 1～12）、音量（dB，最大聲 = 0）、音高（半音，0 = 沒有）
    features(pcm) {
      const N = VX.N, B = 26, K = N / 2 + 1, mel = f => 1127 * Math.log(1 + f / 700), inv = m => 700 * (Math.exp(m / 1127) - 1);
      const edge = [...Array(B + 2)].map((_, i) => inv(mel(90) + (mel(7200) - mel(90)) * i / (B + 1)) * N / VX.SR);
      const bands = [], rms = [];
      for (let i = 0; i + N <= pcm.length; i += VX.HOP) {
        const x = new Float32Array(N); let a = 0;
        for (let j = 0; j < N; j++) { const v = pcm[i + j]; a += v * v; x[j] = (v - 0.95 * (i + j ? pcm[i + j - 1] : 0)) * (0.5 - 0.5 * Math.cos(2 * Math.PI * j / (N - 1))); }
        const p = VX.power(x), b = new Float32Array(B);
        for (let k = 1; k < K; k++) for (let m = 0; m < B; m++) if (k > edge[m] && k < edge[m + 2]) b[m] += p[k] * (k < edge[m + 1] ? (k - edge[m]) / (edge[m + 1] - edge[m]) : (edge[m + 2] - k) / (edge[m + 2] - edge[m + 1]));
        bands.push(b); rms.push(Math.sqrt(a / N));
      }
      const peak = Math.max(0, ...rms);
      // 背景雜音：拿最安靜的那幾格估計，每個頻帶扣掉（整段都在出聲就不扣）
      const order = rms.map((v, i) => [v, i]).sort((a, b) => a[0] - b[0]);
      const quiet = order.slice(0, Math.max(3, Math.floor(rms.length * 0.15))).filter(q => q[0] < peak * 0.35);
      const noise = new Float32Array(B);
      if (quiet.length >= 3) for (const [, i] of quiet) for (let m = 0; m < B; m++) noise[m] += bands[i][m] / quiet.length;
      let top = 1e-12;
      const clean = bands.map(b => { let s = 0; const o = b.map((v, m) => { const c = Math.max(v - 1.6 * noise[m], v * 0.03); s += c; return c; }); o.sum = s; if (s > top) top = s; return o; });
      const db = clean.map(c => 10 * Math.log10(c.sum / top + 1e-9));
      const sm = db.map((v, i) => Math.min(v, Math.max(db[i - 1] ?? -90, db[i + 1] ?? -90)));      // 單獨一格的雜音不算開頭
      let s = 0, e = db.length - 1;
      while (s < e && sm[s] < -22) s++;
      while (e > s && sm[e] < -22) e--;
      let pk = 0; for (const c of clean) for (const v of c) if (v > pk) pk = v;
      const feats = [], pit = [];
      for (let i = s; i <= e; i++) pit.push(db[i] > -25 ? VX.pitch(pcm, i * VX.HOP + N / 2) : 0);
      for (let i = s; i <= e; i++) {
        const l = clean[i].map(v => Math.log(Math.max(v, pk * 1e-4)));
        const row = [];
        for (let c = 1; c <= 12; c++) { let v = 0; for (let m = 0; m < B; m++) v += l[m] * Math.cos(Math.PI * c * (m + 0.5) / B); row.push(v); }
        const w = [-2, -1, 0, 1, 2].map(k => pit[i - s + k]).filter(v => v).sort((a, b) => a - b);        // 中位數：去掉偶爾抓錯八度的格
        row.push(db[i], pit[i - s] && w.length >= 3 ? w[w.length >> 1] : 0);
        feats.push(row.map(v => Math.round(v * 100) / 100));
      }
      return {feats, peak};
    },
    wav(pcm) {
      const n = pcm.length, buf = new ArrayBuffer(44 + n * 2), v = new DataView(buf);
      const w = (o, s) => { for (let i = 0; i < s.length; i++) v.setUint8(o + i, s.charCodeAt(i)); };
      w(0, 'RIFF'); v.setUint32(4, 36 + n * 2, true); w(8, 'WAVE'); w(12, 'fmt ');
      v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true);
      v.setUint32(24, VX.SR, true); v.setUint32(28, VX.SR * 2, true); v.setUint16(32, 2, true); v.setUint16(34, 16, true);
      w(36, 'data'); v.setUint32(40, n * 2, true);
      for (let i = 0; i < n; i++) { const s = Math.max(-1, Math.min(1, pcm[i])); v.setInt16(44 + i * 2, s < 0 ? s * 0x8000 : s * 0x7fff, true); }
      let str = ''; const u8 = new Uint8Array(buf);
      for (let i = 0; i < u8.length; i += 0x8000) str += String.fromCharCode.apply(null, u8.subarray(i, i + 0x8000));
      return btoa(str);
    },
  };
  const VO_ME = +(document.getElementById('arena').dataset.uid || 0) || null;
  const VO_IDLE = {phase: 'ready', imitated: [], need: 0, done_n: 0, wheel: []};
  const VO_COLORS = ['#e63946', '#f7c948', '#2ec4b6', '#4d7cff', '#ff8c42', '#8a5cf6', '#5dfc8d', '#ff5fa2'];
  let voCtx = null, voStream = null, voRec = null, voBusy = false, voMsg = '', voSent = {}, voView = '', voPhase = null, voSpun = 0, voTurn = -1;
  const voCache = {};
  const voAudio = async () => {
    if (!voCtx) voCtx = new (window.AudioContext || window.webkitAudioContext)();
    if (voCtx.state !== 'running') await voCtx.resume();
  };
  const voMic = async () => {
    await voAudio();
    if (!voStream) voStream = await navigator.mediaDevices.getUserMedia(
      {audio: {echoCancellation: false, noiseSuppression: false, autoGainControl: true}});
  };
  let voShowT = 0;
  const voRender = () => G.voice.render(st || VO_IDLE);
  const voRecord = maxSec => new Promise(resolve => {
    const src = voCtx.createMediaStreamSource(voStream);
    const proc = voCtx.createScriptProcessor(4096, 1, 1);
    const chunks = [];
    let done = false, tm = null, heard = false, quiet = 0, floor = 1, top = 0;
    proc.onaudioprocess = e => {
      const d = e.inputBuffer.getChannelData(0);
      chunks.push(new Float32Array(d));
      let a = 0; for (let i = 0; i < d.length; i += 8) a += d[i] * d[i];
      const rms = Math.sqrt(a / (d.length / 8));
      const lv = $('volevel'); if (lv) lv.style.width = Math.min(100, rms * 400) + '%';
      if (!done) send({a: 'lv', v: Math.round(Math.min(100, Math.sqrt(rms) * 190))});       // 大螢幕的音波
      // 講完自動停：聽到聲音之後，連續安靜 1.2 秒就結束（不用等滿秒數）
      // 「安靜」是跟現場比：派對很吵也停得下來，講話小聲也聽得到
      floor = Math.min(floor, Math.max(rms, 0.002)); top = Math.max(top, rms);
      if (rms > Math.max(0.01, floor * 1.8, top * 0.15)) { if (rms > floor * 3 || rms > 0.05) heard = true; quiet = 0; }
      else if (heard && (quiet += d.length / voCtx.sampleRate) > 1.2) stop();
    };
    src.connect(proc); proc.connect(voCtx.destination);
    const stop = () => {
      if (done) return;
      done = true; clearTimeout(tm); voRec = null; send({a: 'lv', v: -1});
      proc.disconnect(); src.disconnect();
      const lv = $('volevel'); if (lv) lv.style.width = '0%';
      const n = chunks.reduce((a, c) => a + c.length, 0), pcm = new Float32Array(n);
      let o = 0; for (const c of chunks) { pcm.set(c, o); o += c.length; }
      resolve(pcm);
    };
    tm = setTimeout(stop, maxSec * 1000);
    voRec = {stop, t0: performance.now(), max: maxSec};
  });
  const voTake = async role => {
    if (voBusy || voSent[role]) return;
    voBusy = true; voMsg = '';
    try { await voMic(); } catch (e) {
      voBusy = false; voMsg = '麥克風打不開：請允許使用麥克風，或關掉分頁重開連結'; voRender(); return;
    }
    buzz(20, 'blip');
    send({a: 'rec'}); ME.loop(11);                     // 大螢幕／自己的角色開始唱
    const pending = voRecord(role === 'imitate' ? (st.imit_sec || st.clip_sec || 5) : ((st && st.clip_sec) || 5));
    voRender();
    const pcm = await pending;
    ME.loop(6);
    voMsg = '分析中…'; voRender();
    const p16 = VX.resample(pcm, voCtx.sampleRate);
    const f = VX.features(p16);
    if (f.peak < 0.01 || f.feats.length < 10) {
      voBusy = false; voMsg = '沒錄到聲音，再錄一次（靠近麥克風大聲一點）'; voRender(); return;
    }
    let pk = 0; for (let i = 0; i < p16.length; i++) pk = Math.max(pk, Math.abs(p16[i]));
    const gain = pk > 0 ? Math.min(8, 0.9 / pk) : 1;          // 播放用：把音量拉到差不多大聲
    for (let i = 0; i < p16.length; i++) p16[i] *= gain;
    try {
      const r = await fetch('/pk/voice', {method: 'POST',
        headers: {'Content-Type': 'application/json', 'ngrok-skip-browser-warning': '1'},
        body: JSON.stringify({t: q, round: ROUND, role, wav: VX.wav(p16), feats: f.feats})});
      const j = await r.json().catch(() => ({}));
      if (r.ok && !j.error) {
        voSent[role] = true;
        voMsg = role === 'prompt' ? '題目送出 ✓'
          : (j.score != null ? `送出 ✓ 相似度 ${(+j.score).toFixed(1)}%` : '送出 ✓');
        buzz(30, 'coin');
      } else voMsg = j.error || '上傳失敗，再試一次';
    } catch (e) { voMsg = '上傳失敗，再試一次'; }
    voBusy = false; voRender();
  };
  const voPlay = async clip => {
    if (!clip) return;
    try {
      await voAudio();
      let buf = voCache[clip];
      if (!buf) {
        const r = await fetch(`/pk/clip/${ROUND}/${clip}`, {headers: {'ngrok-skip-browser-warning': '1'}});
        if (!r.ok) throw 0;
        buf = voCache[clip] = await voCtx.decodeAudioData(await r.arrayBuffer());
      }
      const s = voCtx.createBufferSource(); s.buffer = buf; s.connect(voCtx.destination); s.start();
      if (BIG) {                                         // 大螢幕重播：那個人在舞台上跟著唱
        const d = buf.getChannelData(0), n = Math.ceil(buf.duration * 30), w = Math.floor(d.length / n), env = [];
        for (let i = 0; i < n; i++) { let a = 0; for (let j = 0; j < w; j += 4) a += d[i * w + j] ** 2; env.push(Math.min(1, Math.sqrt(Math.sqrt(a / (w / 4))) * 1.6)); }
        const r = (st.ranking || []).find(x => x.clip === clip);
        BIG.playing(r ? r.uid : st.questioner, env, buf.duration);
      }
    } catch (e) { voMsg = '播放失敗，再按一次'; voRender(); }
  };
  const voBtn = (act, text, cls = '', extra = '') =>
    `<button type="button" class="vo-btn ${cls}" data-act="${act}" ${extra}>${text}</button>`;
  // 輪盤：每一格一個名字，轉到抽中的那格停在上方指針
  const voSpin = s => {
    const box = $('vowheelbox'), n = s.wheel.length;
    if (!n) return;
    box.hidden = false;
    const seg = 360 / n;
    const grad = s.wheel.map((_, i) => `${VO_COLORS[i % VO_COLORS.length]} ${i * seg}deg ${(i + 1) * seg}deg`).join(',');
    box.innerHTML = '<div class="vo-pointer">▼</div><div class="vo-wheel" id="vowheel"></div>';
    const wh = $('vowheel');
    wh.style.background = `conic-gradient(${grad})`;
    wh.innerHTML = s.wheel.map((name, i) =>
      `<span style="transform: rotate(${i * seg + seg / 2 - 90}deg)"><b>${esc(name)}</b></span>`).join('');
    const target = 360 * 6 - (s.pick * seg + seg / 2);
    const left = Math.max(0, at(st.ends_in) - performance.now());
    wh.style.transform = `rotate(${target}deg)`;
    if (left < 400) return;
    // 用 animate() 而不是 CSS transition：大螢幕畫輪盤的當下，外框可能還是 display:none（data-phase 晚一步才變 roulette），
    // transition 在看不見的元素上不會播，會直接跳到結果
    wh.animate([{transform: 'rotate(0deg)'}, {transform: `rotate(${target}deg)`}],
               {duration: left, easing: 'cubic-bezier(.15, .65, .12, 1)'});
    let last = -1;
    const clicker = setInterval(() => {   // 指針滴答聲
      const m = getComputedStyle(wh).transform;
      if (m === 'none') return;
      const [a, b] = m.slice(7, -1).split(',').map(Number);
      const deg = ((Math.atan2(b, a) * 180 / Math.PI) + 360) % 360, k = Math.floor(deg / seg);
      if (k !== last) { last = k; if (window.sfx) sfx.play('tick'); }
    }, 30);
    setTimeout(() => {
      clearInterval(clicker);
      buzz([40, 30, 40], 'coin');
      if (window.fx) fx.celebrate('small');
    }, left + 50);
  };

  G.voice = {
    prepare() { if (side) voRender(); },
    label: s => ({countdown: '準備…', roulette: '🎡 抽出題者', record: '🎙 出題中', imitate: '🦜 輪流模仿', score: '📊 相似度', reveal: '🏆 排行榜'})[s.phase] || '準備…',
    panels: () => ({A: {big: ''}, B: {big: ''}}),
    render(s) {
      if (!$('vo')) {
        stage.innerHTML = '<div class="vo" id="vo"><div class="vo-wheel-box" id="vowheelbox" hidden></div>' +
          '<div class="vo-me" id="vome"></div>' +
          '<div class="vo-role" id="vorole"></div>' +
          '<div class="vo-meter"><i id="volevel"></i></div><div class="vo-msg" id="vomsg"></div>' +
          '<div class="vo-btns" id="vobtns"></div><ol class="vo-rank" id="vorank"></ol></div>';
        if (ME.on) $('vome').appendChild(ME.el.parentNode);   // 自己的角色（錄音時會唱歌）
        stage.addEventListener('click', e => {
          const b = e.target.closest('[data-act]');
          if (!b || b.disabled) return;
          const act = b.dataset.act;
          if (act === 'mic') voMic().then(() => { voMsg = '麥克風 OK ✓'; voRender(); })
            .catch(() => { voMsg = '麥克風打不開：請允許使用麥克風'; voRender(); });
          else if (act === 'stop') { if (voRec) voRec.stop(); }
          else if (act === 'play') voPlay(b.dataset.clip);
          else voTake(act);
        });
      }
      if (s.phase !== voPhase) { if (voPhase !== null && !voBusy) voMsg = ''; voPhase = s.phase; }
      if (s.phase === 'roulette' && voSpun !== s.spin) { voSpun = s.spin; voSent = {}; voSpin(s); }
      if (s.phase !== 'roulette' && s.phase !== 'record') $('vowheelbox').hidden = true;
      const qn = esc(s.questioner_name || ''), iAmQ = side && s.questioner === VO_ME;
      const sec = s.clip_sec || 5;
      let role = '', btns = '', rank = '';
      if (voRec) {
        btns = voBtn('stop', '⏹ 錄好了', 'rec');
      } else if (s.phase === 'roulette') {
        role = s.spin > 1 ? '沒出題，重抽！' : '誰要出題？';
      } else if (s.phase === 'record') {
        if (iAmQ) {
          role = voSent.prompt ? '' : `🎯 你出題！錄一句台詞、怪聲或歌（${sec} 秒內，講完會自動停）`;
          btns = voSent.prompt ? '' : voBtn('prompt', '🔴 開始錄題目', 'big', voBusy ? 'disabled' : '');
        } else role = `🎯 <b>${qn}</b> 出題中…`;
      } else if (s.phase === 'imitate' || s.phase === 'score') {
        const cn = esc(s.current_name || ''), mine = side && s.current === VO_ME, prog = `（${s.turn + 1}/${s.turns}）`;
        const wait = s.phase === 'imitate' ? at(s.listen_in || 0) - performance.now() : 0;     // 大螢幕還在播題目
        if (wait > 30) { clearTimeout(voShowT); voShowT = setTimeout(voRender, wait + 20); }
        if (s.phase === 'imitate' && voTurn !== s.turn) {
          voTurn = s.turn;
          if (BIG && wait > 300) voPlay(s.prompt_clip);       // 每一輪：大螢幕先播題目給大家聽
          if (mine) buzz([60, 40, 60], 'whoosh');             // 輪到自己：手機震動提醒
        }
        const myScore = side && s.scores ? s.scores[VO_ME] : undefined;
        if (s.phase === 'score') {
          const L = s.last || {};
          role = BIG ? '' : L.score == null ? `${esc(L.name || '')} 沒有錄到` : `<b>${esc(L.name || '')}</b> 相似度 <b>${(+L.score).toFixed(1)}%</b>`;
        } else if (mine) {
          if (voSent.imitate) role = '送出 ✓ 看大螢幕公布分數！';
          else if (wait > 30) role = '🎧 輪到你了！先聽大螢幕播題目…';
          else {
            role = '🎤 換你模仿！只有一次機會';
            btns = voBtn('play', '▶ 再聽一次', 'play', `data-clip="${s.prompt_clip || ''}"`) +
                   voBtn('imitate', '🔴 開始模仿', 'big', voBusy ? 'disabled' : '');
          }
        } else if (BIG) {
          role = `🎤 輪到 <b>${cn}</b>${prog}`;
        } else {
          role = `輪到 <b>${cn}</b> 模仿${prog}`;
          if (myScore !== undefined) role += `<br><small>你的相似度 ${(+myScore).toFixed(1)}%</small>`;
          else if (side && s.order_left && s.order_left.includes(VO_ME)) role += '<br><small>等一下會輪到你</small>';
        }
      } else if (s.phase === 'reveal') {
        const me = (s.ranking || []).find(r => r.uid === VO_ME);
        role = !s.prompt_ok ? '沒有人出題，本輪結束'
          : me ? `你第 <b>${me.rank}</b> 名 <b>+${me.award}</b>・相似度 <b>${(+me.score).toFixed(1)}%</b>`
          : side ? '你這輪沒有模仿 😢' : '';
        if (s.prompt_clip) btns = voBtn('play', `▶ 原音（${qn}）`, 'play', `data-clip="${s.prompt_clip}"`);
        const wait = at(s.reveal_in || 0) - performance.now();
        if (wait > 30) {                                   // 大螢幕先一名一名公布，手機晚一點才看到
          clearTimeout(voShowT); voShowT = setTimeout(voRender, wait + 20);
          role = side ? '👀 看大螢幕公布名次！' : ''; btns = '';
        }
        const medal = r => ['🥇', '🥈', '🥉'][r - 1] || `${r}`;
        if (BIG) el.classList.toggle('ranked', wait <= 30 && (s.ranking || []).length > 0);
        rank = wait > 30 ? '' : (s.ranking || []).map(r =>
          `<li class="${r.uid === VO_ME ? 'me' : ''}"><span class="vr-rank">${medal(r.rank)}</span>` +
          `<span class="vr-name">${esc(r.name)}<span class="vr-sim"><i style="width:${Math.max(2, Math.min(100, r.score))}%"></i></span>` +
          `<small>${BIG ? '' : '相似度 '}${(+r.score).toFixed(1)}%</small></span>` +
          `<span class="vr-award">+${r.award}</span>` +
          `<button type="button" class="vr-play" data-act="play" data-clip="${r.clip}">▶</button></li>`).join('');
      } else if (side) {
        role = voStream ? '' : '先開麥克風（iPhone 選「允許」）';
        btns = voStream ? '' : voBtn('mic', '🎤 開啟麥克風', 'big');
        if (voStream && !voMsg) voMsg = '麥克風 OK ✓ 等主持人開始';
      } else role = '準備中…';
      const view = [role, btns, voMsg, rank].join('|');
      if (view === voView) return;
      voView = view;
      $('vorole').innerHTML = role;
      $('vomsg').textContent = voMsg;
      $('vobtns').innerHTML = btns;
      $('vorank').innerHTML = rank;
      $('vorank').style.setProperty('--rows', Math.max(4, Math.ceil((s.ranking || []).length / 2)));   // 大螢幕排兩欄
    },
    tick(now) {
      if (!voRec) return;
      const b = stage.querySelector('[data-act=stop]');
      if (b) b.textContent = `⏹ 錄好了（${Math.max(0, voRec.max - (now - voRec.t0) / 1000).toFixed(1)}）`;
    },
  };
"""

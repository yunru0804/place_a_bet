"""兩支影片的背景音樂：用程式合成的原創配樂（沒有版權問題），再合進 MP4。

- 進場影片（63 秒）：熱鬧的遊戲節目風，約 125 BPM。換畫面時有刷聲＋鈸，結尾一個大和弦
- 手機教學（98 秒）：輕鬆的 lo-fi 風，約 93 BPM，音量小一點，不搶說明文字

用法：python tools/make_music.py                → 兩支都做
      python tools/make_music.py welcome        → 只做進場影片
      python tools/make_music.py tutorial --wav → 只產生 WAV（試聽用，不合進影片）
產生的 WAV 在 tools/<影片資料夾>/music.wav（不進版控）。影片要先用 make_welcome_video.py 產生；
重新產生影片時也會自動呼叫這裡把音樂合進去。
需要：numpy、ffmpeg。
"""
import os
import subprocess
import sys
import wave

import numpy as np

SR = 44100
HERE = os.path.dirname(os.path.abspath(__file__))
rng = np.random.default_rng(7)                       # 固定亂數：每次產生的音樂都一樣


def midi(m):
    return 440.0 * 2 ** ((m - 69) / 12)


# ---------- 音色 ----------

def _t(dur):
    return np.arange(int(dur * SR)) / SR


def _env(t, attack=.005, decay=.3, release=.02, dur=None):
    e = np.minimum(1, t / max(attack, 1e-4)) * np.exp(-np.maximum(0, t - attack) / decay)
    if dur is not None:                               # 尾巴淡出，避免爆音
        e *= np.clip((dur - t) / release, 0, 1)
    return e


def additive(f, dur, partials, decay=.3, attack=.005, vib=0.0, detune=0.0):
    """partials：[(倍數, 音量)]。超過 15 kHz 的泛音不畫（避免刺耳）。"""
    t = _t(dur)
    fi = f * (1 + detune) * (1 + vib * np.sin(2 * np.pi * 5.5 * t) * np.minimum(1, t / .25))
    ph = 2 * np.pi * np.cumsum(fi) / SR
    out = sum(a * np.sin(k * ph) for k, a in partials if k * f < 15000)
    return out * _env(t, attack, decay, .03, dur)


SAW = [(k, 1 / k) for k in range(1, 16)]
SOFT_SAW = [(k, 1 / k ** 1.6) for k in range(1, 10)]
SQUARE = [(k, 1 / k) for k in range(1, 14, 2)]
BASS = [(1, 1), (2, .55), (3, .25), (4, .12), (5, .05)]
EPIANO = [(1, 1), (2, .35), (3, .12), (4, .06), (7, .02)]


def fft_filter(x, lo=0, hi=None):
    """用 FFT 做帶通（沒有 scipy 時的簡單做法）。"""
    X = np.fft.rfft(x)
    fr = np.fft.rfftfreq(len(x), 1 / SR)
    m = np.ones_like(fr)
    if lo:
        m *= 1 / (1 + (lo / np.maximum(fr, 1)) ** 4)
    if hi:
        m *= 1 / (1 + (fr / hi) ** 4)
    return np.fft.irfft(X * m, len(x))


def noise(dur):
    return rng.standard_normal(int(dur * SR))


def kick(dur=.4, amp=1.0):
    t = _t(dur)
    f = 48 + 110 * np.exp(-t / .045)
    x = np.sin(2 * np.pi * np.cumsum(f) / SR) * np.exp(-t / .22)
    x[:int(.004 * SR)] += np.linspace(.6, 0, int(.004 * SR))          # 一點點敲擊聲
    return amp * x * np.clip((dur - t) / .02, 0, 1)


def snare(amp=1.0):
    t = _t(.3)
    n = fft_filter(noise(.3), 1500, 9000) * np.exp(-t / .09)
    tone = np.sin(2 * np.pi * 185 * t) * np.exp(-t / .05)
    return amp * (.7 * n / np.abs(n).max() + .5 * tone)


def clap(amp=1.0):
    t = _t(.35)
    n = fft_filter(noise(.35), 900, 6000)
    e = sum(np.exp(-np.maximum(0, t - d) / .012) * (t >= d) for d in (0, .011, .022)) + .6 * np.exp(-np.maximum(0, t - .03) / .12) * (t >= .03)
    x = n * e
    return amp * x / np.abs(x).max()


def hat(open_=False, amp=1.0):
    d = .32 if open_ else .06
    t = _t(d)
    n = fft_filter(noise(d), 7000, 16000)
    x = n * np.exp(-t / (.11 if open_ else .018))
    return amp * x / np.abs(x).max()


def rim(amp=1.0):
    t = _t(.08)
    x = np.sin(2 * np.pi * 1700 * t) * np.exp(-t / .012) + .4 * fft_filter(noise(.08), 2000, 8000) * np.exp(-t / .01)
    return amp * x / np.abs(x).max()


def crash(dur=2.2, amp=1.0):
    t = _t(dur)
    n = fft_filter(noise(dur), 4000, 15000)
    x = n * np.exp(-t / .7) * np.minimum(1, t / .003)
    return amp * x / np.abs(x).max()


def swoosh(dur=.7, amp=1.0):
    """換畫面前的刷聲：慢慢變大，在最後一刻停。"""
    t = _t(dur)
    n = fft_filter(noise(dur), 800, 7000)
    x = n * (t / dur) ** 2.5 * np.clip((dur - t) / .03, 0, 1)
    return amp * x / np.abs(x).max()


def riser(dur, amp=1.0):
    t = _t(dur)
    n = fft_filter(noise(dur), 1500, 12000) * (t / dur) ** 2
    f = 220 * 2 ** (2.5 * t / dur)
    s = np.sin(2 * np.pi * np.cumsum(f) / SR) * (t / dur) ** 1.5 * .35
    x = n / np.abs(n).max() + s
    return amp * x * np.clip((dur - t) / .02, 0, 1)


def bell(m, dur=1.6, amp=1.0):
    f = midi(m)
    t = _t(dur)
    x = sum(a * np.sin(2 * np.pi * f * k * t) * np.exp(-t / d)
            for k, a, d in ((1, 1, .9), (2.0, .35, .5), (3.01, .15, .25), (5.4, .08, .12)) if f * k < 15000)
    return amp * x * np.minimum(1, t / .002) * np.clip((dur - t) / .05, 0, 1)


# ---------- 混音 ----------

class Mix:
    """兩個軌道：dry（直接聽到）和 wet（送去殘響）；每個聲音可以放左右。"""

    def __init__(self, dur):
        n = int(dur * SR)
        self.dry = np.zeros((n, 2))
        self.wet = np.zeros((n, 2))

    def add(self, x, at, gain=1.0, pan=0.0, rev=0.0):
        i = int(at * SR)
        if i >= len(self.dry):
            return
        x = x[:len(self.dry) - i] * gain
        l, r = np.cos((pan + 1) * np.pi / 4), np.sin((pan + 1) * np.pi / 4)
        seg = np.stack([x * l, x * r], 1) * np.sqrt(2)
        self.dry[i:i + len(x)] += seg
        if rev:
            self.wet[i:i + len(x)] += seg * rev

    def render(self, rms_db, fade_in=.05, fade_out=2.5):
        ir_t = _t(2.4)
        out = self.dry.copy()
        for ch in (0, 1):                                    # 簡單殘響：衰減的雜訊當脈衝響應
            ir = rng.standard_normal(len(ir_t)) * np.exp(-ir_t / .55)
            ir = fft_filter(ir, 200, 7000)
            ir /= np.sqrt((ir ** 2).sum())
            n = len(out) + len(ir)
            w = np.fft.irfft(np.fft.rfft(self.wet[:, ch], n) * np.fft.rfft(ir, n), n)[:len(out)]
            out[:, ch] += w
        out -= out.mean(0)
        rms = np.sqrt((out ** 2).mean())
        out *= 10 ** (rms_db / 20) / rms
        out = np.tanh(out / .95) * .95                          # 柔和限幅：最大 0.95，不會破音
        t = np.arange(len(out)) / SR
        g = np.minimum(1, t / fade_in) * np.clip((t[-1] - t) / fade_out, 0, 1)
        return out * g[:, None]


def chord(mix, notes, at, dur, partials, gain, decay, attack=.005, pan_spread=.5, rev=.25, detune=.004):
    for j, m in enumerate(notes):
        pan = (j / max(1, len(notes) - 1) - .5) * 2 * pan_spread
        for d in (-detune, detune):                          # 兩個稍微走音的聲部：比較厚
            mix.add(additive(midi(m), dur, partials, decay, attack, detune=d), at, gain / len(notes), pan + d * 30, rev)


# ---------- 進場影片：遊戲節目風 ----------

def welcome():
    DUR, GROOVE, END = 63.0, 7.0, 57.0
    bar = (END - GROOVE) / 26                               # 7～57 秒剛好 26 小節（約 125 BPM）
    e8 = bar / 8
    mix = Mix(DUR)
    prog = [([60, 64, 67, 72], 36), ([57, 60, 64, 69], 45), ([57, 60, 65, 69], 41), ([59, 62, 67, 71], 43)]   # C Am F G
    melody = [[76, None, 79, None, 84, None, 83, 79], [81, None, None, 76, None, 79, 81, None],
              [84, None, 81, None, 77, None, 81, 84], [86, None, 83, None, 79, None, None, 0],
              [76, 79, 84, None, 88, None, 86, 84], [83, None, 81, None, 76, None, None, 0],
              [77, 81, 84, None, 81, None, 77, 79], [79, None, None, None, 83, None, 86, None]]

    # 開場 0～7 秒：和弦慢慢浮現、鈴聲往上爬、刷聲衝到第一拍
    chord(mix, [48, 55, 60, 64, 67], 0, GROOVE + .2, SOFT_SAW, .55, 5, attack=3.5, rev=.5)
    for i, m in enumerate([60, 64, 67, 72, 76, 79, 84, 88]):
        mix.add(bell(m, 1.4), .4 + i * .72, .22, pan=(i % 2 - .5) * .6, rev=.4)
    mix.add(riser(3.2), GROOVE - 3.2, .22)

    for b in range(26):
        t0 = GROOVE + b * bar
        notes, root = prog[b % 4]
        drums = b < 12 or b >= 16                          # 12～15 小節：間奏，鼓停
        build = b >= 24
        # 鼓
        for beat in range(4):
            tb = t0 + beat * 2 * e8
            if drums or beat == 0 and b == 12:
                mix.add(kick(), tb, .95)
            if drums and beat in (1, 3):
                mix.add(clap(), tb, .38, rev=.2)
                mix.add(snare(), tb, .25)
        if drums:
            for k in range(8):
                o = k % 2 == 1
                mix.add(hat(open_=(k == 7 and b % 2 == 1)), t0 + k * e8, .16 if o else .08, pan=.35)
        if build:                                          # 最後兩小節：小鼓越打越密
            n = 8 if b == 24 else 16
            for k in range(n):
                mix.add(snare(), t0 + k * bar / n, .12 + .2 * (b - 24 + k / n) / 2, rev=.15)
        # 貝斯：放克一點的節奏
        for k, iv in ((0, 0), (2, 0), (3, 12), (4, 0), (6, 7), (7, 12)):
            if b < 12 or b >= 16 or k == 0:
                mix.add(additive(midi(root + iv), e8 * .9, BASS, .25), t0 + k * e8, .55)
        # 和弦：反拍短音
        if b >= 2:
            for k in (1, 3, 6):
                chord(mix, notes, t0 + k * e8, e8 * .8, SAW, .32, .12, pan_spread=.6, rev=.3)
        if 12 <= b < 16:                                   # 間奏：長和弦墊底＋鈴聲
            chord(mix, [n - 12 for n in notes] + [notes[-1]], t0, bar, SOFT_SAW, .45, 3, attack=.3, rev=.45)
            for k, m in enumerate(notes[1:] + [notes[0] + 12]):
                mix.add(bell(m + 12, 1.2), t0 + k * 2 * e8, .12, pan=.4 - k * .25, rev=.4)
        # 主旋律
        if 4 <= b < 12 or 16 <= b < 24:
            line = melody[(b - 4) % 8]
            octave = 12 if b >= 16 else 0
            for k, m in enumerate(line):
                if not m:
                    continue
                n = 1
                while k + n < 8 and line[k + n] is None:
                    n += 1
                mix.add(additive(midi(m - 12 + octave), e8 * n * .95, SQUARE, .4, .01, vib=.004), t0 + k * e8, .22 if octave else .26, pan=-.1, rev=.3)
                if octave:                                   # 第二次：加一個高八度的鈴聲疊在上面
                    mix.add(bell(m + 12, .8), t0 + k * e8, .07, pan=.3, rev=.3)
    # 換畫面：刷聲＋輕輕一聲鈸
    for s in (15, 22, 32, 40, 48):
        mix.add(swoosh(.6), s - .6, .12, pan=-.3)
        mix.add(crash(1.6), s, .1, pan=.3, rev=.3)
    mix.add(crash(2.5), GROOVE, .22, rev=.3)
    # 結尾：大和弦＋往下的鈴聲
    mix.add(kick(.6), END, 1.0)
    mix.add(crash(4), END, .3, rev=.4)
    chord(mix, [48, 55, 60, 64, 67, 72, 76], END, DUR - END, SAW, .7, 1.6, rev=.5)
    chord(mix, [60, 64, 67, 72], END, DUR - END, SOFT_SAW, .4, 4, attack=.05, rev=.5)
    mix.add(additive(midi(36), 3, BASS, 1.2), END, .7)
    for i, m in enumerate([96, 91, 88, 84, 79, 76, 72]):
        mix.add(bell(m, 1.8), END + .25 + i * .16, .1, pan=(i % 2 - .5), rev=.5)
    return mix.render(-17, fade_out=2.2)


# ---------- 手機教學：lo-fi 輕鬆風 ----------

def tutorial():
    DUR, END = 98.0, 93.0
    bar = END / 36                                          # 0～93 秒剛好 36 小節（約 93 BPM）
    e8 = bar / 8
    sw = e8 * .16                                           # 搖擺：反拍晚一點
    mix = Mix(DUR)
    prog = [([53, 57, 60, 64], 41), ([52, 55, 59, 62], 40), ([50, 53, 57, 60], 38), ([48, 52, 55, 59], 36)]  # Fmaj7 Em7 Dm7 Cmaj7
    melody = [[76, None, None, None, 72, None, 74, None], [71, None, None, None, None, None, 67, None],
              [69, None, 72, None, 74, None, 77, None], [76, None, None, None, None, None, None, 0],
              [76, None, 79, None, 77, None, 76, None], [74, None, None, None, 71, None, 72, None],
              [69, None, None, None, 72, None, 74, None], [72, None, None, None, None, None, None, 0]]
    at = lambda t0, k: t0 + k * e8 + (sw if k % 2 else 0)
    for b in range(36):
        t0 = b * bar
        notes, root = prog[b % 4]
        # 電鋼琴和弦：第 1 拍和「2 拍半」
        for k, g in ((0, .5), (3, .32)):
            chord(mix, notes, at(t0, k), bar * .6, EPIANO, g, 1.1, attack=.008, pan_spread=.4, rev=.35, detune=.002)
        mix.add(additive(midi(root), bar * .45, BASS, .6, .01), t0, .45)
        mix.add(additive(midi(root + 7), bar * .3, BASS, .4, .01), at(t0, 5), .3)
        if 2 <= b < 34:                                     # 鼓：輕輕的
            for k in (0, 5):
                mix.add(kick(.3), at(t0, k), .55)
            for k in (2, 6):
                mix.add(rim(), at(t0, k), .14, pan=-.2, rev=.25)
                mix.add(snare(), at(t0, k), .07, rev=.2)
            for k in range(8):
                mix.add(hat(), at(t0, k), .05 if k % 2 else .035, pan=.3)
        if 8 <= b < 16 or 24 <= b < 32:                     # 鈴聲旋律
            line = melody[(b - 8) % 8]
            for k, m in enumerate(line):
                if m:
                    mix.add(bell(m + (12 if b >= 24 else 0), 2.2), at(t0, k), .1, pan=.25, rev=.45)
    # 換畫面：很小聲的「叮」
    for s in (6, 14, 25, 33, 44, 55, 64, 74, 84):
        mix.add(bell(91, 1.2), s, .05, pan=.4, rev=.5)
    # 結尾
    chord(mix, [48, 55, 59, 64, 67], END, DUR - END, EPIANO, .7, 2.5, attack=.01, rev=.5)
    mix.add(additive(midi(36), 3.5, BASS, 1.5), END, .45)
    mix.add(bell(84, 4), END + .4, .1, rev=.5)
    return mix.render(-22, fade_out=2.5)


# ---------- 輸出 ----------

VIDEOS = {"welcome": ("welcome_video", "進場影片.mp4", welcome),
          "tutorial": ("tutorial_video", "手機教學影片.mp4", tutorial)}


def write_wav(path, x):
    pcm = (np.clip(x, -1, 1) * 32767).astype("<i2")
    with wave.open(path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm.tobytes())


def make(kind: str, mux_video=True) -> str:
    folder, mp4, fn = VIDEOS[kind]
    wav = os.path.join(HERE, folder, "music.wav")
    write_wav(wav, fn())
    print("音樂：", wav)
    if mux_video:
        mux(kind)
    return wav


def mux(kind: str) -> None:
    """把 music.wav 合進影片（只換聲音，畫面不重新壓縮）。"""
    folder, mp4, _ = VIDEOS[kind]
    video = os.path.abspath(os.path.join(HERE, "..", mp4))
    wav = os.path.join(HERE, folder, "music.wav")
    if not os.path.exists(video):
        print("還沒有影片，先執行 make_welcome_video.py：", video)
        return
    if not os.path.exists(wav):
        make(kind, mux_video=False)
    tmp = video + ".tmp.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", video, "-i", wav, "-map", "0:v", "-map", "1:a",
                    "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-shortest", "-movflags", "+faststart", tmp], check=True)
    os.replace(tmp, video)
    print("已加上背景音樂：", video)


if __name__ == "__main__":
    args = sys.argv[1:]
    only_wav = "--wav" in args
    kinds = [a for a in args if a in VIDEOS] or list(VIDEOS)
    for k in kinds:
        make(k, mux_video=not only_wav)

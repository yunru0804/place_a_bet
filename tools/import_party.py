"""把 static/DS_party/<名字>/frames/ 的動畫格（每人 12 個動作 × 8 格）轉成網站用的 static/chars/<名字>.png。

用法：python3 tools/import_party.py            # 全部的人
      python3 tools/import_party.py Ben Zoe    # 只轉這幾個人

跟 import_sheet.py 的差別：這批圖每個動作畫的人大小不一樣（同一人站著 300px、跳繩時只有 200px），
側面的朝向也不一樣（拔河朝右、其他朝左），所以這裡會：
  1. 每個動作各自縮放，讓「站直的身高」都一樣（STAND）；拔河半蹲，用 TUG_STAND
  2. 側面動作全部翻成朝右
  3. 每格腳貼地、身體置中；跳起來的高度由網站的 CSS 做（.sprite.hop），大家跳得一樣高
  4. 清掉沒連在身上的雜點（要保留特效的動作除外：勝利、失敗、思考、說話、唱歌）
畫壞的格子、特例寫在 tools/party_config.json：
  {"Zoe": {"replace": {"tap_front_8": "tap_front_6"}, "ref": {"win": 2}, "scale": {"champagne": 0.9}}}
  replace：某一格借用另一格；ref：用第幾格量身高（預設第 1 格）；scale：量完再乘的倍率；
  clean：這幾格只留人（切圖時切進了隔壁格的手或特效），例如 ["win_front_2"]
"""

import json
import sys
from concurrent.futures import ProcessPoolExecutor

import numpy as np
from PIL import Image

from import_sheet import COLS, FRAME_ALIASES, OUT, ROOT, ROW_KEYS, drop_fragments, rope_fraction

SRC = ROOT / "static" / "DS_party"
CONFIG = ROOT / "tools" / "party_config.json"
UNIT = 50                    # 網站上 --s: 1 的時候，站直身高幾 px（style.css 的 --body 要一樣）
K = 4                        # 圖的密度：1 個網站 px 用幾個圖 px（手機螢幕 3 倍、大螢幕放大都還清楚）
STAND = UNIT * K
TUG_STAND = round(STAND * .88)
PAD = K                      # 腳底離格子下緣
FLIP = ("idle", "jump", "win", "lose")                       # 原圖朝左 → 翻成朝右
CLEAN = ("idle", "tug", "jump", "shake", "idle_front", "tap_front")   # 不要特效、只留人
AIRBORNE = ("win", "win_front", "lose")                      # 整列共用地面，保留跳起來／跪下的高度差


def alpha(a):
    return a[..., 3] > 40


def body_x(m) -> int:
    return int(np.median(np.where(m)[1]))


def stand_height(m) -> int:
    """頭頂到腳底。只看身體中線附近，舉高的手不算。"""
    cx, r = body_x(m), max(6, m.shape[1] // 24)
    ys_all, ys = np.where(m.any(1))[0], np.where(m[:, cx - r:cx + r + 1].any(1))[0]
    return int(ys_all[-1] + 1 - ys[0])


def bottle_side(a) -> int:
    """瓶子（綠色）在身體右邊 1、左邊 -1、看不出來 0。"""
    c = a[..., :3].astype(int)
    green = alpha(a) & (c[..., 1] > c[..., 0] + 25) & (c[..., 1] > c[..., 2] + 10)
    if green.sum() < 60:
        return 0
    d = np.median(np.where(green)[1]) - body_x(alpha(a))
    return int(np.sign(d)) if abs(d) > 6 else 0


def resize(a, scale):
    im = Image.fromarray(a, "RGBA").convert("RGBa")
    im = im.resize((round(a.shape[1] * scale), round(a.shape[0] * scale)), Image.LANCZOS).convert("RGBA")
    px = np.array(im)
    px[..., 3] = np.where(px[..., 3] < 110, 0, 255)          # 邊緣不要半透明，不然會有一圈霧
    return px


def to_palette(sheet: Image.Image) -> Image.Image:
    """256 色（1 色透明）：檔案小很多，像素風看不出差別。"""
    a = np.array(sheet)
    solid = a[..., 3] > 0
    px = a[solid][:, :3]
    # 選色時不要只看面積：香檳瓶的綠、識別證的綠很小塊，照面積選會被併成咖啡色
    bins, n = np.unique(px >> 3, axis=0, return_counts=True)
    train = np.repeat(bins * 8 + 4, np.ceil(n ** .35).astype(int), axis=0).astype(np.uint8)
    pal = Image.fromarray(train.reshape(1, -1, 3), "RGB").quantize(255, method=Image.Quantize.MEDIANCUT)
    q = Image.fromarray(px.reshape(1, -1, 3), "RGB").quantize(palette=pal, dither=Image.Dither.NONE)
    c = np.array(q.getpalette()[:765]).reshape(-1, 3)
    i = np.array(q).reshape(-1)
    i[i >= len(c)] = c.sum(1).argmin()                        # 第 255 色是透明，調色盤裡剛好是黑的：純黑的描邊改用最深的那色，才不會變透明
    idx = np.full(solid.shape, 255, np.uint8)
    idx[solid] = i
    out = Image.fromarray(idx, "P")
    pal = (q.getpalette() + [0] * 768)[:765] + [0, 0, 0]
    out.putpalette(pal)
    out.info["transparency"] = 255
    return out


def build(name: str) -> str:
    cfg = json.loads(CONFIG.read_text(encoding="utf-8")).get(name, {}) if CONFIG.exists() else {}
    folder = SRC / name / "frames"
    replace = cfg.get("replace", {})
    opt = lambda key, row, default: {FRAME_ALIASES[k]: v for k, v in cfg.get(key, {}).items()}.get(row, default)
    src_name = {}
    for k, v in FRAME_ALIASES.items():                       # 檔名用長的那個（tug_of_war、jump_rope、champagne）
        if (folder / f"{k}_1.png").exists():
            src_name[v] = k
    missing = [k for k in ROW_KEYS if k not in src_name]
    if missing:
        raise SystemExit(f"{name} 缺少動作：{'、'.join(missing)}")

    cells = {}                                               # 每格：(圖, 身體中線 x, 地面 y)
    for row in ROW_KEYS:
        frames = []
        for i in range(1, COLS + 1):
            f = f"{src_name[row]}_{i}"
            frames.append(np.array(Image.open(folder / f"{replace.get(f, f)}.png").convert("RGBA")))
        if row in FLIP:
            frames = [np.ascontiguousarray(a[:, ::-1]) for a in frames]
        bodies = [drop_fragments(a, keep=.35) for a in frames]
        if row == "shake":                                   # 瓶子統一在右手邊；看不出來的格子跟多數走
            sides = [bottle_side(a) for a in bodies]
            major = 1 if sum(sides) >= 0 else -1
            bodies = [np.ascontiguousarray(a[:, ::-1]) if (s or major) < 0 else a for a, s in zip(bodies, sides)]
        ref = opt("ref", row, 2 if row == "tug" else 1) - 1
        target = TUG_STAND if row == "tug" else STAND
        scale = target / stand_height(alpha(bodies[ref])) * opt("scale", row, 1)
        shown = [resize(b if row in CLEAN or f"{row}_{i}" in cfg.get("clean", ()) else a, scale)
                 for i, (a, b) in enumerate(zip(frames, bodies), 1)]
        masks = [alpha(resize(a, scale)) for a in bodies]
        xs = [body_x(m) for m in masks]
        ys = [int(np.where(m.any(1))[0][-1]) + 1 for m in masks]
        if row == "tug":
            xs = [int(np.median(xs))] * COLS                 # 身體前後晃要看得出來
        if row in AIRBORNE:
            ys = [max(ys)] * COLS
        cells[row] = list(zip(shown, xs, ys))

    # 所有格子放得下的共同大小（左右對稱，身體永遠在正中間；腳底離下緣 PAD）
    half = up = 0
    for row in cells.values():
        for a, x, y in row:
            m = alpha(a)[:y + PAD]
            c, r = np.where(m.any(0))[0], np.where(m.any(1))[0]
            half, up = max(half, x - c[0], c[-1] + 1 - x), max(up, y - r[0])
    half += K                                                # 左右留一點邊，縮放時才不會露出隔壁格
    fw = -(-2 * half // K) * K                               # 湊成 K 的倍數，網站上的寬高才是整數
    fh = -(-(up + PAD) // K) * K
    sheet = Image.new("RGBA", (fw * COLS, fh * len(ROW_KEYS)))
    tug = []
    for r, row in enumerate(ROW_KEYS):
        for i, (a, x, y) in enumerate(cells[row]):
            cell = Image.new("RGBA", (fw, fh))
            cell.paste(Image.fromarray(a, "RGBA"), (fw // 2 - x, fh - PAD - y))
            sheet.paste(cell, (i * fw, r * fh))
            if row == "tug":
                tug.append(cell)
    path = OUT / f"{name}.png"
    to_palette(sheet).save(path, optimize=True, transparency=255)
    # 繩子高度：換算成「離腳底幾個身高」再存，拔河時只要知道這個就能對齊
    ropes = [rope_fraction_body(c, fh) for c in tug]
    meta = {"k": K, "rope": round(float(np.median(ropes)), 3)}
    meta |= {x: v for x, v in json.loads(old.read_text(encoding="utf-8")).items() if x in ("fist", "face", "up")} if (old := OUT / f"{name}.json").exists() else {}      # 手動調過的不要洗掉
    (OUT / f"{name}.json").write_text(json.dumps(meta) + "\n", encoding="utf-8")
    return f"✓ {name}：每格 {fw}×{fh}，{path.stat().st_size // 1024} KB，繩子高度 {meta['rope']}（{min(ropes):.2f}～{max(ropes):.2f}）"


def rope_fraction_body(cell: Image.Image, fh: int) -> float:
    """import_sheet 的 rope_fraction 假設人佔滿整格；這裡格子上方有留白，先裁到身體再換算回整格。"""
    top = int(np.where((np.array(cell)[..., 3] > 0).any(1))[0][0])
    body = cell.crop((0, top, cell.width, fh))
    return (top + rope_fraction([body], fh - top) * (fh - top)) / fh


if __name__ == "__main__":
    names = sys.argv[1:] or sorted(d.name for d in SRC.iterdir() if (d / "frames").is_dir())
    OUT.mkdir(parents=True, exist_ok=True)
    with ProcessPoolExecutor() as ex:
        for line in ex.map(build, names):
            print(line)

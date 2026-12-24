"""把 AI 生成的角色動畫圖轉成網站用的格式：static/chars/<名字>.png。

用法：python3 tools/import_sheet.py 柯怡如

會在 picture/ 找這些檔（png / jpg / webp 都可以）：
  A. 整張：<名字>_sheet.png —— 3 列（拔河、跳繩、開香檳）、4 列（前面加待機）或 6 列（再加勝利、失敗）
  B. 分開：<名字>_tug.png、<名字>_jump.png、<名字>_shake.png，可再加 _idle、_win、_lose
     （每張一列 8 格；AI 常常一次畫不好 24 格，分開生成比較穩）
  C. 每格一張：picture/<名字>_frames/ 資料夾（或 picture/<名字>_frames/frames/），檔名 <動作>_<1-8>.png
     名字後面加 _bk 的資料夾（舊版備份）不會被讀到
     動作名稱：tug_of_war / tug、jump_rope / jump、champagne / shake，
     可省略：idle（待機）、win（勝利）、lose（失敗）、idle_front（正面待機）、win_front（正面勝利）、
     think_front（思考）、tap_front（點擊）、talk_front（說話）、sing_front（唱歌）
     這種通常已經是透明背景、每張畫布一樣大，會保留角色在畫布裡的位置（不重新置中），
     如果是放大過的像素畫（例如每 6×6 一格），會自動還原成原生像素，保持銳利。
     側面動作要朝右（拔河時左隊面向中間）。原圖朝左的話，在資料夾裡放 config.json：
       {"face": "left"}   → 轉檔時把側面動作（待機、拔河、跳繩、開香檳、勝利、失敗）左右翻轉
     某幾格畫壞了可以先借別格用：{"replace": {"jump_rope_6": "jump_rope_4"}}
優先順序：C → B → A。

選填的選角動作（fight 準備出拳、rage 發火），輸出多接在後面：只有 fight 是 13 列，
有 rage 是 14 列（沒放 fight 就用側面勝利補）：
  picture/<名字>_fight.png、<名字>_rage.png（一列 8 格，朝左，不用自己切），
  或放在每格一張的資料夾裡：fight_1.png～fight_8.png、rage_1.png～rage_8.png
  （static/DS_party/<名字>/frames/ 也可以；那裡的 12 個基本動作先用 import_party.py 轉）。
  只放這兩種、沒放 A／B／C 時，直接加到現有的 static/chars/<名字>.png，原本 12 個動作照舊。

做的事：
  1. 去背景：從圖片四邊取背景色（深藍、白都行），把連到邊緣、顏色接近的部分變透明；
     已經是透明背景的圖會跳過這步
  2. 切格：用空白間隔找出每一列、每一格；找不到剛好 8 格就平均切 8 等份
  3. 對齊：全部用同一個縮放比例（角色大小一致），每格水平置中、底部對齊，
     同一列共用上下範圍，所以跳起來的高度會保留
  4. 輸出一列 8 格、12 列：待機、拔河、跳繩、開香檳、勝利、失敗、正面待機、正面勝利、思考、點擊、說話、唱歌
沒有待機：用開香檳第 1 格輕輕上下呼吸代替；沒有勝利／失敗：用待機代替；沒有正面：用側面代替。
"""

from __future__ import annotations        # macOS 內建的 Python 3.9 也能跑

import json
import sys
from pathlib import Path

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "picture"
OUT = ROOT / "static" / "chars"
CW, CH, COLS = 96, 116, 8
ROW_KEYS = ["idle", "tug", "jump", "shake", "win", "lose", "idle_front", "win_front",
            "think_front", "tap_front", "talk_front", "sing_front"]  # 網站依這個順序取列（app.py 的 SPRITE_ROWS）
EXTRA_KEYS = ["fight", "rage"]                 # 選填，接在第 12、13 列
EXTS = (".png", ".webp", ".jpg", ".jpeg")


def find(name: str, part: str) -> Path | None:
    for ext in EXTS:
        p = SRC / f"{name}_{part}{ext}"
        if p.exists():
            return p
    return None


# ---------------- 去背景 ----------------

def remove_bg(img: Image.Image, tol=48, tight=20) -> np.ndarray:
    # 深藍背景跟黑頭髮距離只有 ~75，門檻不能開太大
    a = np.array(img.convert("RGBA")).astype(np.int32)
    alpha = a[..., 3]
    border = np.concatenate([alpha[0], alpha[-1], alpha[:, 0], alpha[:, -1]])
    if (border < 20).mean() > 0.6:            # 本來就是透明背景
        return a.astype(np.uint8)
    rgb = a[..., :3]
    edge = np.concatenate([rgb[0], rgb[-1], rgb[:, 0], rgb[:, -1]])
    bg = np.median(edge, axis=0)
    dist = np.sqrt(((rgb - bg) ** 2).sum(-1))
    cand = dist < tol
    mask = np.zeros_like(cand)
    mask[0], mask[-1], mask[:, 0], mask[:, -1] = cand[0], cand[-1], cand[:, 0], cand[:, -1]
    while True:                                # 從邊緣往內長，只吃顏色接近背景的
        grow = mask.copy()
        grow[1:] |= mask[:-1]
        grow[:-1] |= mask[1:]
        grow[:, 1:] |= mask[:, :-1]
        grow[:, :-1] |= mask[:, 1:]
        grow &= cand
        if (grow == mask).all():
            break
        mask = grow
    if bg.mean() < 200:                        # 被包住的縫隙（手臂和身體中間）也挖掉；
        mask |= dist < tight                   # 白底不做，不然眼白、牙齒會被挖空
    a[..., 3] = np.where(mask, 0, alpha)
    # 只有緊貼背景的最外圈、顏色又偏背景的像素才半透明化，避免一圈藍邊
    ring = np.zeros_like(mask)
    ring[1:] |= mask[:-1]
    ring[:-1] |= mask[1:]
    ring[:, 1:] |= mask[:, :-1]
    ring[:, :-1] |= mask[:, 1:]
    halo = ring & (~mask) & (dist < tol + 15)
    a[..., 3] = np.where(halo, np.minimum(a[..., 3], 140), a[..., 3])
    return a.astype(np.uint8)


# ---------------- 切格 ----------------

def bands(proj: np.ndarray, min_gap: int) -> list[list[int]]:
    """把投影中「有東西」的區段找出來；間隔小於 min_gap 的合併。"""
    on = proj > 0
    out, start = [], None
    for i, v in enumerate(on):
        if v and start is None:
            start = i
        elif not v and start is not None:
            out.append([start, i])
            start = None
    if start is not None:
        out.append([start, len(on)])
    merged = []
    for b in out:
        if merged and b[0] - merged[-1][1] < min_gap:
            merged[-1][1] = b[1]
        else:
            merged.append(b)
    return merged


def absorb_small(bs: list[list[int]], ratio: float) -> list[list[int]]:
    """太小的區段（星星、汗滴、泡沫）併進最近的鄰居。"""
    bs = [b[:] for b in bs]
    while len(bs) > 1:
        sizes = [b[1] - b[0] for b in bs]
        i = int(np.argmin(sizes))
        if sizes[i] >= max(sizes) * ratio:
            break
        if i == 0:
            j = 1
        elif i == len(bs) - 1:
            j = i - 1
        else:
            j = i - 1 if bs[i][0] - bs[i - 1][1] <= bs[i + 1][0] - bs[i][1] else i + 1
        lo, hi = min(i, j), max(i, j)
        bs[lo] = [min(bs[lo][0], bs[hi][0]), max(bs[lo][1], bs[hi][1])]
        del bs[hi]
    return bs


def split(proj: np.ndarray, n: int, length: int) -> list[list[int]]:
    thr = max(1, proj.max() * 0.01)
    bs = absorb_small(bands(np.where(proj > thr, proj, 0), max(2, length // 200)), 0.35)
    if len(bs) == n:
        return bs
    step = length / n                          # 找不到剛好 n 段就平均切
    return [[round(i * step), round((i + 1) * step)] for i in range(n)]


def cells_of_row(a: np.ndarray) -> tuple[list[np.ndarray], int]:
    """一列 → 8 格（同一列共用上下範圍）。回傳裁好的格子和這列的高度。"""
    alpha = a[..., 3] > 40
    ys = np.where(alpha.any(1))[0]
    if len(ys) == 0:
        raise SystemExit("有一列是空的，去背景可能把角色也挖掉了。")
    a = a[ys[0]:ys[-1] + 1]
    cols = split(alpha[ys[0]:ys[-1] + 1].sum(0), COLS, a.shape[1])
    return [a[:, x0:x1] for x0, x1 in cols], a.shape[0]


# ---------------- 組合 ----------------

def to_cell(cell: np.ndarray, scale: float) -> Image.Image:
    im = Image.fromarray(cell, "RGBA")
    xs = np.where((cell[..., 3] > 40).any(0))[0]
    if len(xs):                                 # 用角色本身左右置中，不是用格子
        im = im.crop((int(xs[0]), 0, int(xs[-1]) + 1, im.height))
    w, h = max(1, round(im.width * scale)), max(1, round(im.height * scale))
    im = im.convert("RGBa").resize((w, h), Image.LANCZOS).convert("RGBA")
    px = np.array(im)
    px[..., 3] = np.where(px[..., 3] < 50, 0, px[..., 3])
    im = Image.fromarray(px, "RGBA")
    out = Image.new("RGBA", (CW, CH), (0, 0, 0, 0))
    out.alpha_composite(im, ((CW - w) // 2, CH - h - 2)) if w <= CW else \
        out.alpha_composite(im.crop(((w - CW) // 2, 0, (w - CW) // 2 + CW, h)), (0, CH - h - 2))
    return out


def load_rows(name: str) -> dict[str, list[np.ndarray]]:
    rows: dict[str, tuple[list[np.ndarray], int]] = {}
    parts = {k: find(name, k) for k in ROW_KEYS}
    if parts["tug"] or parts["jump"] or parts["shake"]:
        for k, p in parts.items():
            if p:
                rows[k] = cells_of_row(remove_bg(Image.open(p)))
                print(f"  {p.name} → {k}")
    else:
        p = find(name, "sheet")
        if not p:
            raise SystemExit(f"picture/ 裡找不到 {name}_sheet.png 或 {name}_tug/_jump/_shake.png")
        a = remove_bg(Image.open(p))
        alpha = a[..., 3] > 40
        prow = alpha.sum(1)
        bs = absorb_small(bands(np.where(prow > max(1, prow.max() * 0.01), prow, 0),
                                max(2, a.shape[0] // 100)), 0.35)
        n = len(bs) if len(bs) in (3, 4, 6) else 3
        if len(bs) != n:
            bs = split(prow, n, a.shape[0])
        keys = {3: ROW_KEYS[1:4], 4: ROW_KEYS[:4], 6: ROW_KEYS[:6]}[n]
        for k, (y0, y1) in zip(keys, bs):
            rows[k] = cells_of_row(a[y0:y1])
        print(f"  {p.name} → {n} 列：{'、'.join(keys)}")
    return rows


# ---------------- C. 每格一張的資料夾 ----------------

FRAME_ALIASES = {"tug_of_war": "tug", "tug": "tug", "jump_rope": "jump", "jump": "jump",
                 "champagne": "shake", "shake": "shake", "idle": "idle", "win": "win", "lose": "lose",
                 "idle_front": "idle_front", "win_front": "win_front",
                 "think_front": "think_front", "tap_front": "tap_front", "talk_front": "talk_front",
                 "sing_front": "sing_front"}


def pixel_block(arrs: list[np.ndarray]) -> tuple[int, int, int]:
    """找出放大倍數和格線起點：顏色變化的位置都會落在同一個倍數上。"""
    xs, ys = [], []
    for a in arrs[:6]:
        diff_x = (a[:, 1:] != a[:, :-1]).any(-1)
        diff_y = (a[1:] != a[:-1]).any(-1)
        xs += list(np.where(diff_x.any(0))[0] + 1)
        ys += list(np.where(diff_y.any(1))[0] + 1)
    for b in range(16, 0, -1):
        ox = np.bincount(np.array(xs) % b).argmax()
        oy = np.bincount(np.array(ys) % b).argmax()
        hit = np.mean([(v - ox) % b == 0 for v in xs] + [(v - oy) % b == 0 for v in ys])
        if hit > 0.97:
            return b, int(ox), int(oy)
    return 1, 0, 0


def strip_rope(jump: list[np.ndarray], others: list[np.ndarray]) -> list[np.ndarray]:
    """把跳繩圖裡畫的繩子拿掉（網站的跳繩畫面自己會畫一條會轉的繩子）。
    繩子 = 只出現在跳繩圖、而且是淺色的顏色；再清掉繩子旁邊沒貼著身體的黑描邊和零碎小塊。"""
    def colors(arrs):
        out = set()
        for a in arrs:
            px = a[a[..., 3] > 0][:, :3]
            out |= set(map(tuple, px.tolist()))
        return out
    other = colors(others)
    rope = {c for c in colors(jump) - other if sum(c) / 3 > 180}
    # 新版跳繩圖本來就沒畫繩子：淺色像素很少就當作沒有繩子，只做置中（不然會誤刪灰塵、反光）
    total = sum(int((a[..., 3] > 0).sum()) for a in jump)
    code = lambda px: (px[..., 0].astype(np.int32) << 16) | (px[..., 1].astype(np.int32) << 8) | px[..., 2]
    rope_codes = np.array([(r << 16) | (g << 8) | bl for r, g, bl in rope], dtype=np.int32)
    rope_px = sum(int((np.isin(code(a[..., :3]), rope_codes) & (a[..., 3] > 0)).sum()) for a in jump)
    has_rope = rope_px > total * 0.03
    out = []
    for a in jump:
        a = a.copy()
        h, w = a.shape[:2]
        if not has_rope:
            out.append(center_body(a))
            continue
        rgb = a[..., :3].tolist()
        gone = np.zeros((h, w), bool)
        for y in range(h):
            for x in range(w):
                if a[y, x, 3] and tuple(rgb[y][x]) in rope:
                    gone[y, x] = True
        a[gone, 3] = 0
        ink = (a[..., :3].max(-1) < 50) & (a[..., 3] > 0)
        body = (a[..., 3] > 0) & ~ink
        for _ in range(3):                    # 繩子的描邊：貼著被拿掉的繩子、四周沒有身體的顏色
            near = np.zeros_like(gone)
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    near |= np.roll(np.roll(gone, dy, 0), dx, 1)
            touch = np.zeros_like(body)
            for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                touch |= np.roll(np.roll(body, dy, 0), dx, 1)
            kill = ink & near & ~touch & (a[..., 3] > 0)
            if not kill.any():
                break
            a[kill, 3] = 0
            gone |= kill
        # 零碎小塊（沒連到身上的線頭）
        seen = np.zeros((h, w), bool)
        for y in range(h):
            for x in range(w):
                if a[y, x, 3] == 0 or seen[y, x]:
                    continue
                comp, stack = [], [(y, x)]
                seen[y, x] = True
                while stack:
                    cy, cx = stack.pop()
                    comp.append((cy, cx))
                    for ny, nx in ((cy + 1, cx), (cy - 1, cx), (cy, cx + 1), (cy, cx - 1)):
                        if 0 <= ny < h and 0 <= nx < w and not seen[ny, nx] and a[ny, nx, 3]:
                            seen[ny, nx] = True
                            stack.append((ny, nx))
                # 黑色線頭、或很小的灰塵／星星點點都清掉（停格時腳邊才不會一直有灰塵）
                if (len(comp) < 30 and all(a[p][:3].max() < 50 for p in comp)) or len(comp) < 6:
                    for p in comp:
                        a[p][3] = 0
        out.append(center_body(a))
    print("  跳繩：" + (f"拿掉畫在圖上的繩子（{len(rope)} 種顏色）、" if has_rope else "圖上沒有繩子，") + "每格置中")
    return out


def drop_fragments(a: np.ndarray, keep=0.2) -> np.ndarray:
    """拿掉沒有連在身上的碎片（AI 生成時偶爾會多畫一塊）：比最大那塊的 20% 還小的分離區塊都刪掉。"""
    m = a[..., 3] > 20
    h, w = m.shape
    label = np.zeros((h, w), np.int32)
    sizes, n = [0], 0
    for y in range(h):
        for x in range(w):
            if not m[y, x] or label[y, x]:
                continue
            n += 1
            stack, cnt = [(y, x)], 0
            label[y, x] = n
            while stack:
                cy, cx = stack.pop()
                cnt += 1
                for ny in (cy - 1, cy, cy + 1):
                    for nx in (cx - 1, cx, cx + 1):
                        if 0 <= ny < h and 0 <= nx < w and m[ny, nx] and not label[ny, nx]:
                            label[ny, nx] = n
                            stack.append((ny, nx))
            sizes.append(cnt)
    if n <= 1:
        return a
    big = max(sizes)
    small = [i for i, c in enumerate(sizes) if i and c < big * keep]
    a = a.copy()
    a[np.isin(label, small), 3] = 0
    return a


def center_body(a: np.ndarray) -> np.ndarray:
    """每格以身體為中心左右對齊：原圖角色在畫布裡會左右飄，跳起來會撞到網站畫的繩子。"""
    w = a.shape[1]
    body = (a[..., 3] > 0) & (a[..., :3].max(-1) >= 50)
    xs = np.where(body)[1]
    if len(xs):
        shift = w // 2 - int(round(np.median(xs)))
        a = np.roll(a, shift, axis=1)
        if shift > 0:
            a[:, :shift, 3] = 0
        elif shift < 0:
            a[:, shift:, 3] = 0
    return a


def build_from_frames(name: str, folder: Path, cfg_dir: Path | None = None) -> Path:
    import re
    rows: dict[str, list[tuple[int, Path]]] = {}
    for f in folder.iterdir():
        m = re.fullmatch(r"(.+?)_(\d+)\.(png|webp)", f.name, re.I)
        if m and m.group(1).lower() in FRAME_ALIASES:
            rows.setdefault(FRAME_ALIASES[m.group(1).lower()], []).append((int(m.group(2)), f))
    missing = [k for k in ("tug", "jump", "shake") if k not in rows]
    if missing:
        raise SystemExit("缺少動作：" + "、".join(missing))
    frames = {k: [np.array(Image.open(f).convert("RGBA")) for _, f in sorted(v)][:COLS]
              for k, v in rows.items()}
    for k, v in frames.items():
        if len(v) < COLS:
            raise SystemExit(f"{k} 只有 {len(v)} 格，需要 {COLS} 格。")
        print(f"  {k}: {len(v)} 格")
    cfg = {}
    for d in (cfg_dir, folder):
        if d is not None and (d / "config.json").exists():
            cfg = json.loads((d / "config.json").read_text(encoding="utf-8"))
            break
    # 畫壞的格子先借別格用（config.json 的 replace）
    for dst, src in cfg.get("replace", {}).items():
        dk, dn = dst.rsplit("_", 1)
        sk, sn = src.rsplit("_", 1)
        dk, sk = FRAME_ALIASES.get(dk, dk), FRAME_ALIASES.get(sk, sk)
        if dk in frames and sk in frames:
            frames[dk][int(dn) - 1] = frames[sk][int(sn) - 1].copy()
            print(f"  {dst} 改用 {src}")
    if cfg.get("face") == "left":                  # 原圖側面朝左 → 翻成朝右，跟其他角色一致
        for k in SIDE_KEYS:
            if k in frames:
                frames[k] = [np.ascontiguousarray(a[:, ::-1]) for a in frames[k]]
        print("  側面動作原圖朝左 → 已翻成朝右")
    all_frames = [a for v in frames.values() for a in v]
    if len({a.shape for a in all_frames}) != 1:
        raise SystemExit("每張圖的大小要一樣。")
    # 不透明背景的話照樣去背景
    if (all_frames[0][0, 0, 3] > 20):
        frames = {k: [remove_bg(Image.fromarray(a)) for a in v] for k, v in frames.items()}
        all_frames = [a for v in frames.values() for a in v]
    b, ox, oy = pixel_block(all_frames)
    def native(a):
        a = a[oy:, ox:]
        h, w = a.shape[0] // b, a.shape[1] // b
        return a[b // 2: h * b: b, b // 2: w * b: b]       # 取每個大格子的中心點
    if b > 1:
        frames = {k: [native(a) for a in v] for k, v in frames.items()}
        print(f"  原圖放大 {b} 倍 → 原生每格 {frames['tug'][0].shape[1]}×{frames['tug'][0].shape[0]}")
    else:
        # 不是放大的像素格（高解析插畫風）：縮到每格高 HIRES_H，網站再用 2 倍密度顯示，大小跟其他角色一樣
        h0, w0 = all_frames[0].shape[:2]
        if h0 > HIRES_H:
            size = (max(1, round(w0 * HIRES_H / h0)), HIRES_H)
            def shrink(a):
                im = Image.fromarray(a, "RGBA").convert("RGBa").resize(size, Image.LANCZOS).convert("RGBA")
                px = np.array(im)
                px[..., 3] = np.where(px[..., 3] < 110, 0, 255)      # 邊緣不要半透明，不然會有一圈霧
                return px
            frames = {k: [shrink(a) for a in v] for k, v in frames.items()}
        print(f"  不是像素格的圖（插畫風）→ 每格縮成 {frames['tug'][0].shape[1]}×{frames['tug'][0].shape[0]}")
    if b > 1:   # 像素畫才檢查繩子；插畫風邊緣有很多獨特的淺色，會被誤當成繩子挖掉
        frames["jump"] = strip_rope(frames["jump"], [a for k, v in frames.items() if k != "jump" for a in v])
    else:
        frames["jump"] = [center_body(drop_fragments(a)) for a in frames["jump"]]
    # 開香檳：瓶子在身體哪一邊就是面向哪邊；AI 畫的有時跟拔河方向相反，統一成朝右（瓶子在右邊）
    def bottle_side(a):
        rgb = a[..., :3].astype(int)
        green = (a[..., 3] > 20) & (rgb[..., 1] > rgb[..., 0] + 25) & (rgb[..., 1] > rgb[..., 2] + 10)
        body = (a[..., 3] > 20) & (a[..., :3].max(-1) >= 50)
        if green.sum() < 4 or not body.any():
            return 0
        return 1 if np.median(np.where(green)[1]) >= np.median(np.where(body)[1]) else -1
    if sum(bottle_side(a) for a in frames["shake"]) < 0:
        frames["shake"] = [np.ascontiguousarray(a[:, ::-1]) for a in frames["shake"]]
        print("  開香檳：瓶子在左邊（朝左）→ 已翻成朝右")
    # 開香檳也每格以身體置中：網站把角色放在兩瓶中間，身體偏一邊會看起來沒站好
    frames["shake"] = [center_body(a) for a in frames["shake"]]
    # 只裁掉所有格子共同的上下空白，保留角色在畫布裡的相對位置（跳起來的高度不會不見）
    union = np.zeros(frames["tug"][0].shape[:2], bool)
    for v in frames.values():
        for a in v:
            union |= a[..., 3] > 20
    ys = np.where(union.any(1))[0]
    xs = np.where(union.any(0))[0]
    y0, y1 = max(0, ys[0] - 1), min(union.shape[0], ys[-1] + 2)
    # 左右對稱裁切（以畫布中線為準）：置中過的格子裁完還是置中
    cx = union.shape[1] // 2
    half = max(cx - xs[0], xs[-1] + 1 - cx) + 1
    x0, x1 = max(0, cx - half), min(union.shape[1], cx + half)
    fw, fh = x1 - x0, y1 - y0
    imgs = {k: [Image.fromarray(a[y0:y1, x0:x1].copy(), "RGBA") for a in v] for k, v in frames.items()}
    print(f"  輸出每格 {fw}×{fh}")
    return save_sheet(name, imgs, fw, fh, (0, 0, 0, -1, -1, -1, 0, 0))


SIDE_KEYS = ("idle", "tug", "jump", "shake", "win", "lose")   # 側面動作（網站假設朝右）
HIRES_H = 128          # 插畫風的圖縮到每格這麼高（＝像素角色 64 格的 2 倍密度）
BASE_H = 63            # 像素角色一格的高度（網站上的 1 倍大小）


def rope_fraction(tug: list[Image.Image], fh: int) -> float:
    """拔河時繩子在格子裡的高度（0～1）。
    只看身體中段（排除頭髮、腳、灰塵）；繩子會往一邊伸出去，在那一側的外圍找「像素最多的那一列」
    （繩子是橫線，一列很多點；垂下來的繩尾、頭髮一列只有一兩點）。"""
    ys_all = []
    for im in tug:
        m = np.array(im)[..., 3] > 20
        m[: int(fh * 0.25)] = False
        m[int(fh * 0.82):] = False
        xs = np.where(m.any(0))[0]
        if not len(xs):
            continue
        mid = float(np.median(np.where(m)[1]))
        right = xs.max() - mid > mid - xs.min()
        edge = int(xs.max() if right else xs.min())
        lo, hi = (int(mid + (edge - mid) * 0.45), edge + 1) if right else (edge, int(mid - (mid - edge) * 0.45) + 1)
        ys_all.append(float(np.argmax(m[:, lo:hi].sum(1))) / fh)
    return round(float(np.median(ys_all)), 3) if ys_all else 0.7


def save_sheet(name: str, rows: dict[str, list[Image.Image]], fw: int, fh: int, breathe) -> Path:
    """組成 8 欄 × 12 列；缺的列用替代動作補上。另外寫一個 <名字>.json：顯示倍率、拔河繩子高度。"""
    if "idle" not in rows:                     # 沒有待機：開香檳第 1 格上下呼吸
        base = rows["shake"][0]
        rows["idle"] = []
        for dy in breathe:
            f = Image.new("RGBA", (fw, fh), (0, 0, 0, 0))
            f.paste(base, (0, dy))
            rows["idle"].append(f)
    for k, alt in (("win", "idle"), ("lose", "idle"), ("idle_front", "idle"), ("win_front", "win"),
                   ("think_front", "idle_front"), ("tap_front", "idle_front"), ("talk_front", "idle_front"),
                   ("sing_front", "talk_front")):
        if k not in rows:
            rows[k] = rows[alt]
            print(f"  沒有 {k}，用 {alt} 代替")
    sheet = Image.new("RGBA", (fw * COLS, fh * len(ROW_KEYS)), (0, 0, 0, 0))
    for r, k in enumerate(ROW_KEYS):
        for i, im in enumerate(rows[k][:COLS]):
            sheet.alpha_composite(im, (i * fw, r * fh))
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / f"{name}.png"
    sheet.save(path, optimize=True)
    # k：圖的密度是網站 1 倍大小的幾倍（插畫風 2 倍、像素角色 1 倍），網站顯示時會除回來
    meta = {"k": max(1, round(fh / BASE_H)), "rope": rope_fraction(rows["tug"], fh)}
    meta |= {x: v for x, v in json.loads(old.read_text(encoding="utf-8")).items() if x in ("fist", "face", "up")} if (old := OUT / f"{name}.json").exists() else {}      # 手動調過的不要洗掉
    (OUT / f"{name}.json").write_text(json.dumps(meta), encoding="utf-8")
    print(f"  顯示倍率 {meta['k']}、拔河繩子高度 {meta['rope']}")
    return path


# ---------------- 選填的選角動作 ----------------

def eight_people(a: np.ndarray) -> list[np.ndarray]:
    """一列圖 → 8 格。不用 cells_of_row：出拳、火焰比站著寬很多，那邊會把站著的格子當成雜點併掉，
    再平均切就會切到拳頭。這裡夠高、又不是細碎一點點的才算人（其他是火花），數不到剛好 8 個人就停下來，不硬切。"""
    m = a[..., 3] > 40
    proj = m.sum(0)
    bs = bands(np.where(proj > max(1, proj.max() * 0.01), proj, 0), max(2, len(proj) // 200))
    size = [(int(m[:, x0:x1].any(1).sum()), int(proj[x0:x1].sum())) for x0, x1 in bs]      # 高度、面積
    tall, big = (max(v, default=0) for v in (list(zip(*size)) or [(), ()]))
    people = [b for b, (h, n) in zip(bs, size) if h > tall * 0.45 and n > big * 0.05]
    if len(people) != COLS:
        raise SystemExit(f"數到 {len(people)} 個人，需要剛好 {COLS} 個：格數不對，或相鄰兩格黏在一起，請重新生成。")
    for b in bs:                               # 飛出去的火花算給最近的人
        if b not in people:
            p = min(people, key=lambda p: max(p[0] - b[1], b[0] - p[1]))
            p[:] = min(p[0], b[0]), max(p[1], b[1])
    return [a[:, x0:x1] for x0, x1 in people]


def check_bg(name: str, img: Image.Image) -> None:
    """衣服跟背景太像（牛仔褲配深藍底）去背會把腿挖掉：先拿現有的待機圖貼在同色背景上試一次，會破就停下來。"""
    a = np.array(img.convert("RGBA"))
    edge = np.concatenate([a[0], a[-1], a[:, 0], a[:, -1]])
    path = OUT / f"{name}.png"
    if not path.exists() or (edge[:, 3] < 20).mean() > 0.6:      # 新角色沒得比；已經去背的不用查
        return
    old = Image.open(path).convert("RGBA")
    n = json.loads(path.with_suffix(".json").read_text(encoding="utf-8")).get("rows", len(ROW_KEYS))
    idle = old.crop((0, 0, old.width, old.height // n))
    test = Image.new("RGBA", (idle.width + 8, idle.height + 8), (*np.median(edge[:, :3], axis=0).astype(int).tolist(), 255))
    test.alpha_composite(idle, (4, 4))
    lost = (remove_bg(test)[4:-4, 4:-4, 3][np.array(idle)[..., 3] > 0] == 0).mean()
    if lost > 0.03:
        raise SystemExit(f"{name} 身上約 {lost:.0%} 的顏色跟這張圖的背景太像，去背會破洞。"
                         "請把背景改成綠色 #00B140 重新生成。")


def load_extra(name: str) -> dict[str, list[np.ndarray]]:
    """有放的選填動作，每種 8 格、已去背、朝右。"""
    folder = SRC / f"{name}_frames"
    cfg = next((json.loads(p.read_text(encoding="utf-8"))
                for p in (folder / "config.json", folder / "frames" / "config.json") if p.exists()), {})
    dirs = ((folder / "frames", cfg.get("face") == "left"), (folder, cfg.get("face") == "left"),
            (ROOT / "static" / "DS_party" / name / "frames", True))
    out = {}
    for k in EXTRA_KEYS:
        flip = True
        if p := find(name, k):
            print(f"  {p.name} → {k}")
            img = Image.open(p)
            check_bg(name, img)
            cells = eight_people(remove_bg(img))
        else:
            d, flip = next(((d, f) for d, f in dirs if (d / f"{k}_1.png").exists()), (None, True))
            if d is None:
                continue
            files = [d / f"{k}_{i}.png" for i in range(1, COLS + 1)]
            if lost := [f.name for f in files if not f.exists()]:
                raise SystemExit(f"{k} 少了：{'、'.join(lost)}")
            print(f"  {d.relative_to(ROOT)}/{k}_1～{COLS}.png → {k}")
            cells = [remove_bg(Image.open(f)) for f in files]
        out[k] = [np.ascontiguousarray(a[:, ::-1]) if flip else a for a in cells]
    return out


def merge_colors(sheet: Image.Image, limit=255) -> Image.Image:
    """存成 256 色（1 色透明），做法是反覆把最像的兩色併成一色。
    不用 import_party 的 to_palette：它會整張重新選色，原本動作的色紙、香檳瓶會走色，重跑幾次更明顯。"""
    a = np.array(sheet)
    solid = a[..., 3] > 0
    colors, idx, n = np.unique(a[solid][:, :3], axis=0, return_inverse=True, return_counts=True)
    c = colors.astype(np.int64)
    dist = ((c[:, None] - c[None]) ** 2).sum(-1).astype(float)
    np.fill_diagonal(dist, np.inf)
    to = np.arange(len(c))
    for _ in range(len(c) - limit):
        i, j = sorted(divmod(int(dist.argmin()), len(c)), key=lambda v: -n[v])     # 留用得比較多的 i
        to[to == j] = i
        n[i] += n[j]
        dist[j] = dist[:, j] = np.inf
    used, slot = np.unique(to, return_inverse=True)
    px = np.full(solid.shape, 255, np.uint8)
    px[solid] = slot.reshape(-1)[idx.reshape(-1)]
    out = Image.fromarray(px, "P")
    out.putpalette((colors[used].reshape(-1).tolist() + [0] * 768)[:765] + [0, 0, 0])
    return out


def add_extra(path: Path, extra: dict[str, list[np.ndarray]]) -> None:
    """把選填動作接到現有角色圖的第 12、13 列。身高、腳底位置照現有的待機第 1 格；
    手臂或火焰放不下時把每一格一起加大（左右對稱、往上加），原本的動作在網站上的大小和位置不變。"""
    from import_party import alpha, body_x, resize, stand_height, to_palette      # 它會 import 這支，放最上面會互相卡住
    old = Image.open(path)
    paletted = old.mode == "P"                 # import_party.py 轉的是 256 色；維持 256 色，檔案才不會變成三、四倍大
    old = old.convert("RGBA")
    meta_path = path.with_suffix(".json")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    k, n = meta["k"], meta.get("rows", len(ROW_KEYS))
    fw, fh = old.width // COLS, old.height // n
    stand = alpha(np.array(old.crop((0, 0, fw, fh))))
    pad = fh - 1 - int(np.where(stand.any(1))[0][-1])
    half, up, new = -(-fw // 2), fh, {}
    for key, cells in extra.items():
        bodies = [drop_fragments(a, keep=.35) for a in cells]
        scale = stand_height(stand) / stand_height(alpha(bodies[0]))
        masks = [alpha(resize(a, scale)) for a in bodies]
        ys = [int(np.where(m.any(1))[0][-1]) + 1 for m in masks]
        if key == "rage":                      # 火焰會畫到腳底下，地面看第 1 格（還沒冒火）
            ys = [ys[0]] * COLS
        new[key] = []
        for a, m, y in zip(bodies if key == "fight" else cells, masks, ys):     # 出拳只留人，發火保留特效
            a, x = resize(a, scale), body_x(m)
            r, c = np.where(alpha(a)[:y + pad])
            half = max(half, -(-(max(x - c.min(), c.max() + 1 - x) + k) // k) * k)
            up = max(up, -(-(y - r.min() + pad + k) // k) * k)
            new[key].append((a, x, y))
    rows = len(ROW_KEYS) + (2 if "rage" in new or n == 14 else 1)      # 沒有 rage 就不補：網站會用出拳架勢加火焰
    sheet = Image.new("RGBA", (half * 2 * COLS, up * rows))
    for r in range(rows):
        key = (ROW_KEYS + EXTRA_KEYS)[r]
        src = r if r < n else ROW_KEYS.index("win")
        for i in range(COLS):
            cell = Image.new("RGBA", (half * 2, up))
            if key in new:
                a, x, y = new[key][i]
                cell.paste(Image.fromarray(a, "RGBA"), (half - x, up - pad - y))
            else:
                cell.paste(old.crop((i * fw, src * fh, (i + 1) * fw, (src + 1) * fh)), (half - fw // 2, up - fh))
            sheet.paste(cell, (i * half * 2, r * up))
    if paletted:
        for key in new:                        # 新的列先減到 256 色，合併才不會太慢
            box = (0, (r := EXTRA_KEYS.index(key) + len(ROW_KEYS)) * up, sheet.width, (r + 1) * up)
            sheet.paste(to_palette(sheet.crop(box)).convert("RGBA"), box)
        merge_colors(sheet).save(path, optimize=True, transparency=255)
    else:
        sheet.save(path, optimize=True)
    meta |= {"rope": round((up - fh + meta["rope"] * fh) / up, 3), "rows": rows}
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    print(f"  加上 {'、'.join(extra)} → {rows} 列，每格 {half * 2}×{up}")


def build(name: str) -> Path:
    extra = load_extra(name)
    path = OUT / f"{name}.png"
    has_base = any(find(name, k) for k in ("sheet", "tug", "jump", "shake")) or \
        any((SRC / f"{name}_frames").rglob("tug*_1.*"))
    if has_base or not (extra and path.exists()):
        path = build_base(name)
    if extra:
        add_extra(path, extra)
    return path


def build_base(name: str) -> Path:
    folder = SRC / f"{name}_frames"
    if folder.is_dir():
        # 新版資料夾：圖放在 <名字>_frames/frames/，旁邊另有 sheets/（整張圖，用不到）
        if (folder / "frames").is_dir():
            return build_from_frames(name, folder / "frames", cfg_dir=folder)
        return build_from_frames(name, folder)
    rows = load_rows(name)
    missing = [k for k in ("tug", "jump", "shake") if k not in rows]
    if missing:
        raise SystemExit("缺少動作：" + "、".join(missing))
    tallest = max(h for _, h in rows.values())
    scale = (CH - 4) / tallest                  # 全部同一個比例：最高的那列剛好塞滿
    imgs = {k: [to_cell(c, scale) for c in cells] for k, (cells, _) in rows.items()}
    return save_sheet(name, imgs, CW, CH, (0, 0, -1, -2, -2, -1, 0, 0))


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("用法：python3 tools/import_sheet.py <名字>")
    for n in sys.argv[1:]:
        print(n)
        print("✓", build(n).relative_to(ROOT))

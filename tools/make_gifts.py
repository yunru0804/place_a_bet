"""做出網站用的禮物總圖 static/gifts.png（1～99 號，一排 10 個，一格 168×168）。

1. gifts_24/gift_<號碼>.png：現成的禮物圖（168×168、透明背景），有這個號碼就用它
2. 沒有圖的號碼（目前是 25 號以後）：程式畫一個像素禮物盒，48×48 像素放大 3 倍

換圖或加圖後重跑：python tools/make_gifts.py   （需要 Pillow）
"""
from pathlib import Path
from PIL import Image

N, K, COLS, ROWS = 48, 3, 10, 10
CELL = 168
ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "gifts_24"
OUT = ROOT / "static" / "gifts.png"

# (包裝紙, 緞帶, 花紋色, 花紋)
CREAM, GOLD, RED, GREEN, WHITE = "#fff0cf", "#f2bd3c", "#cf3038", "#23834f", "#f4f1ea"
STYLES = [
    ("#c9303a", GOLD, "#f0a0a0", "dots"), ("#2f74b8", WHITE, "#a9d4f2", "snow"),
    ("#e9dcc0", RED, "#cf6a5c", "stripe"), ("#7a4bb0", GOLD, "#c6a2ea", "star"),
    ("#e07a2c", CREAM, "#f8c078", "check"), ("#2a9a94", RED, "#93e0d4", "dots"),
    ("#e07ba0", WHITE, "#fbd0de", "heart"), ("#34406e", GOLD, "#8fa0dc", "star"),
    ("#86a83a", RED, "#d3e48c", "stripe"), ("#8a5634", CREAM, "#c48f62", "snow"),
    ("#d9a52e", RED, "#f7dc86", "check"), ("#5aa7dc", GOLD, "#c8e8fa", "heart"),
    ("#8c2348", GOLD, "#d4708e", "snow"), ("#8d95a3", RED, "#ccd3de", "dots"),
    ("#e8604c", WHITE, "#fbb4a2", "star"),
]
MOTIF = {
    "dots": ["........", ".##.....", ".##.....", "........", "........", ".....##.", ".....##.", "........"],
    "snow": ["...#......", ".#.#.#....", "..###.....", "#######...", "..###.....", ".#.#.#....", "...#......", "........#.", ".......###", "........#."],
    "star": ["..#.......", ".###......", "#####.....", ".###......", ".#.#......", "..........", ".......#..", "......###.", ".......#..", ".........."],
    "heart": [".#.#......", "#####.....", "#####.....", ".###......", "..#.......", "......#.#.", ".....#####", ".....#####", "......###.", ".......#.."],
}
# 8×12 的粗體數字（筆畫 2～3 像素）
G = {
    "0": ".######.|########|###..###|###..###|###..###|###..###|###..###|###..###|###..###|###..###|########|.######.",
    "1": "...###..|..####..|.#####..|.#####..|...###..|...###..|...###..|...###..|...###..|...###..|.#######|.#######",
    "2": ".######.|########|###..###|.....###|.....###|....####|...####.|..####..|.####...|####....|########|########",
    "3": ".######.|########|###..###|.....###|.....###|..#####.|..#####.|.....###|.....###|###..###|########|.######.",
    "4": "....###.|...####.|..#####.|.######.|.##.###.|###.###.|##..###.|########|########|....###.|....###.|....###.",
    "5": "########|########|###.....|###.....|#######.|########|.....###|.....###|.....###|###..###|########|.######.",
    "6": ".######.|########|###..###|###.....|###.....|#######.|########|###..###|###..###|###..###|########|.######.",
    "7": "########|########|.....###|.....###|....###.|....###.|...###..|...###..|..###...|..###...|..###...|..###...",
    "8": ".######.|########|###..###|###..###|########|.######.|########|###..###|###..###|###..###|########|.######.",
    "9": ".######.|########|###..###|###..###|###..###|########|.#######|.....###|.....###|###..###|########|.######.",
}


def rgb(h):
    return tuple(int(h[i:i + 2], 16) for i in (1, 3, 5))


def mix(a, b, t):
    return tuple(round(x + (y - x) * t) for x, y in zip(a, b))


def ramp(c):
    """暗 → 亮五階；暗面偏紫、亮面偏暖，像角色衣服的配色"""
    return [mix(c, (28, 10, 40), .62), mix(c, (34, 12, 48), .36), c, mix(c, (255, 236, 190), .28), mix(c, (255, 250, 228), .6)]


def ink(c):
    return mix(c, (18, 8, 22), .84)


def gift(no):
    wrap, rib, pat, kind = STYLES[(no - 1) % len(STYLES)]
    W, R, P = ramp(rgb(wrap)), ramp(rgb(rib)), ramp(rgb(pat))
    ow, orb = ink(rgb(wrap)), ink(rgb(rib))
    px = {}

    def motif(x, y):
        if kind == "stripe":
            return (x + y) % 8 < 3
        if kind == "check":
            return (x // 4 + y // 4) % 2 == 0
        m = MOTIF[kind]
        return m[y % len(m)][x % len(m[0])] == "#"

    def tone(x, y, x0, x1, y0, y1):
        """左邊受光、右邊和底部變暗，交界用抖色"""
        d, e = (x + y) % 2, x1 - x
        if x == x0 or (x == x0 + 1 and d):
            return 3
        if e < 3 or y == y1:
            return 0 if e < 1 or y == y1 and d else 1
        if e < 7 and (d or e < 5) or y == y1 - 1 and d:
            return 1
        return 2

    def slab(x0, x1, y0, y1, oy=0):
        for y in range(y0 - 1, y1 + 2):
            for x in range(x0 - 1, x1 + 2):
                edge = x in (x0 - 1, x1 + 1), y in (y0 - 1, y1 + 1)
                if all(edge):
                    continue
                if any(edge):
                    px[x, y] = ow
                else:
                    px[x, y] = (P if motif(x + 1, y + oy) else W)[tone(x, y, x0, x1, y0, y1)]

    slab(5, 42, 25, 45)                                   # 盒身
    for x in range(5, 43):                                # 蓋子落在盒身上的影子
        px[x, 25] = W[0]
        px[x, 26] = W[0] if x % 2 else W[1]
    slab(3, 44, 15, 23, 3)                                # 蓋子
    for x in range(4, 44):                                # 蓋子上緣的亮邊
        px[x, 15] = W[4] if x < 34 else W[3]
        if x % 2 and x < 38:
            px[x, 16] = W[3]

    for y in range(15, 46):                               # 直緞帶
        if y == 24:
            continue
        for x in range(19, 29):
            c = orb if x in (19, 28) else R[4] if x == 21 else R[3] if x in (20, 22) else R[1] if x > 25 else R[2]
            if x == 25 and y % 2:
                c = R[1]
            if y in (25, 26) and c != orb:
                c = R[0] if x > 22 else R[1]
            px[x, y] = c

    def blob(inside, shade):
        pts = {(x, y) for x in range(N) for y in range(N) if inside(x, y)}
        for x, y in pts:
            for p in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
                if p not in pts:
                    px[p] = orb
        for x, y in pts:
            px[x, y] = R[shade(x, y)]

    # 垂在蓋子上的兩條尾巴
    for s in (-1, 1):
        def tail(x, y, s=s):
            t = (x - 23.5) * s
            return 13 <= y <= 21 and abs(t - (2.5 + (y - 12) * .95)) < 2.4 and not (y == 21 and abs(t - 11) < 1)
        blob(tail, lambda x, y, s=s: 1 if (x + y) % 2 and y > 16 else 3 if s < 0 and y < 17 else 2)
    # 兩個緞帶圈（往外翹），中間的洞看得到暗面
    for s in (-1, 1):
        def uv(x, y, s=s):
            t, v = (x - 23.5) * s - 9, y - 8
            return t * .94 - v * .34, t * .34 * 1 + v * .94
        def loop(x, y, f=uv):
            a, b = f(x, y)
            return (a / 8.6) ** 2 + (b / (5.4 + a * .12)) ** 2 < 1
        def lit(x, y, f=uv, s=s):
            a, b = f(x, y)
            h = ((a - .6) / 4.6) ** 2 + ((b - .5) / 2.2) ** 2
            if h < 1:
                return 0
            if b < -2.6:
                return 4 if s < 0 and -3 < a < 4 else 3
            if a < -4.5 or b > 3.2:
                return 1
            return 3 if b < -1.6 and (x + y) % 2 else 1 if b > 2 and (x + y) % 2 else 2
        blob(loop, lit)
    # 中間的結
    blob(lambda x, y: 20 <= x <= 27 and 7 <= y <= 14 and not (x in (20, 27) and y in (7, 14)),
         lambda x, y: 4 if x in (21, 22) and y in (8, 9) else 3 if x < 23 and y < 12 else 1 if x > 25 or y > 12 else 2)

    # 號碼牌
    s = str(no)
    w = len(s) * 8 + (len(s) - 1) * 2
    x0, y0 = 24 - w // 2, 30
    paper, dark = rgb("#fff6df"), rgb("#2a1526")
    for y in range(y0 - 3, y0 + 15):
        for x in range(x0 - 4, x0 + w + 4):
            ex, ey = x in (x0 - 4, x0 + w + 3), y in (y0 - 3, y0 + 14)
            if ex and ey:
                continue
            px[x, y] = dark if ex or ey else rgb("#d9bf94") if x == x0 + w + 2 or y == y0 + 13 else paper
    for i, ch in enumerate(s):
        for y, row in enumerate(G[ch].split("|")):
            for x, v in enumerate(row):
                if v == "#":
                    px[x0 + i * 10 + x, y0 + y] = dark
    return px


def drawn(no):
    im = Image.new("RGBA", (N, N))
    for (x, y), c in gift(no).items():
        if 0 <= x < N and 0 <= y < N:
            im.putpixel((x, y), (*c, 255))
    return im.resize((N * K, N * K), Image.NEAREST)


def main():
    sheet = Image.new("RGBA", (COLS * CELL, ROWS * CELL))
    used = 0
    for no in range(1, 100):
        f = SRC / f"gift_{no}.png"
        if f.exists():
            im = Image.open(f).convert("RGBA")
            if im.size != (CELL, CELL):
                raise SystemExit(f"{f.name} 是 {im.size}，要 {CELL}×{CELL}")
            used += 1
        else:
            im = drawn(no)
        x, y = no % COLS * CELL, no // COLS * CELL
        sheet.paste(im, (x + (CELL - im.width) // 2, y + CELL - 4 - im.height if im.height < CELL else y))
    sheet.save(OUT, optimize=True)
    print(OUT, f"{used} 張現成的圖", OUT.stat().st_size // 1024, "KB")


if __name__ == "__main__":
    main()

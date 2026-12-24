"""產生 static/stages/shadow-<隊伍>.png：沒有角色圖的人在選角畫面用的剪影，外套照隊伍上色。
8 欄 × 4 列：待機、出拳、爆氣、只有火焰（燒在大家背後，才不會蓋到後排的臉）。

用法：python3 tools/make_shadow.py（需要 Pillow）"""
import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageChops, ImageFilter
K, FW, FH, SS = 3, 72, 74, 4                       # 每單位 3px；一格 72×74 單位；放大 4 倍畫再縮
W, H = FW * K, FH * K
OUT, FACE = '#0d1119', ('#323c4e', '#222a38', '#566379')
DIR = Path(__file__).resolve().parent.parent / 'static' / 'stages'
# 隊伍: 外套亮、中、暗、最暗，帽帶
COATS = {'none': ('#8b99b0', '#566379', '#323c4e', '#222a38', '#e2b85a'), 'red': ('#ff9c86', '#d4504a', '#8a2632', '#561420', '#ffd84a'),
         'yellow': ('#fff0a0', '#e0ab2f', '#94681a', '#5c3f10', '#fff6d0'), 'green': ('#c2f7b0', '#5fb868', '#2f7544', '#1b4a2c', '#ffd84a')}
P = lambda x, y: ((FW / 2 + x) * K * SS, (FH - 1 - y) * K * SS)

def mask(draw):
    m = Image.new('L', (W * SS, H * SS)); draw(ImageDraw.Draw(m)); return m.resize((W, H), Image.BOX).point(lambda v: 255 * (v > 127))
def limb(*pts, r):
    def f(d):
        for (x0, y0), (x1, y1) in zip(pts, pts[1:]): d.line([P(x0, y0), P(x1, y1)], fill=255, width=round(r * 2 * K * SS))
        for x, y in pts: ball(d, x, y, r)
    return mask(f)
def ball(d, x, y, r, ry=None):
    ry = ry or r; d.ellipse([P(x - r, y + ry), P(x + r, y - ry)], fill=255)
def poly(*pts): return mask(lambda d: d.polygon([P(*p) for p in pts], fill=255))
def knee(a, b, l, side):                             # 兩節肢體：給兩端，算出中間關節
    dx, dy = b[0] - a[0], b[1] - a[1]; d = min(math.hypot(dx, dy) or .01, l * 1.98); h = math.sqrt(l * l - d * d / 4)
    return ((a[0] + b[0]) / 2 - dy / d * h * side, (a[1] + b[1]) / 2 + dx / d * h * side)

def paint(im, m, base=None, lo=None, hi=None, n=3):
    """一個部位：深色外框 + 三段硬切明暗（光從左上來）"""
    base, lo, hi = base or MID, lo or LO, hi or HI
    im.paste(OUT, mask=m.filter(ImageFilter.MaxFilter(3)))
    im.paste(base, mask=m)
    im.paste(lo, mask=ImageChops.subtract(m, ImageChops.offset(m, -n, -n)))
    im.paste(hi, mask=ImageChops.subtract(m, ImageChops.offset(m, n - 1, n - 1)))

def figure(hip, lean, fr, bk, feet=(-10, 9), eye='#e8edf5', aura=None, spark=None, tilt=0, body=True):
    im = Image.new('RGBA', (W, H))
    neck = (hip[0] + lean, hip[1] + 16.5); head = (neck[0] + 1.6, neck[1] + 6.2)
    if aura is not None:
        for col, grow in (('#e0561b', 1.0), ('#ffb52e', .72), ('#fff1b0', .42)):
            pts = []
            for i in range(19):                                    # 火焰：左右對稱的尖角，每格換高度
                a = i / 18; x = -21 + 42 * a; peak = i % 2 * (6 + 7 * ((i * 7 + aura * 5) % 11) / 10)
                pts.append((hip[0] + 1 + x * (.62 + .38 * grow), (4 + (48 + 0) * math.sin(math.pi * a) ** .55 + peak) * (.55 + .45 * grow)))
            im.paste(col, mask=poly(*pts))
    if not body: return im
    sb, sf = (neck[0] - 3.4, neck[1] - 2.6), (neck[0] + 2.6, neck[1] - 3)
    dark = dict(base=LO, lo=DARK, hi=MID)
    paint(im, limb(sb, knee(sb, bk, 7.6, -1), bk, r=2.7), **dark); paint(im, mask(lambda d: ball(d, *bk, 3.3)), **dark)       # 後手
    for x, s in ((feet[0], dark), (feet[1], {})):                 # 腿、鞋
        h0 = (hip[0] + (-1.6 if x == feet[0] else 1.6), hip[1]); f = (x, 2.2)
        paint(im, limb(h0, knee(h0, f, 10.6, 1), f, r=3.3), **s)
        paint(im, poly((x - 3, 3.6), (x + 2, 4), (x + 6.6, 1.4), (x + 6.6, 0), (x - 3.4, 0)), **s)
    paint(im, poly((hip[0] - 5, hip[1] - 4), (neck[0] - 7, neck[1] - 2), (neck[0] - 3.5, neck[1] + 1.4), (neck[0] + 3.5, neck[1] + 1.4),
                   (neck[0] + 6.4, neck[1] - 2.6), (hip[0] + 5.4, hip[1] - 4)), n=4)                                          # 外套
    paint(im, mask(lambda d: ball(d, *head, 5, 5.6)), base=FACE[0], lo=FACE[1], hi=FACE[2])                                          # 臉（藏在帽簷陰影裡）
    im.paste(eye, mask=poly((head[0] + 1.6, head[1] + .9), (head[0] + 4.6, head[1] + 1.5), (head[0] + 4.6, head[1] + .1), (head[0] + 2, head[1] - .1)))
    paint(im, poly((neck[0] - 5.4, neck[1] + 3.8), (neck[0] - 4, neck[1] - 2), (neck[0] + 4.4, neck[1] - 3), (neck[0] + 5.6, neck[1] + 1.6), (neck[0] + 1.5, neck[1] + .2)))   # 立領
    c, s = math.cos(tilt), math.sin(tilt); T = lambda x, y: (head[0] + x * c - y * s, head[1] + 3 + x * s + y * c)
    paint(im, poly(T(-5.4, 0), T(-4.8, 6.4), T(-1.6, 7.6), T(.4, 6.6), T(3, 7.4), T(5, 5.6), T(5.8, 0)))                       # 帽子
    im.paste(BAND, mask=poly(T(-5.5, .8), T(-5.3, 2.7), T(5.4, 2.7), T(5.7, .8)))
    paint(im, poly(T(-9.4, .9), T(-8, -.6), T(8, -1.2), T(10.4, -.4), T(9, 1.2), T(-8, 1.5)), n=2)
    paint(im, limb(sf, knee(sf, fr, 7.8, -1), fr, r=2.9)); paint(im, mask(lambda d: ball(d, *fr, 3.7)))                         # 前手
    if spark:
        x, y = fr[0] + 2, fr[1]
        for col, r in (('#ffb52e', spark), ('#fff6d0', spark * .55)):
            im.paste(col, mask=poly(*[(x + math.cos(i * math.pi / 8) * r * (1 if i % 2 else .36), y + math.sin(i * math.pi / 8) * r * (1 if i % 2 else .36)) for i in range(16)]))
    return im

for team, (HI, MID, LO, DARK, BAND) in COATS.items():
    wave = lambda i: math.sin(i / 8 * math.tau)
    idle = [figure((0, 20.4 + .9 * wave(i)), 1.6, (12 + .8 * wave(i + 2), 31 + 1.5 * wave(i + 1)), (6.4, 28 + 1.3 * wave(i + 3))) for i in range(8)]
    st = dict(hip=(0, 20.4), lean=1.6, fr=(12, 31), bk=(6.4, 28))
    fight = [figure(**st),
             figure((-2.5, 18.6), -1.5, (3, 29), (-6, 25), tilt=.06),
             figure((-4, 17.6), -3, (-2, 27), (-9, 24), tilt=.1),
             figure((3, 18), 6, (25, 33), (2, 26), (-13, 11), spark=8, tilt=-.08),
             figure((3.4, 18), 6.4, (26, 33), (2, 26), (-13, 11), spark=6.5, tilt=-.08),
             figure((3, 18.2), 6, (25, 33), (2, 26), (-13, 11), tilt=-.06),
             figure((1.6, 19.4), 3.4, (17, 32), (5, 27), (-11.5, 10)),
             figure(**st)]
    rage = [figure((0, 17), 2.4, (9, 22), (-6, 21), tilt=-.08),
            figure((0, 15.6), 3, (8, 19), (-6, 18), eye='#ffd84a', tilt=-.12)]
    rage += [figure((0, 20.8 + (i % 2) * .5), 0, (12.5, 24 + i % 2), (-11.5, 24 + i % 2), (-11, 10), eye='#ffd84a', tilt=.05) for i in range(6)]
    fire = [figure((0, 20.8), 0, (0, 0), (0, 0), aura=i, body=False) for i in range(8)]
    sheet = Image.new('RGBA', (W * 8, H * 4))
    for r, row in enumerate((idle, fight, rage, fire)):
        for i, f in enumerate(row): sheet.paste(f, (i * W, r * H))
    sheet.quantize(32, method=Image.Quantize.FASTOCTREE).save(DIR / f'shadow-{team}.png', optimize=True)

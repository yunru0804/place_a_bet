"""換上一個人的角色圖：一包 13 個動作（fight 可以沒有）× 8 格的 zip（或資料夾）→ static/chars/<名字>.png。

用法：python3 tools/add_person.py ~/Downloads/amy.zip            # 名字用檔名，會自動對到網站上的玩家
      python3 tools/add_person.py ~/Downloads/新圖.zip Amy        # 檔名不是名字時，自己寫
      python3 tools/add_person.py ~/Downloads/amy.zip --look      # 只產生預覽圖，不換上去

每格 336×384、透明背景，檔名 <動作>_<1～8>.png，放在哪一層資料夾都可以。
它會先修切圖常見的問題（切到隔壁格的手或特效還回去、接縫補起來、跳繩的繩子拿掉、小破洞補起來），
再交給 import_party.py、import_sheet.py 轉檔。全部成功才會換上去；舊圖留在 static/DS_party_bk/。
預覽圖放在 zip 旁邊（<名字>_預覽.png），換完請看一眼。
"""

import io
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import warnings
import zipfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

warnings.simplefilter("ignore")
try:
    import numpy as np
    from PIL import Image
except ImportError:
    if sys.executable != "/usr/bin/python3" and os.path.exists("/usr/bin/python3"):     # Mac 內建的那個通常有
        os.execv("/usr/bin/python3", ["/usr/bin/python3", *sys.argv])
    sys.exit("這台電腦的 python3 少了套件，先執行：python3 -m pip install --user pillow numpy")

import import_party
import import_sheet

ROOT = import_sheet.ROOT
W, H = 336, 384
ACTIONS = ["idle", "tug_of_war", "jump_rope", "champagne", "win", "lose", "idle_front", "win_front",
           "think_front", "tap_front", "talk_front", "sing_front", "fight"]
SEAM = ("champagne", "win", "lose", "win_front", "think_front", "tug_of_war", "fight")      # 特效或手常跨到隔壁格的動作
FLOOR = 290                  # 這個高度以下是腳邊：繩子顏色的都是繩子，不是手把


def spread(m, n=1, corners=True):
    """往外長 n 圈。補一圈空白再算，才不會從另一邊繞進來。"""
    for _ in range(n):
        p = np.pad(m, 1)
        q = p[1:-1, 1:-1] | p[:-2, 1:-1] | p[2:, 1:-1] | p[1:-1, :-2] | p[1:-1, 2:]
        m = q | p[:-2, :-2] | p[:-2, 2:] | p[2:, :-2] | p[2:, 2:] if corners else q
    return m


def label(m, corners=True):
    """相連的像素編同一號（1 開始）。"""
    h, w = m.shape
    out, n = np.zeros((h, w), np.int32), 0
    near = [(-1, 0), (1, 0), (0, -1), (0, 1)] + [(-1, -1), (-1, 1), (1, -1), (1, 1)] * corners
    for y, x in zip(*np.where(m)):
        if out[y, x]:
            continue
        n += 1
        out[y, x], todo = n, [(y, x)]
        while todo:
            cy, cx = todo.pop()
            for dy, dx in near:
                a, b = cy + dy, cx + dx
                if 0 <= a < h and 0 <= b < w and m[a, b] and not out[a, b]:
                    out[a, b] = n
                    todo.append((a, b))
    return out, n


def read_pack(src: Path) -> dict[str, list[np.ndarray]]:
    """只讀認得的檔名，在記憶體裡開，不把 zip 解壓到硬碟。"""
    want = re.compile(rf"(?:^|/)({'|'.join(ACTIONS)})_([1-8])\.png$", re.I)
    if src.is_dir():
        found = [(p.relative_to(src).as_posix(), p.read_bytes) for p in sorted(src.rglob("*.png"))]
    elif zipfile.is_zipfile(src):
        z = zipfile.ZipFile(src)
        found = [(i.filename, lambda i=i: z.read(i)) for i in z.infolist() if i.file_size < 5_000_000]
    else:
        sys.exit(f"打不開 {src}：要給 zip 檔或資料夾。")
    cells = {}
    for name, read in found:
        if "__MACOSX" in name or not (m := want.search(name)):
            continue
        key = (m[1].lower(), int(m[2]))
        if key in cells:
            sys.exit(f"{key[0]}_{key[1]}.png 有兩張，不知道要用哪一張。包裡只留一個人的一套圖。")
        try:
            im = Image.open(io.BytesIO(read()))
            im.load()
        except Exception:
            sys.exit(f"{name} 打不開，圖可能壞了，請重新匯出。")
        if im.size != (W, H):
            sys.exit(f"{name} 是 {im.width}×{im.height}，每格要 {W}×{H}。")
        cells[key] = np.array(im.convert("RGBA"))
        if (cells[key][..., 3] == 0).mean() < .2:
            sys.exit(f"{name} 的背景不是透明的，請先去背。")
        if not cells[key][..., 3].any():
            sys.exit(f"{name} 是空的。")
    acts = ACTIONS if any(a == "fight" for a, _ in cells) else ACTIONS[:-1]          # fight 是選填的：整組沒有就轉 12 個動作
    if lost := [f"{a}_{i}" for a in acts for i in range(1, 9) if (a, i) not in cells]:
        sys.exit(f"少了 {len(lost)} 張：{'、'.join(lost[:12])}{'…' if len(lost) > 12 else ''}")
    return {a: [cells[a, i] for i in range(1, 9)] for a in acts}


def shrink(m, n):
    return ~spread(~m, n, corners=False)


def find_rope(cells):
    """繩子的顏色、粗細每包不一樣：又細又長的那一條就是繩子。回傳 (顏色, 縮幾圈會不見)，沒畫繩子是 None。"""
    found, thick = [], []
    for c in cells:
        solid = c[..., 3] > 0
        part, n = label(solid & ~spread(shrink(solid, 6), 8, corners=False))
        long = lambda k: max(np.ptp(v) for v in np.where(part == k))
        if n and long(k := max(range(1, n + 1), key=long)) >= 80:
            px = c[part == k][:, :3]
            found.append(px[px.max(1) > 90])             # 不算黑描邊
            thick.append(next(t for t in range(1, 9) if shrink(part == k, t).sum() <= .02 * len(px)))
    return (np.median(np.concatenate(found), 0), int(np.median(thick))) if len(found) > 1 else None


def like(cell, color):
    """跟這個顏色相近，或是它比較暗的陰影。"""
    c = cell[..., :3].astype(float)
    return (cell[..., 3] > 0) & np.any([((c - color * t) ** 2).sum(-1) < (75 * t) ** 2 for t in (1, .8, .62, .5)], 0)


def no_rope(cell, color, thick, worn):
    """跳繩拿掉繩子，留手把（網站自己會畫繩子）。worn：身上也有這個顏色，只動細的地方。"""
    solid = cell[..., 3] > 0
    same = like(cell, color)
    if worn:
        same &= ~spread(shrink(solid, 6), 8, corners=False)
    part, _ = label(same)
    low = np.arange(H)[:, None] > FLOOR
    rope = same & ((np.bincount(part.ravel())[part] > 60) | low)
    grip = spread(shrink(rope, thick + 1), thick + 2, corners=False) & ~low      # 手把比繩子粗：縮幾圈還在的地方再長回來
    gone = rope & ~grip
    cell[gone, 3] = 0
    body = spread(shrink(cell[..., 3] > 0, 2), 3, corners=False)      # 繩子留下的細邊不屬於身體，一起拿掉
    cell[spread(gone, 5, corners=False) & ~body, 3] = 0
    left = cell[..., 3] > 0                              # 繩子橫過身體的地方：用旁邊的顏色補回來，腳才不會斷掉
    todo = shrink(spread(np.pad(left, 12), 9, corners=False), 9)[12:-12, 12:-12] & solid & ~left
    while todo.any():
        for axis, step in ((0, 1), (0, -1), (1, 1), (1, -1)):
            take = todo & np.roll(left, step, axis)
            cell[take] = np.roll(cell, step, axis)[take]
            left, todo = left | take, todo & ~take
        if not (spread(left, corners=False) & todo).any():
            break
    part, _ = label(cell[..., 3] > 0)
    size = np.bincount(part.ravel())
    size[0] = 0
    cell[part != size.argmax(), 3] = 0


def repair(job):
    """補接縫後兩個人可能會黏在一起，分不出來就不補再試一次；還是不行就照原圖用（-1，請人看預覽）。"""
    action, cells = job
    return (action in SEAM and split(action, cells, True)) or split(action, cells, False) or (cells, -1)


def split(action, cells, seam):
    """8 格接回一整條，再依「人」重新分格。回傳 (修好的 8 格, 還給隔壁的像素數)；分不出 8 個人是 None。"""
    x = np.where(np.any([c[..., 3] > 0 for c in cells], 0).any(0))[0]
    x0, w = x[0], x[-1] + 1 - x[0]
    strip = np.concatenate([c[:, x0:x0 + w] for c in cells], 1)
    if seam:                                             # 接縫少了 1～2 直行：兩邊都有顏色就補，頭髮才不會斷成兩塊
        for s in range(w, 8 * w, w):
            for y in range(300 if action == "tug_of_war" else 0, H):       # 拔河只補腳，繩子不能接起來
                on = np.where(strip[y, s - 4:s + 4, 3] > 0)[0]
                for a, b in zip(on, on[1:]):
                    if 1 < b - a <= 3:
                        strip[y, s - 4 + a + 1:s - 4 + b] = strip[y, s - 4 + a]
    part, n = label(strip[..., 3] > 0)
    size = np.bincount(part.ravel(), minlength=n + 1)
    size[0] = 0
    middle = lambda k: np.median(np.where(part == k)[1])
    people = sorted(np.argsort(size)[-8:], key=middle)
    if [int(middle(k) // w) for k in people] != list(range(8)):
        return None
    box = {k: np.where((part == k).any(0))[0][[0, -1]] for k in range(1, n + 1)}
    owner = np.zeros(n + 1, int)
    for k in box:
        gap = [max(box[p][0] - box[k][1], box[k][0] - box[p][1], 0) * 10 + abs(np.mean(box[k]) - middle(p)) for p in people]
        owner[k] = np.argmin(gap)
    out, moved = [], 0
    for i in range(8):
        cell = np.zeros((H, W, 4), np.uint8)
        ys, xs = np.where((part > 0) & (owner[part] == i))
        to = xs - i * w + x0
        ok = (to >= 0) & (to < W)
        cell[ys[ok], to[ok]] = strip[ys[ok], xs[ok]]
        moved += int(((to < x0) | (to >= x0 + w)).sum())
        out.append(cell)
    return out, moved


def fill_holes(path: Path) -> int:
    """轉好的圖：身體裡 25 px 以下的破洞，用旁邊最深的顏色補起來。"""
    im = Image.open(path)
    a, rgb = np.array(im), np.array(im.convert("RGB")).astype(int)
    fh, fw, total = a.shape[0] // 13, a.shape[1] // 8, 0
    for r in range(13):
        for i in range(8):
            at = np.s_[r * fh:(r + 1) * fh, i * fw:(i + 1) * fw]
            c, col = a[at], rgb[at]
            solid = c != 255
            part, n = label(~solid, corners=False)
            size = np.bincount(part.ravel(), minlength=n + 1)
            for k in np.where(size < 25)[0]:
                edge = spread(part == k, corners=False) & solid if k and size[k] else solid & False
                e = col[edge]
                if not len(e) or (r in (5, 7, 12) and ((e[:, 0] > 170) & (e[:, 2] < 110)).any()):      # 火焰、光芒中間的空隙
                    continue
                c[part == k] = c[edge][e.sum(1).argmin()]
                total += int(size[k])
    out = Image.fromarray(a, "P")
    out.putpalette(im.getpalette())
    out.save(path, optimize=True, transparency=255)
    return total


def player_name(want: str) -> tuple[str, str]:
    """對到網站上的玩家（不分大小寫）；圖的檔名跟玩家同名，網站才會自動用。"""
    db = ROOT / "instance" / "bets.db"
    if db.exists():
        with sqlite3.connect(f"{db.as_uri()}?mode=rw", uri=True) as conn:
            names = [n for n, in conn.execute("SELECT name FROM users ORDER BY id")]
        for n in names:
            if n.casefold() == want.casefold():
                return n, ""
        if names:
            return want, f"⚠ 網站上沒有叫 {want} 的玩家，圖放上去也不會自動出現。玩家有：{'、'.join(names)}"
    return want, ""


def main():
    args = [a for a in sys.argv[1:] if a != "--look"]
    if not 1 <= len(args) <= 2 or args[0].startswith("-"):
        sys.exit(__doc__)
    src = Path(args[0]).expanduser().resolve()
    name, note = player_name(args[1] if len(args) == 2 else src.stem[:1].upper() + src.stem[1:])
    if not re.fullmatch(r"[\w-]{1,30}", name):
        sys.exit(f"「{name}」不能當名字，請在後面寫上玩家的名字，例如：python3 tools/add_person.py {src.name} Amy")
    pack = read_pack(src)
    print(f"{name}：{len(pack)} 個動作都齊了{'' if 'fight' in pack else '（沒有 fight，選角時改播勝利動作）'}，開始修圖和轉檔（約 1 分鐘）")
    look = src.with_name(f"{name}_預覽.png")
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / name / "frames").mkdir(parents=True)
        with ProcessPoolExecutor() as ex:
            for action, (cells, moved) in zip(ACTIONS, ex.map(repair, pack.items())):
                if action == "jump_rope":
                    if (rope := find_rope(cells)) is None:
                        print("  jump_rope：圖上沒有畫繩子")
                    else:
                        color, thick = rope
                        idle = pack["idle"][0]
                        worn = like(idle, color).sum() > (idle[..., 3] > 0).sum() * .02
                        for c in cells:
                            no_rope(c, color, thick, worn)
                        print(f"  jump_rope：拿掉繩子（{'#%02x%02x%02x' % tuple(int(v) for v in color)}）{'，身上也有這個顏色，請看預覽圖' if worn else ''}")
                if moved < 0:
                    print(f"  ⚠ {action}：分不出 8 個人，照原圖用，請看預覽圖")
                elif moved:
                    print(f"  {action}：切到隔壁格的 {moved} 個像素還回去了")
                for i, c in enumerate(cells, 1):
                    Image.fromarray(c).save(tmp / name / "frames" / f"{action}_{i}.png")
                pack[action] = cells
        import_party.SRC, import_party.OUT = tmp, tmp
        print(" ", import_party.build(name))
        if "fight" in pack:
            import_sheet.add_extra(tmp / f"{name}.png", {"fight": [np.ascontiguousarray(c[:, ::-1]) for c in pack["fight"]]})
        print(f"  補了 {fill_holes(tmp / f'{name}.png')} 個破洞像素")
        sheet = Image.open(tmp / f"{name}.png").convert("RGBA")
        back = Image.new("RGBA", sheet.size, (70, 110, 90, 255))
        back.alpha_composite(sheet)
        back.convert("RGB").resize((sheet.width // 2, sheet.height // 2)).save(look)
        if "--look" not in sys.argv:
            out, bk = ROOT / "static" / "chars", ROOT / "static" / "DS_party_bk"
            if (out / f"{name}.png").exists():
                bk.mkdir(parents=True, exist_ok=True)
                for ext in ("png", "json"):
                    shutil.copy2(out / f"{name}.{ext}", bk / f"{name}_{time.strftime('%m%d_%H%M%S')}.{ext}")
                print(f"  舊圖留在 {bk.relative_to(ROOT)}/")
            for ext in ("json", "png"):                  # 先寫旁邊再換名字：網站不會讀到寫一半的圖
                shutil.copy(tmp / f"{name}.{ext}", out / f".{name}.{ext}.new")
                os.replace(out / f".{name}.{ext}.new", out / f"{name}.{ext}")
            print(f"✓ 換上去了：static/chars/{name}.png，網站幾秒內會自己更新")
    print(f"預覽圖（每個動作一列，看有沒有破洞或多餘的東西）：{look}")
    if note:
        print(note)


if __name__ == "__main__":
    main()

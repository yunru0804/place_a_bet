"""「聽廣告猜句子」的題庫：讀、檢查、存檔、算分。

遊戲（pk/games/listen.py）、後台試播頁、tools/add_clip.py 共用，規則只寫在這裡。
題庫是 pk/listen_clips.json，每題一組：
  video       YouTube 影片代號（網址 v= 後面那 11 個字）
  from、to    從第幾秒播到第幾秒
  start、end  要猜的那一句從第幾秒到第幾秒，可以有小數
  answer      正確答案，用空格分組，格子也會照著分；also 其他也算對的寫法（沒有就 []）
  t           每一個字開始的秒數，最後再加一個：最後一個字結束的秒數。所以 7 個字要 8 個數字。
              字幕照這個變亮，驚嘆號閃到第一個字為止。沒寫就在 start～end 裡平均分
  lines       其他行字幕，照時間排：[{"start": 0, "end": 4, "text": "早安，今天天氣很好", "t": [...]}, ...]。t 可以不寫；
              裡面英文、數字一整個單字算一個；「（」後面是翻譯，不用算進 t，會跟著整行平均變亮。
              text 是空的 = 這一段影片自己有字幕，我們不放
  best        播精華、揭曉從第幾秒開始（沒寫 = 那一句前 2 秒）
  shift       整題的字幕一起延後幾秒，負的就是提早（沒寫 = 0）
  sub         字幕的下緣在畫面的百分之幾（沒寫 = 95），影片自己的字幕在哪就放哪
  cover       會看到答案的地方，蓋起來。每塊 [左, 上, 寬, 高]、[…, 從第幾秒, 到第幾秒] 或 […, 從, 到, 轉幾度]，前四個是佔畫面的 %。
              沒寫秒數 = 那一句前後各多 0.5 秒；[] = 不用蓋；整個沒寫 = 蓋畫面最下面放字幕的那一條
  product     什麼的廣告（電影就寫片名）
  ratio       影片的寬 ÷ 高（16:9 是 1.778，4:3 是 1.333），蓋的位置才對得準
  source      答案怎麼確認的，只有後台看得到
  use         false = 先不出這一題
  demo        true = 示範用：隨機不會抽到，要自己選題才會出
題目請照由易到難的順序排，抽題的時候每一段抽一題（見 line_up）。
"""

from __future__ import annotations

import itertools
import json
import os
import random
import re
import threading
import unicodedata

PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "listen_clips.json")
LOCK = threading.Lock()    # 讀出來、改、存回去要一次做完：連續撥兩個開關才不會蓋掉前一個
ANSWER_LEN = (2, 20)       # 答案最少、最多幾個字
CLIP_SEC = (0.5, 15)       # 要猜的那一句最短、最長幾秒
PLAY_SEC = 40              # 一次最多播幾秒
WHOLE = 35                 # 影片不超過這麼多秒，加題目時就整支播
COVERS = {"bottom": [[0, 78, 100, 22]], "none": []}
MAX_TEXT = 25              # 玩家最多打幾個字
LINE_LEN = 60              # 一行字幕最多幾個字（太長會自動排兩行）
LIGHT = 0.9                # 一個字最慢幾秒亮滿


# ---------------- 算分 ----------------

def _norm(c: str) -> str:
    """一個字 → 比對用的樣子：全形半形、大小寫、臺／台當成一樣；標點、空白、表情、還沒選字的注音不算字。"""
    if "\u3105" <= c <= "\u312f" or c in "ˊˇˋ˙":
        return ""
    return "".join(x for x in unicodedata.normalize("NFKC", c).lower().replace("臺", "台") if x.isalnum())


def letters(text: str) -> str:
    """只留下算分的字（照玩家原本的寫法）。"""
    return "".join(c for c in text if _norm(c))


def groups(text: str) -> list[int]:
    """每一組幾個字，給大家看格子用：「天天喝 更健康」→ [3, 3]。"""
    return [len(list(g)) for ok, g in itertools.groupby(text, key=lambda c: bool(_norm(c))) if ok]


def _match(guess: list[str], ans: list[str]) -> list[int]:
    """最長共同子序列：順序對的字才算。回傳 guess 裡猜中的位置。"""
    n, m = len(guess), len(ans)
    best = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            best[i][j] = best[i + 1][j + 1] + 1 if guess[i] == ans[j] else max(best[i + 1][j], best[i][j + 1])
    out, i, j = [], 0, 0
    while i < n and j < m:
        if guess[i] == ans[j]:
            out.append(i)
            i, j = i + 1, j + 1
        elif best[i + 1][j] >= best[i][j + 1]:
            i += 1
        else:
            j += 1
    return out


def score(guess: str, clip: dict) -> tuple[int, str]:
    """（得分, 每個字中了沒 "1101"）。順序對的字一個 1 分；寫得比答案長，多幾個字扣幾分（最低 0），亂打一長串沒有用。"""
    g = [_norm(c) for c in letters(guess)]
    top = (-1, 0, "")
    for text in [clip["answer"], *clip.get("also", [])]:
        a = [_norm(c) for c in letters(text)]
        hit = _match(g, a)
        pts = max(0, len(hit) - max(0, len(g) - len(a)))
        top = max(top, (pts, len(hit), "".join("1" if i in hit else "0" for i in range(len(g)))))
    return top[0], top[2]


# ---------------- 題庫 ----------------

def video_id(link: str) -> str | None:
    """YouTube 網址（watch?v=、youtu.be/、shorts/、embed/）或直接給代號。"""
    link = link.strip()
    m = re.search(r"(?:youtu\.be/|[?&]v=|/shorts/|/embed/|/live/)([\w-]{11})(?![\w-])", link) or re.fullmatch(r"([\w-]{11})", link)
    return m and m[1]


def url(clip: dict) -> str:
    return f"https://youtu.be/{clip['video']}?t={int(clip['start'])}"


def covers(c: dict) -> list[list[float]]:
    """蓋住的地方，都補上秒數、角度：[左, 上, 寬, 高, 從, 到, 轉幾度]。"""
    return [[*(a if len(a) > 4 else [*a, c["start"] - .5, c["end"] + .5]), 0][:7] for a in c["cover"]]


def parse_cover(text: str) -> list[list[float]]:
    """「bottom」「none」，或「左,上,寬,高」「左,上,寬,高@從-到」「左,上,寬,高@從-到/轉幾度」，好幾塊用空格隔開。"""
    if text.strip() in COVERS:
        return COVERS[text.strip()]
    out = []
    for p in text.split():
        m = re.fullmatch(r"{0},{0},{0},{0}(?:@{0}-{0}(?:/(-?\d+(?:\.\d+)?))?)?".format(r"(\d+(?:\.\d+)?)"), p)
        if not m:
            raise ValueError(f"蓋住的地方「{p}」看不懂。寫 bottom、none，或「左,上,寬,高」（%），例如 0,84,100,16，要指定秒數就寫 0,84,100,16@10.8-14.6")
        out.append([float(v) for v in m.groups() if v])
    return out


def cover_text(cover: list) -> str:
    return " ".join(",".join(f"{v:g}" for v in a[:4]) + (f"@{a[4]:g}-{a[5]:g}" if len(a) > 4 else "") + (f"/{a[6]:g}" if len(a) > 6 else "") for a in cover) or "none"


# ---------------- 字幕 ----------------

def units(text: str) -> list[str]:
    """字幕拆成一個一個變亮的單位：中文一個字，英文、數字一個單字；標點跟著旁邊的字。接起來就是原來的句子。"""
    return re.findall(r"(?:^\W*|[（(「《]*)(?:[A-Za-z0-9]+(?:['’][A-Za-z]+)*|[^\W_])[^\w（(「《]*", text)


def spoken(text: str) -> int:
    """這一行有幾個單位要對時間（「（」後面的翻譯不算）。"""
    return len(units(text.split("（")[0])) or len(units(text))


def karaoke(c: dict) -> list[dict]:
    """給大螢幕的每一行字幕，照時間排。u = 每個單位 [字, 從第幾秒開始亮, 亮滿要幾秒]；要猜的那一行字是空的，另外有 g = 每組幾格。"""
    out = []
    for x in sorted([*c["lines"], {"start": c["start"], "end": c["end"], "t": c["t"], "g": groups(c["answer"])}], key=lambda x: x["start"]):
        words = [""] * sum(x["g"]) if "g" in x else units(x["text"])
        n = len(words) if "g" in x else spoken(x["text"])
        even = lambda a, b, k: [a + (b - a) * i / max(1, k) for i in range(k + 1)]
        t = x.get("t") or even(x["start"], x["end"], n)
        rest = even(t[0], t[-1], len(words) - n)
        # 拉很長的音：0.9 秒內亮滿就停住，不要慢慢爬
        at = [[a + c["shift"], min(LIGHT, b - a)] for a, b in [*zip(t, t[1:]), *zip(rest, rest[1:])]]
        out.append({"start": x["start"] + c["shift"], "end": x["end"] + c["shift"], "u": [[w, round(a, 3), round(d, 3)] for w, (a, d) in zip(words, at)],
                    **({"g": x["g"]} if "g" in x else {})})
    return out


def for_screen(c: dict) -> dict:
    """播放器要的東西（templates/_yt.html）。答案、產品不在裡面。"""
    return {**{k: c[k] for k in ("video", "from", "to", "best", "sub", "ratio")}, "cover": covers(c), "lines": karaoke(c)}


def lead(c: dict) -> str:
    """要猜的那一句的前一行（手機上看的）。"""
    return next((x["text"] for x in reversed(c["lines"]) if x["text"] and x["start"] < c["start"]), "")


def parse_times(text: str) -> list[float]:
    """「12.7 13.2 13.9」→ [12.7, 13.2, 13.9]。"""
    try:
        return [round(float(v), 3) for v in re.split(r"[\s,]+", text.strip()) if v]
    except ValueError:
        raise ValueError(f"每個字的秒數「{text}」看不懂，寫成 12.7 13.2 13.9") from None


def parse_lines(text: str) -> list[dict]:
    """字幕，一行一句：「8-11 頭家！Sorry～」，後面可以加「@8 8.6 9.1 11」= 每個字的秒數。"""
    out = []
    for row in filter(None, map(str.strip, text.splitlines())):
        m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)\s*([^@]*)(?:@(.*))?", row)
        if not m:
            raise ValueError(f"字幕「{row}」看不懂。一行一句，寫成「8-11 頭家！Sorry～」")
        t = parse_times(m[4] or "")
        out.append({"start": float(m[1]), "end": float(m[2]), "text": m[3].strip(), **({"t": t} if t else {})})
    return sorted(out, key=lambda x: x["start"])


def lines_text(lines: list[dict]) -> str:
    return "\n".join(f"{x['start']:g}-{x['end']:g} {x['text']}".strip() + (" @" + " ".join(f"{v:g}" for v in x["t"]) if x.get("t") else "") for x in lines)


def _num(v, top=36000) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= top


def filled(c: dict) -> dict:
    """沒寫的欄位補上預設值。"""
    return {"from": max(0, c["start"] - 6), "to": c["end"], "also": [], "t": [], "lines": [], "best": None, "shift": 0, "sub": 95, "cover": COVERS["bottom"],
            "ratio": 16 / 9, "use": True, "demo": False, **c}


def problems(c) -> list[str]:
    """這一題哪裡不對（空的 = 沒問題）。"""
    if not isinstance(c, dict):
        return ["格式不對，要是一組 { }"]
    out = []
    if not re.fullmatch(r"[\w-]{11}", str(c.get("video", ""))):
        out.append("影片代號（video）要是 YouTube 網址裡的 11 個字")
    if not _num(c.get("start")) or not _num(c.get("end")):
        out.append("那一句的秒數（start、end）要是數字，例如 12.5")
    else:
        c = filled(c)
        s, e, a, b = c["start"], c["end"], c["from"], c["to"]
        if not CLIP_SEC[0] <= e - s <= CLIP_SEC[1]:
            out.append(f"那一句的結束要比開始晚 {CLIP_SEC[0]}～{CLIP_SEC[1]} 秒（現在是 {s:g}～{e:g}）")
        elif not _num(a) or not _num(b) or not a <= s < e <= b:
            out.append(f"播放範圍（from、to）要把那一句 {s:g}～{e:g} 秒包進去（現在是 {a}～{b}）")
        elif b - a > PLAY_SEC:
            out.append(f"一次最多播 {PLAY_SEC} 秒（現在是 {b - a:g} 秒），範圍縮小一點")
    if c.get("best") is not None and not (_num(c["best"]) and _num(c.get("start")) and c["best"] <= c["start"]):
        out.append("精華（best）要是秒數，不能比那一句還晚")
    also = c.get("also", [])
    texts = [c.get("answer"), *(also if isinstance(also, list) else [None])]
    if not all(isinstance(t, str) and ANSWER_LEN[0] <= len(letters(t)) <= ANSWER_LEN[1] for t in texts):
        out.append(f"答案（answer、also）每句要 {ANSWER_LEN[0]}～{ANSWER_LEN[1]} 個字（標點不算）")
    lines = c.get("lines", [])
    if not isinstance(lines, list) or not all(isinstance(x, dict) and _num(x.get("start")) and _num(x.get("end")) and x["start"] < x["end"]
                                              and isinstance(x.get("text"), str) and len(x["text"]) <= LINE_LEN for x in lines):
        out.append(f"字幕（lines）每一行要有 start、end（秒）和 text（最多 {LINE_LEN} 個字），結束要比開始晚")
    elif not out:                                   # 上面都對了，才有辦法比對每個字的秒數
        rows = sorted([(x["start"], x["end"], x.get("t") or [], spoken(x["text"]), x["text"]) for x in lines]
                      + [(c["start"], c["end"], c.get("t") or [], len(letters(c["answer"])), c["answer"])])
        for a, b, t, n, text in rows:
            if t and not (isinstance(t, list) and all(map(_num, t)) and len(t) == n + 1 and a - .01 <= t[0] and t[-1] <= b + .01 and all(x < y for x, y in zip(t, t[1:]))):
                out.append(f"「{text}」每個字的秒數（t）要有 {n + 1} 個（{n} 個字，再加最後一個字結束），一個比一個晚，都在 {a:g}～{b:g} 秒裡面")
        out += [f"字幕「{y[4]}」跟前一行的時間重疊了" for x, y in zip(rows, rows[1:]) if y[0] < x[1] - .5]             # 差一點點沒關係：前一行唱完才換
    if isinstance(c.get("shift", 0), bool) or not isinstance(c.get("shift", 0), (int, float)) or not -3 <= c.get("shift", 0) <= 3:
        out.append("字幕一起提早、延後（shift）最多 3 秒")
    if not _num(c.get("sub", 95), 100) or c.get("sub", 95) < 20:
        out.append("字幕下緣（sub）是 20～100，畫面的百分之幾")
    if not isinstance(c.get("product"), str) or not c["product"].strip():
        out.append("產品（product）要寫是什麼東西的廣告")
    cover = c.get("cover", [])
    if not isinstance(cover, list) or not all(isinstance(a, list) and len(a) in (4, 6, 7) and all(_num(v, 100) for v in a[:4]) and all(map(_num, a[4:6]))
                                              and all(isinstance(v, (int, float)) and abs(v) <= 180 for v in a[6:]) for a in cover):
        out.append("蓋住的地方（cover）每塊要是 [左, 上, 寬, 高]，0～100 的 %，要指定秒數就再加兩個數字")
    if not _num(c.get("ratio", 1), 4) or c.get("ratio", 1) < .3:
        out.append("寬高比（ratio）怪怪的，16:9 是 1.778，4:3 是 1.333")
    return out


def read_raw() -> list:
    """整個檔案，原封不動。讀不了就丟 ValueError，訊息可以直接給主持人看。"""
    try:
        with open(PATH, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return []
    except json.JSONDecodeError as e:
        raise ValueError(f"題庫檔 {os.path.basename(PATH)} 第 {e.lineno} 行格式壞了（多半是少了逗號或引號）") from None
    except (OSError, UnicodeDecodeError) as e:
        raise ValueError(f"題庫檔 {os.path.basename(PATH)} 打不開（{e.__class__.__name__}）") from None
    if not isinstance(data, list):
        raise ValueError(f"題庫檔 {os.path.basename(PATH)} 最外層要是 [ ]")
    return data


def load() -> tuple[list[dict], list[str]]:
    """（可以玩的題目, 給主持人看的問題）。壞掉的那一題跳過，其他照玩。"""
    try:
        data = read_raw()
    except ValueError as e:
        return [], [str(e)]
    good, bad = [], []
    for i, c in enumerate(data, start=1):
        p = problems(c)
        if p:
            bad.append(f"第 {i} 題先跳過：" + "；".join(p))
        else:
            good.append(filled(c))
    if not good:
        bad.append("題庫裡沒有可以玩的題目")
    return good, bad


def save(data: list) -> None:
    """先寫到旁邊的暫存檔再換上去：中途斷電、當掉，舊的題庫都還在。"""
    tmp = PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        js = lambda v: json.dumps(v, ensure_ascii=False)
        val = lambda k, v: "[\n      " + ",\n      ".join(map(js, v)) + "\n    ]" if k == "lines" and v else js(v)      # 字幕一行一句，好改
        one = lambda c: "  {\n" + ",\n".join(f"    {js(k)}: {val(k, v)}" for k, v in c.items()) + "\n  }"
        f.write("[\n" + ",\n".join(one(c) if isinstance(c, dict) else json.dumps(c, ensure_ascii=False) for c in data) + "\n]\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, PATH)


def line_up(bank: list[dict], n: int, played: list[str]) -> list[dict]:
    """這一場出哪幾題：沒玩過的先，不夠才拿玩過的補。題庫由易到難排，切成 n 段、每段抽一題，每場都有簡單的也有難的。"""
    fresh = [c for c in bank if url(c) not in played]
    if len(fresh) <= n:
        old = [c for c in bank if c not in fresh]
        pick = fresh + random.sample(old, min(len(old), n - len(fresh)))
    else:
        pick = [random.choice(fresh[i * len(fresh) // n:(i + 1) * len(fresh) // n]) for i in range(n)]
    return sorted(pick, key=bank.index)


def same(a: dict, b: dict) -> bool:
    """重複的題目：同一支影片的同一段，或同一句答案。"""
    return (a["video"] == b["video"] and a["start"] < b["end"] and b["start"] < a["end"]) \
        or [_norm(c) for c in letters(a["answer"])] == [_norm(c) for c in letters(b["answer"])]


if __name__ == "__main__":          # python3 pk/clips.py：算分規則的小檢查，順便看題庫有沒有問題
    q = {"answer": "開門啦！吃早餐", "also": ["開門喇吃早餐"]}
    for text, want in {"開門啦吃早餐": 6, "開門啦，吃 早餐！": 6, "開門喇吃早餐": 6, "吃早餐開門啦": 3, "開門咯吃草參": 3,
                       "": 0, "！？😂": 0, "ㄑㄧˇ開門": 2, "我說開門啦吃早餐": 4, "開門" * 12: 0, "啦": 1}.items():
        assert score(text, q)[0] == want, (text, score(text, q), want)
    assert score("臺灣 ＡＢ１", {"answer": "台灣ab1"}) == (5, "11111")
    assert score("吃早餐開門啦", q)[1] == "111000"
    assert groups("天天喝 更健康") == [3, 3] and groups("開門啦！吃早餐。") == [3, 3] and groups("真好喝") == [3]
    assert score("天天喝更健康", {"answer": "天天喝 更健康"})[0] == 6
    for t in ("none", "0,84,100,16", "10,11,23,8@4.1-7.4 29,22,28,8@8.6-13"):
        assert cover_text(parse_cover(t)) == t
    assert parse_cover("37,29,34,8@3.5-4.6/37") == [[37, 29, 34, 8, 3.5, 4.6, 37]]
    for t, n in {"早安，今天天氣很好": 8, "頭家！Sorry～": 3, "I've already ordered.（我已經點餐了。）": 9, "…「好」3 個": 3, "": 0}.items():
        assert len(units(t)) == n and "".join(units(t)) == t, units(t)
    rows = "8-11 頭家！Sorry～ @8 8.5 9 11\n11-12"
    assert lines_text(parse_lines(rows)) == rows
    q = filled({"video": "x" * 11, "start": 4, "end": 8, "to": 9, "answer": "慢一慢 再走", "product": "x", "lines": parse_lines("0-4 早安，你好"), "shift": .5})
    assert problems(q) == [] and karaoke(q)[1] == {"start": 4.5, "end": 8.5, "u": [["", 4.5, .8], ["", 5.3, .8], ["", 6.1, .8], ["", 6.9, .8], ["", 7.7, .8]], "g": [3, 2]}
    assert lead(q) == "早安，你好"
    assert for_screen(q)["best"] is None and problems({**q, "best": 3}) == [] and problems({**q, "best": 5}) and problems({**q, "best": "3"})
    assert problems({**q, "t": [4, 5, 6, 7, 7.5, 8]}) == [] and problems({**q, "t": [4, 5, 6]}) and problems({**q, "lines": parse_lines("0-5 收聽")})      # 4 秒就開始猜，前一行卻到 5 秒
    assert karaoke({**q, "lines": parse_lines("0-4 Go now（快走）@0 3 4")})[0]["u"] == [["Go ", .5, .9], ["now", 3.5, .9], ["（快", .5, .9], ["走）", 2.5, .9]]
    test = [{"video": f"{i:011}", "start": 1} for i in range(8)]
    for played in ([], [url(c) for c in test[:6]], [url(c) for c in test]):
        got = line_up(test, 3, played)
        assert len(got) == 3 and got == sorted(got, key=test.index) and sum(url(c) in played for c in got) == max(0, 3 - (8 - len(played))), got
    assert all(line_up(test, 2, [])[0] in test[:4] and line_up(test, 2, [])[1] in test[4:] for _ in range(50))
    for link in ("https://www.youtube.com/watch?v=gYMwjcdORGQ&t=17s", "https://youtu.be/gYMwjcdORGQ?t=17", "gYMwjcdORGQ"):
        assert video_id(link) == "gYMwjcdORGQ"
    clips, bad = load()
    print(f"算分規則正常。題庫 {len(clips)} 題可以玩", *bad, sep="\n")

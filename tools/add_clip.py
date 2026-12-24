"""「聽廣告猜句子」加一題：檢查影片能不能放在網頁上播、秒數和答案對不對，再寫進題庫。

用法：python3 tools/add_clip.py <YouTube 網址> <那一句的開始秒> <結束秒> "<答案>" --product "<什麼廣告>"
例子：python3 tools/add_clip.py "https://youtu.be/xxxxxxxxxxx" 11 14 "今天天氣真好啊" --product "某某飲料"

答案有停頓就用空格分開（「天天喝 更健康」），大螢幕的格子會照著分組。秒數寫 12.5 或 1:02.5 都可以。
可以加：
  --play 16-22            從幾秒播到幾秒。沒寫：35 秒以內的影片整支播，更長的從那一句前 6 秒開始
  --cover bottom          蓋住會看到答案的地方。bottom 最下面放字幕的那一條（沒寫就是這個）、none 不用蓋，
                          或「左,上,寬,高」（佔畫面的 %），好幾塊用空格隔開；要指定秒數寫 0,84,100,16@10.8-14.6
  --line "8-11 頭家！"     前面的字幕：從幾秒到幾秒、什麼字。一句寫一次，可以寫好幾次
  --also "也算對的寫法"   可以寫好幾次
  --source "怎麼確認的"   只有後台看得到
  --again                 跟題庫重複也照樣加

加完不用重開網站。每個字先平均分配時間，到後台的「開關題目、試播」勾「我要調秒數、字幕」，展開那一題按「對這一行的時間」跟著拍一次才會準。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from pk import clips  # noqa: E402


def stop(text: str):
    sys.exit("沒有加進題庫：" + text)


def seconds(text: str) -> float:
    try:
        return round(sum(float(p) * 60 ** i for i, p in enumerate(reversed(text.split(":")))), 2)
    except ValueError:
        stop(f"「{text}」不是秒數。寫 12.5 或 1:02.5。")


def fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "zh-TW"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.read().decode("utf-8", "replace")


def look_up(video: str) -> tuple[str, float | None, float]:
    """（影片標題, 長度, 寬 ÷ 高）。不能用就直接停下來說原因。"""
    page = f"https://www.youtube.com/watch?v={video}"
    try:
        info = json.loads(fetch("https://www.youtube.com/oembed?format=json&url=" + urllib.parse.quote(page, safe="")))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            stop("這支影片不准放在別的網站上播（或是私人影片）。換一支別人上傳的同一個廣告。")
        if e.code in (400, 404):
            stop("找不到這支影片。確認網址貼完整、影片還在。")
        stop(f"YouTube 現在怪怪的（代碼 {e.code}），等一下再試。")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        stop(f"連不上 YouTube，看一下網路。（{getattr(e, 'reason', e)}）")
    # 長度、能不能嵌入：讀影片頁。頁面改版讀不到就算了，最後還是要到試播頁聽一次
    try:
        html = fetch(page + "&hl=zh-TW")
    except (urllib.error.URLError, TimeoutError, OSError):
        return info["title"], None, round(info["width"] / info["height"], 3)
    if '"playableInEmbed":false' in html:
        stop("這支影片不准放在別的網站上播。換一支別人上傳的同一個廣告。")
    if '"isFamilySafe":false' in html:
        stop("這支影片有年齡限制，大螢幕上播不出來。換一支。")
    m = re.search(r'"lengthSeconds":"(\d+)"', html)
    size = re.search(r'"width":(\d+),"height":(\d+)', html)              # 真正的畫面大小；上面查到的只分 16:9 和 4:3
    w, h = map(int, size.groups()) if size else (info["width"], info["height"])
    return info["title"], float(m[1]) if m else None, round(w / h, 3)


def main():
    if len(sys.argv) == 1:
        sys.exit(__doc__)
    ap = argparse.ArgumentParser(usage='python3 tools/add_clip.py <YouTube 網址> <那一句的開始秒> <結束秒> "<答案>" --product "<什麼廣告>"', add_help=False)
    for name in ("link", "start", "end", "answer"):
        ap.add_argument(name)
    ap.add_argument("--product", default="")
    ap.add_argument("--also", action="append", default=[])
    ap.add_argument("--source", default="")
    ap.add_argument("--play")
    ap.add_argument("--cover", default="bottom")
    ap.add_argument("--line", action="append", default=[])
    ap.add_argument("--again", action="store_true")
    ap.error = lambda _: sys.exit("少了東西，照這樣寫：\n" + ap.usage)
    a = ap.parse_args()

    try:
        data = clips.read_raw()
    except ValueError as e:
        stop(f"{e}。先把題庫修好再加，免得原本的題目不見。")
    video = clips.video_id(a.link)
    if not video:
        stop("看不出是哪一支影片。貼 https://youtu.be/… 或 https://www.youtube.com/watch?v=… 的網址，前後加引號。")
    try:
        cover, lines = clips.parse_cover(a.cover), clips.parse_lines("\n".join(a.line))
    except ValueError as e:
        stop(f"{e}。")
    clip = {"video": video, "start": seconds(a.start), "end": seconds(a.end), "answer": a.answer.strip(), "also": a.also, "lines": lines,
            "product": a.product.strip(), "cover": cover, "source": a.source.strip()}
    if a.play:
        clip["from"], clip["to"] = map(seconds, a.play.split("-")) if a.play.count("-") == 1 else stop("--play 寫成 16-22 這樣。")
    if p := clips.problems(clip):
        stop("；".join(p) + "。")
    for i, old in enumerate(data, start=1):
        if not clips.problems(old) and clips.same(old, clip) and not a.again:
            stop(f"跟第 {i} 題「{old['answer']}」重複（同一段影片或同一句話）。要改秒數請到後台的試播頁；真的要加就在後面寫 --again。")
    title, length, clip["ratio"] = look_up(video)
    if length and max(clip["end"], clip.get("to", 0)) > length + 1:
        stop(f"影片只有 {length:g} 秒，不能播到 {max(clip['end'], clip.get('to', 0)):g} 秒。")
    if not a.play and length and length <= clips.WHOLE:
        clip["from"], clip["to"] = 0, max(length, clip["end"])
    clip = clips.filled(clip)
    if p := clips.problems(clip):
        stop("；".join(p) + "。")

    clips.save(data + [clip])
    print(f"加好了，題庫現在有 {len(clips.load()[0])} 題。\n"
          f"  影片：{title}\n  從 {clip['from']:g} 秒播到 {clip['to']:g} 秒，那一句在 {clip['start']:g}～{clip['end']:g} 秒　{clips.url(clip)}\n"
          f"  答案：{clip['answer']}（格子 {'＋'.join(map(str, clips.groups(clip['answer'])))}）\n"
          f"  蓋住：{clips.cover_text(clip['cover'])}\n"
          "接著到後台「開新比賽 → 全員賽 → 聽廣告猜句子 → 開關題目、試播」看一次：字幕有沒有蓋好，再用「對這一行的時間」讓每個字跟著聲音變亮。"
          + ("" if length else "\n（沒讀到影片長度，秒數有沒有超過請在試播頁確認。）"))


if __name__ == "__main__":
    main()

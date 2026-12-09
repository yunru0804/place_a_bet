"""把動畫網頁錄成 MP4（1920×1080、30fps）。
- 進場影片：tools/welcome_video/welcome.html → 專案資料夾的「進場影片.mp4」
- 手機教學：tools/tutorial_video/tutorial.html → 「手機教學影片.mp4」（第一個參數寫 tutorial）

需要：Playwright（pip install playwright；用電腦上的 Google Chrome）、numpy 和 ffmpeg（brew install ffmpeg）。
背景音樂由 tools/make_music.py 合成，影片產生完會自動合進去。
用法：python tools/make_welcome_video.py                 → 產生進場影片
      python tools/make_welcome_video.py tutorial        → 產生手機教學影片
      python tools/make_welcome_video.py [tutorial] 3 15 → 只截那幾秒的畫面（預覽用，存成 preview_<秒>.png）
動畫完全由時間決定（window.seek），所以一格一格截，不會掉格。
"""
import asyncio
import os
import subprocess
import sys

from playwright.async_api import async_playwright

HERE = os.path.dirname(os.path.abspath(__file__))
VIDEOS = {"welcome": ("welcome_video", "welcome.html", "進場影片.mp4"),
          "tutorial": ("tutorial_video", "tutorial.html", "手機教學影片.mp4")}
args = sys.argv[1:]
KIND = args.pop(0) if args and args[0] in VIDEOS else "welcome"
FOLDER, HTML, NAME = VIDEOS[KIND]
PAGE = os.path.join(HERE, FOLDER, HTML)
OUT = os.path.join(HERE, "..", NAME)
FPS = 30


def site_host():
    """教學影片裡瀏覽器網址列要顯示的網址：讀 .env 的 NGROK_URL（不寫死在 repo 裡）。"""
    try:
        for line in open(os.path.join(HERE, "..", ".env"), encoding="utf-8"):
            if line.startswith("NGROK_URL="):
                return line.split("=", 1)[1].strip().strip('"\'').split("://")[-1].rstrip("/")
    except OSError:
        pass
    return ""


async def main(stills):
    async with async_playwright() as p:
        b = await p.chromium.launch(channel="chrome")
        page = await b.new_page(viewport={"width": 1920, "height": 1080})
        await page.add_init_script(f"window.RENDERING = true; window.SITE_HOST = {site_host()!r}")
        await page.goto("file://" + PAGE)
        await page.evaluate("document.fonts.ready")
        await page.wait_for_timeout(500)
        if stills:
            for s in stills:
                await page.evaluate(f"seek({s})")
                await page.screenshot(path=os.path.join(HERE, FOLDER, f"preview_{s}.png"))
            return await b.close()
        dur = await page.evaluate("DURATION")
        ff = subprocess.Popen(["ffmpeg", "-loglevel", "error", "-y", "-f", "image2pipe", "-framerate", str(FPS), "-i", "-",
                               "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "slow", "-crf", "18", "-movflags", "+faststart",
                               os.path.abspath(OUT)], stdin=subprocess.PIPE)
        n = int(dur * FPS)
        for i in range(n):
            await page.evaluate(f"seek({i / FPS})")
            ff.stdin.write(await page.screenshot(type="jpeg", quality=95))
            if i % (FPS * 5) == 0:
                print(f"{i / FPS:.0f}／{dur} 秒", flush=True)
        ff.stdin.close()
        ff.wait()
        await b.close()
        print("完成：", os.path.abspath(OUT))
        sys.path.insert(0, HERE)
        import make_music                                  # 加上背景音樂（tools/make_music.py）
        make_music.make(KIND)


asyncio.run(main(args))

"""把 tools/welcome_video/welcome.html 錄成 MP4（1920×1080、30fps），輸出到專案資料夾的「進場影片.mp4」。

需要：Playwright（pip install playwright；用電腦上的 Google Chrome）和 ffmpeg（brew install ffmpeg）。
用法：python tools/make_welcome_video.py            → 產生影片
      python tools/make_welcome_video.py 3 15 29    → 只截那幾秒的畫面（預覽用，存成 preview_<秒>.png）
動畫完全由時間決定（window.seek），所以一格一格截，不會掉格。
"""
import asyncio
import os
import subprocess
import sys

from playwright.async_api import async_playwright

HERE = os.path.dirname(os.path.abspath(__file__))
PAGE = os.path.join(HERE, "welcome_video", "welcome.html")
OUT = os.path.join(HERE, "..", "進場影片.mp4")
FPS = 30


async def main(stills):
    async with async_playwright() as p:
        b = await p.chromium.launch(channel="chrome")
        page = await b.new_page(viewport={"width": 1920, "height": 1080})
        await page.add_init_script("window.RENDERING = true")
        await page.goto("file://" + PAGE)
        await page.evaluate("document.fonts.ready")
        await page.wait_for_timeout(500)
        if stills:
            for s in stills:
                await page.evaluate(f"seek({s})")
                await page.screenshot(path=os.path.join(HERE, "welcome_video", f"preview_{s}.png"))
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


asyncio.run(main(sys.argv[1:]))

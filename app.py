import asyncio
import logging
import os
import secrets
import time
import zlib
from collections import deque
from urllib.parse import quote

from fastapi import FastAPI, Form, HTTPException, Request, WebSocket, WebSocketDisconnect
from markupsafe import Markup, escape
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.sessions import SessionMiddleware

import casino
import db
import finale
import shop
from pk.cans import CANS, GENERAL, PRE
from pk.hub import hub
from pk.registry import GAME_INFO, HOW, NOBET_GAMES, PK_GAMES, SOLO_GAMES, TAGS, TEAM_GAMES, client_js, game_rule, game_rules_meta

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _load_or_create(filename: str, nbytes: int, env: str | None = None) -> str:
    """從環境變數或 instance/ 底下的檔案讀取祕密；不存在就產生一個。"""
    if env and os.environ.get(env):
        return os.environ[env]
    path = os.path.join(db.INSTANCE_DIR, filename)
    os.makedirs(db.INSTANCE_DIR, exist_ok=True)
    if not os.path.exists(path):
        with open(path, "w") as f:
            f.write(secrets.token_urlsafe(nbytes))
        os.chmod(path, 0o600)
    with open(path) as f:
        return f.read().strip()


ADMIN_PASSWORD = _load_or_create("admin_password.txt", 9, env="ADMIN_PASSWORD")
SECRET_KEY = _load_or_create("secret_key.txt", 32)

db.init_db()

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(SessionMiddleware, secret_key=SECRET_KEY,
                   same_site="lax", https_only=False, max_age=60 * 60 * 24 * 7)
app.add_middleware(GZipMiddleware, compresslevel=6)      # 一頁 270 KB，每次換場 13 支手機一起抓：壓過再傳，網路慢也跑得動


@app.exception_handler(500)
async def oops(request: Request, exc: Exception):
    """程式出錯時不要卡在白底的英文錯誤頁：2 秒後自己重新整理；送出的動作出錯就回到主畫面。錯誤照樣印在終端機。"""
    root = "/".join(request.url.path.split("/")[:3 if request.url.path.startswith("/p/") else 2])
    to = "" if request.method == "GET" else f";url={escape(root)}"
    return HTMLResponse(status_code=500, content=f"""<!DOCTYPE html><html lang="zh-Hant"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta http-equiv="refresh" content="2{to}"><title>重新連線中</title>
<body style="margin:0;min-height:100vh;display:grid;place-content:center;text-align:center;font:700 1.3rem/1.6 sans-serif;color:#f5e6b8;background:#0b3d2c">
<p>重新連線中…<br><small style="font-weight:400">畫面會自己回來，不用按</small></p></body></html>""")


class _CachedStatic(StaticFiles):
    """網址有帶版本號（?v=…）的靜態檔，讓瀏覽器記住一年，不用每次問伺服器（省 ngrok 的請求次數）。"""

    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        if b"v=" in scope.get("query_string", b"") and resp.status_code == 200:
            resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return resp


app.mount("/static", _CachedStatic(directory=os.path.join(BASE_DIR, "static")), name="static")
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))

# 樣式直接內嵌進每個頁面，不另外抓 style.css：
# 透過 ngrok 免費版時，獨立的 CSS 請求可能被 ngrok 警告頁攔下（或卡在 Safari 快取），畫面就變白底。
_CSS_PATH = os.path.join(BASE_DIR, "static", "style.css")
_css_cache: dict = {}


def inline_css() -> Markup:
    mtime = os.path.getmtime(_CSS_PATH)
    if _css_cache.get("mtime") != mtime:
        with open(_CSS_PATH, encoding="utf-8") as f:
            _css_cache.update(mtime=mtime, css=Markup(f.read().replace("</", "<\\/")))
    return _css_cache["css"]


templates.env.globals["inline_css"] = inline_css


# 主畫面圖示：一樣直接內嵌（data URI）。ngrok 免費版會把瀏覽器單獨抓的圖片導到警告頁，圖示就會壞掉。
def _icon_uri(name: str) -> str:
    import base64
    with open(os.path.join(BASE_DIR, "static", "icons", name), "rb") as f:
        return "data:image/png;base64," + base64.b64encode(f.read()).decode()


ICONS = {k: _icon_uri(f) for k, f in {"apple": "apple-touch-icon.png", "favicon": "favicon-32.png",
                                       "192": "icon-192.png", "512": "icon-512.png"}.items()}
templates.env.globals["ICONS"] = ICONS

# 像素角色：static/chars/<名字>.png（用 tools/import_party.py 從 AI 生成的圖轉出來）。
# 一張約 0.7 MB，內嵌在每一頁會很慢也很吃 ngrok 流量，所以用 /char/<id>.png 給，瀏覽器抓一次就留著；
# 網頁用 fetch 加 ngrok 的 header 抓（base.html），才不會被警告頁攔下。
CHARS_DIR = os.path.join(BASE_DIR, "static", "chars")
SPRITE_ROWS = 12


def char_names() -> list[str]:
    if not os.path.isdir(CHARS_DIR):
        return []
    return sorted((f[:-4] for f in os.listdir(CHARS_DIR) if f.endswith(".png")), key=str.lower)


def char_id(name: str | None) -> str | None:
    """角色圖的網址代號；換了圖（修改時間變）代號就變，瀏覽器會重抓。沒有這個角色、圖還沒複製完，回傳 None。"""
    if not name or name not in char_names():
        return None
    import hashlib
    path = os.path.join(CHARS_DIR, f"{name}.png")
    try:
        with open(path, "rb") as f:
            f.seek(-12, os.SEEK_END)          # 完整的 PNG 最後一段一定是 IEND
            if f.read()[4:8] != b"IEND":
                return None
        mtime = os.path.getmtime(path)
    except OSError:                           # 空檔案、剛好被刪掉
        return None
    return hashlib.md5(f"{name}|{mtime}".encode()).hexdigest()[:12]


@app.get("/char/{cid}.png")
def char_png(cid: str):
    name = next((n for n in char_names() if char_id(n) == cid), None)
    if name is None:
        return Response(status_code=404)
    return FileResponse(os.path.join(CHARS_DIR, f"{name}.png"), media_type="image/png",
                        headers={"Cache-Control": "public, max-age=31536000, immutable"})


def char_vars(name: str | None) -> str:
    """給 .sprite 用的 CSS 變數：圖、每格寬高（圖是 8 欄 × SPRITE_ROWS 列，從 PNG 檔頭讀尺寸）。
    列的順序：0 待機、1 拔河、2 跳繩、3 開香檳、4 勝利、5 失敗、6 正面待機、7 正面勝利、
    8 思考、9 點擊、10 說話、11 唱歌（tools/import_sheet.py 的 ROW_KEYS）；
    <名字>.json 有寫 rows 的，後面多接：12 出拳（13 列）、13 爆氣（14 列），選角畫面用。"""
    cid = char_id(name)
    if not cid:
        return ""
    import json, struct
    # <名字>.json（轉檔時產生）：k = 圖的密度倍率，rope = 拔河繩子在格子裡的高度，rows = 列數
    # 自己加的（重新轉檔會留著）：fist = 對戰畫面改用哪一列，face = 頭像放大幾倍，up = 頭像往上移幾格
    try:
        with open(os.path.join(CHARS_DIR, f"{name}.png"), "rb") as f:
            w, h = struct.unpack(">II", f.read(24)[16:24])
        with open(os.path.join(CHARS_DIR, f"{name}.json"), encoding="utf-8") as f:
            meta = json.load(f)
    except (OSError, ValueError, struct.error):      # 還在複製，或 .json 還沒到（大小會錯）：先當作沒有圖
        return ""
    k, rows = meta.get("k", 1) or 1, meta.get("rows", SPRITE_ROWS)
    return (f"--sheet: var(--ch-{cid}); --fw: {w / 8 / k:g}px; --fh: {h / rows / k:g}px; "
            f"--rows: {rows}; --rope: {meta.get('rope', 0.706)}; --fist: {meta.get('fist', 12 if rows > 12 else 9)}; "
            f"--face: {meta.get('face', 1)}; --up: {meta.get('up', 0)}")


templates.env.globals["char_names"] = char_names
templates.env.globals["char_vars"] = char_vars
templates.env.globals["casino_open"] = casino.CASINO_OPEN
templates.env.globals["mall_open"] = shop.MALL_OPEN


def _manifest(name: str, short: str, start: str) -> JSONResponse:
    """加到主畫面用（Android 讀這個；iPhone 讀 <link rel=apple-touch-icon>）。每位玩家各自一份，打開就是自己的頁面。"""
    return JSONResponse({
        "name": name, "short_name": short, "lang": "zh-Hant",
        "start_url": start, "scope": start, "id": start,
        "display": "standalone", "orientation": "portrait",
        "background_color": "#031a11", "theme_color": "#0b3d2a",
        "icons": [{"src": ICONS["192"], "sizes": "192x192", "type": "image/png"},
                  {"src": ICONS["512"], "sizes": "512x512", "type": "image/png"}],
    }, media_type="application/manifest+json")
templates.env.globals["TEAMS"] = db.TEAMS
templates.env.globals["PK_GAMES"] = PK_GAMES
templates.env.globals["TEAM_GAMES"] = TEAM_GAMES
templates.env.globals["SOLO_GAMES"] = SOLO_GAMES
templates.env.globals["NOBET_GAMES"] = NOBET_GAMES
templates.env.globals["GAME_INFO"] = GAME_INFO
templates.env.globals["TAGS"] = TAGS
templates.env.globals["HOW"] = HOW
templates.env.globals["game_rule"] = game_rule
templates.env.globals["game_rules_meta"] = game_rules_meta
from pk import clips  # noqa: E402
from pk.clips import url as clip_url  # noqa: E402
from pk.games.listen import ListenGame  # noqa: E402
from pk.registry import SETTINGS as GAME_SETTINGS  # noqa: E402
templates.env.globals["GAME_SETTINGS"] = GAME_SETTINGS
templates.env.globals["GAME_CLIENT_JS"] = Markup(client_js())


def asset_v(name: str) -> int:
    """static/ 底下檔案的版本號（修改時間），換檔就會變。"""
    try:
        return int(os.path.getmtime(os.path.join(BASE_DIR, "static", name)))
    except OSError:
        return 0


templates.env.globals["asset_v"] = asset_v


def redirect(url: str, msg: str | None = None, error: bool = False) -> RedirectResponse:
    if msg:
        url += ("&" if "?" in url else "?") + ("err=" if error else "msg=") + quote(msg)
    return RedirectResponse(url, status_code=303)


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    return templates.TemplateResponse(request, "index.html")


# ======================= 玩家 =======================

def _player(conn, token: str):
    user = db.get_user_by_token(conn, token)
    if user is None:
        raise HTTPException(404, "連結無效，請向主持人索取你的專屬連結。")
    return user


@app.get("/p/{token}", response_class=HTMLResponse)
def player_page(request: Request, token: str):
    with db.read() as conn:
        user = _player(conn, token)
        rnd = db.active_round(conn)
        bet = db.get_bet(conn, user["id"], rnd["id"]) if rnd else None
        history = db.user_history(conn, user["id"])
        epoch = db.get_epoch(conn)
        adj = db.adjustments_version(conn, user["id"])
        pk = _pk_ctx(conn, rnd, user["id"])
        shop_entry = shop.entry(conn, user["id"])
        opening, intro = db.opening_on(conn), db.intro_on(conn)
        fin = finale.mine(conn, user["id"])
        pick = finale.picker(conn, user["id"]) if fin and fin["turn"] else None
        cans, can_kind = (GENERAL, "gift" if fin else "open" if opening else "intro") if fin or opening or intro else _cans(conn, rnd, user, bet)
    available = user["balance"] + (bet["amount"] if bet else 0)
    return templates.TemplateResponse(request, "player.html", {
        **pk,
        "user": user, "round": rnd, "bet": bet, "history": history, "epoch": epoch, "adj": adj,
        "shop": shop_entry, "opening": opening, "intro": intro, "fin": fin, "fin_v": _finale_v(fin), "pick": pick,
        "cans": cans, "can_kind": can_kind,
        "max_bet": available if db.MAX_BET is None else min(db.MAX_BET, available), "min_bet": db.MIN_BET,
        # 剩不到最低注額就等於出局
        "eliminated": user["balance"] < db.MIN_BET and user["pending"] == 0,
        "msg": request.query_params.get("msg"), "err": request.query_params.get("err"),
    })


def _cans(conn, rnd, user, bet) -> tuple[dict, str]:
    """手機上的罐頭彈幕（pk/cans.py）：這款遊戲的每一組，和現在該放哪一組（空的 = 不放）。
    開賽前大家都有（下注時先押完才出現，不跟下注搶位置）；比賽中只給觀眾，全員賽是所有人；
    結算後大家都有，剛比完的人照輸贏分開，後面接平常等待時的句子，留到開下一場。"""
    if rnd is None:
        rnd = conn.execute("SELECT * FROM rounds ORDER BY id DESC LIMIT 1").fetchone()
        if rnd is None or (rnd["status"] != "settled" and rnd["score_a"] is None):      # 主持人作廢的不算，平手（有比分）算
            return GENERAL, "idle"
        side = db.my_side(conn, rnd, user["id"])
        kind = "end" if side not in ("A", "B") or rnd["result"] not in ("A", "B") else "win" if side == rnd["result"] else "lose"
    else:
        if rnd["status"] in ("voting", "open"):
            ready = rnd["status"] == "voting" or bet or user["balance"] < db.MIN_BET
            kind = "pre" if ready else ""
        else:
            kind = "play" if rnd["game"] in SOLO_GAMES or not db.my_side(conn, rnd, user["id"]) else ""
    sets = CANS.get(rnd["game"], {})
    return {**{k: v if k == "play" else v + GENERAL["idle"] for k, v in sets.items()}, "pre": PRE}, kind


def _finale_v(mine: dict | None) -> int:
    """手機上「結算、選禮物」那塊的版本，0 = 還沒結算。"""
    return zlib.crc32(repr(mine).encode()) if mine else 0


def _pk_ctx(conn, rnd, user_id: int | None) -> dict:
    """PK 盤需要的資料：兩位選手、我是哪一邊。"""
    if rnd is None or rnd["kind"] != "pk":
        return {"pk_a": None, "pk_b": None, "my_side": None, "is_team": False}
    if rnd["game"] in SOLO_GAMES:      # 全員賽：每個玩家都參加
        return {"is_team": False, "is_solo": True,
                "pk_a": None, "pk_b": None, "my_side": db.my_side(conn, rnd, user_id)}
    if rnd["game"] in TEAM_GAMES:      # 團體賽：A / B 是隊伍
        return {
            "is_team": True,
            "pk_a": {"name": db.TEAMS[rnd["team_a"]], "team": rnd["team_a"]},
            "pk_b": {"name": db.TEAMS[rnd["team_b"]], "team": rnd["team_b"]},
            "my_side": db.my_side(conn, rnd, user_id),
        }
    if rnd["status"] == "voting":      # 抽籤中：結果由大螢幕公布，開放下注後手機才看得到
        return {"pk_a": None, "pk_b": None, "my_side": None, "is_team": False}
    return {
        "pk_a": db.get_user(conn, rnd["player_a"]) if rnd["player_a"] else None,
        "pk_b": db.get_user(conn, rnd["player_b"]) if rnd["player_b"] else None,
        "my_side": db.my_side(conn, rnd, user_id),
        "is_team": False,
    }


@app.post("/p/{token}/bet")
def player_bet(token: str, amount: str = Form("0"), choice: str | None = Form(None)):
    with db.read() as conn:
        user = _player(conn, token)
    try:
        amt = int(amount or 0)
    except ValueError:
        return redirect(f"/p/{token}", "點數必須是整數。", error=True)
    try:
        msg = db.place_bet(user["id"], choice, amt)
    except db.BetError as e:
        return redirect(f"/p/{token}", str(e), error=True)
    return redirect(f"/p/{token}", msg)


@app.get("/p/{token}/manifest.webmanifest")
def player_manifest(token: str):
    with db.read() as conn:
        user = _player(conn, token)
    return _manifest(f"CT科大賭場 · {user['name']}", "CT科大賭場", f"/p/{token}")


@app.get("/admin/manifest.webmanifest")
def admin_manifest():
    return _manifest("CT科大賭場 · 後台", "CT賭場後台", "/admin")


@app.get("/favicon.ico")
def favicon():
    import base64
    return Response(base64.b64decode(ICONS["favicon"].split(",", 1)[1]), media_type="image/png")


@app.get("/p/{token}/state")
def player_state(token: str):
    """玩家頁輪詢用：輪次或狀態改變時，前端重新整理。"""
    with db.read() as conn:
        user = _player(conn, token)
        rnd = db.active_round(conn)
        epoch = db.get_epoch(conn)
        adj = db.adjustments_version(conn, user["id"])
        mall = shop.entry(conn, user["id"])
        mine = bool(rnd and db.my_side(conn, rnd, user["id"]))
        danmaku, opening, intro = db.danmaku_on(conn), db.opening_on(conn), db.intro_on(conn)
        fin = finale.mine(conn, user["id"])
    return JSONResponse({"finale": _finale_v(fin), "my_turn": bool(fin and fin["turn"]), "opening": opening, "intro": intro, "shop": mall["key"], "my_pick": mall["turn"], "danmaku": danmaku,
                         "round": rnd["id"] if rnd else None,
                         "status": rnd["status"] if rnd else None, "mine": mine,
                         "epoch": epoch, "adj": adj, "team": user["team"], "balance": user["balance"]})


@app.get("/p/{token}/finale")
def player_finale(token: str):
    """輪到選禮物的人，手機一直來問：哪些還在、幾秒後開搶。"""
    with db.read() as conn:
        return JSONResponse(finale.picker(conn, _player(conn, token)["id"]))


@app.post("/p/{token}/finale")
async def player_finale_choose(token: str, no: int = Form(...)):
    with db.read() as conn:
        user = _player(conn, token)
    try:
        await asyncio.to_thread(finale.choose, user["id"], no)
    except db.BetError as e:
        return JSONResponse({"error": str(e)})
    await hub.to_screen({"type": "finale"})
    return JSONResponse({"ok": True})


# ======================= 娛樂城（玩家自己玩） =======================

@app.get("/p/{token}/casino", response_class=HTMLResponse)
def casino_page(request: Request, token: str):
    with db.read() as conn:
        user = _player(conn, token)
        if not casino.CASINO_OPEN or finale.stage(conn):
            return RedirectResponse(f"/p/{token}", status_code=303)
        rnd = db.active_round(conn)
        hilo = casino.hilo_current(conn, user["id"])
        recent = casino.recent(conn, user["id"])
    return templates.TemplateResponse(request, "casino.html", {
        "user": user, "rules": casino.rules(), "hilo": hilo, "recent": recent,
        "round_status": rnd["status"] if rnd else None,
    })


async def _casino_call(request: Request, token: str, fn, *keys):
    with db.read() as conn:
        user = _player(conn, token)
    if not casino.CASINO_OPEN:
        return JSONResponse({"error": "娛樂城今天沒有營業。"}, status_code=400)
    try:
        body = await request.json()
    except Exception:
        body = {}
    args = []
    for k in keys:
        v = body.get(k)
        if k == "bet":
            try:
                v = int(v)
            except (TypeError, ValueError):
                return JSONResponse({"error": "點數必須是整數。"}, status_code=400)
        args.append(v)
    try:
        return JSONResponse(fn(user["id"], *args))
    except db.BetError as e:
        return JSONResponse({"error": str(e)}, status_code=400)


@app.post("/p/{token}/casino/slot")
async def casino_slot(request: Request, token: str):
    return await _casino_call(request, token, casino.spin, "bet")


@app.post("/p/{token}/casino/sicbo")
async def casino_sicbo(request: Request, token: str):
    return await _casino_call(request, token, casino.sicbo, "bet", "pick")


@app.post("/p/{token}/casino/hilo/start")
async def casino_hilo_start(request: Request, token: str):
    return await _casino_call(request, token, casino.hilo_start, "bet")


@app.post("/p/{token}/casino/hilo/guess")
async def casino_hilo_guess(request: Request, token: str):
    return await _casino_call(request, token, casino.hilo_guess, "guess")


@app.post("/p/{token}/casino/hilo/cashout")
async def casino_hilo_cashout(request: Request, token: str):
    return await _casino_call(request, token, casino.hilo_cashout)


# ======================= 管理員 =======================

# ======================= 商場（交換禮物的線索與抽獎券） =======================

@app.get("/p/{token}/shop", response_class=HTMLResponse)
def shop_page(request: Request, token: str):
    with db.read() as conn:
        user = _player(conn, token)
        if not shop.MALL_OPEN:
            return RedirectResponse(f"/p/{token}", status_code=303)
        uid = user["id"]
        rnd = db.active_round(conn)
        ctx = {"user": user, "gift": shop.my_gift(conn, uid), "editable": shop.gift_editable(conn, uid),
               "open": shop.is_open(conn), "sells": shop.sells(conn), "prices": shop.prices(conn),
               "tickets": shop.tickets(conn, uid), "gifts": shop.gifts_for(conn, uid),
               "c": shop.ceremony(conn, viewer=uid), "version": shop.version(conn, uid),
               "clue_max": shop.CLUE_MAX_LEN, "qty_max": shop.MAX_TICKETS_PER_BUY,
               "round_status": rnd["status"] if rnd else None}
    ctx.update(msg=request.query_params.get("msg"), err=request.query_params.get("err"),
               fresh=request.query_params.get("fresh"))
    return templates.TemplateResponse(request, "shop.html", ctx)


@app.get("/p/{token}/shop/state")
def shop_state(token: str):
    with db.read() as conn:
        user = _player(conn, token)
        rnd = db.active_round(conn)
        return JSONResponse({"v": shop.version(conn, user["id"]), "turn": shop.entry(conn, user["id"])["turn"], "balance": user["balance"],
                             "round": rnd["status"] if rnd else None, "round_id": rnd["id"] if rnd else None,
                             "mine": bool(rnd and db.my_side(conn, rnd, user["id"]))})


def _shop_action(token: str, fn, *args, query: str = ""):
    with db.read() as conn:
        user = _player(conn, token)
    if not shop.MALL_OPEN:
        return RedirectResponse(f"/p/{token}", status_code=303)
    url = f"/p/{token}/shop"
    try:
        return redirect(url + query, fn(user["id"], *args))
    except db.BetError as e:
        return redirect(url, str(e), error=True)


@app.post("/p/{token}/shop/gift")
def shop_save_gift(token: str, clue1: str = Form(""), clue2: str = Form(""), clue3: str = Form("")):
    return _shop_action(token, shop.save_gift, [clue1, clue2, clue3])


@app.post("/p/{token}/shop/ticket")
def shop_buy_ticket(token: str, qty: int = Form(...), cost: int = Form(...)):
    return _shop_action(token, shop.buy_ticket, qty, cost)


@app.post("/p/{token}/shop/clue")
def shop_buy_clue(token: str, no: int = Form(...), level: int = Form(...), cost: int = Form(...)):
    return _shop_action(token, shop.buy_clue, no, level, cost, query=f"?fresh={no}-{level}")


@app.post("/p/{token}/shop/pick")
def shop_pick(token: str, no: int = Form(...)):
    return _shop_action(token, shop.pick_gift, no)


@app.post("/p/{token}/shop/swap")
def shop_swap(token: str, pos: int = Form(...)):
    return _shop_action(token, shop.swap_gift, pos)


def _is_admin(request: Request) -> bool:
    return request.session.get("admin") is True


def _require_admin(request: Request):
    if not _is_admin(request):
        raise HTTPException(303, headers={"Location": "/admin/login"})


@app.get("/admin/login", response_class=HTMLResponse)
def admin_login_page(request: Request):
    return templates.TemplateResponse(request, "admin_login.html",
                                      {"err": request.query_params.get("err")})


@app.post("/admin/login")
def admin_login(request: Request, password: str = Form(...)):
    if secrets.compare_digest(password.encode(), ADMIN_PASSWORD.encode()):
        request.session["admin"] = True
        return redirect("/admin")
    return redirect("/admin/login", "密碼錯誤。", error=True)


@app.post("/admin/logout")
def admin_logout(request: Request):
    request.session.clear()
    return redirect("/admin/login")


def _public_url(request: Request) -> str:
    """玩家連結的網址：tunnel.sh 寫下的對外網址（在本機開後台也會顯示正確的連結）；沒有就用現在打開後台的網址。"""
    try:
        with open(os.path.join(BASE_DIR, "instance", "public_url.txt"), encoding="utf-8") as f:
            url = f.read().strip().rstrip("/")
        if url.startswith("https://"):
            return url
    except OSError:
        pass
    return str(request.base_url).rstrip("/")


@app.get("/admin", response_class=HTMLResponse)
def admin_page(request: Request):
    _require_admin(request)
    bank, bad = ListenGame.refresh()          # 題庫剛加的題目：題數上限跟著變
    played = ListenGame.played()
    with db.read() as conn:
        rnd = db.active_round(conn)
        ctx = {
            "clip_bank": [{"url": clip_url(c), "name": c["product"], "demo": c["demo"], "played": clip_url(c) in played} for c in bank], "clip_bad": bad,
            "round": rnd,
            "board": db.leaderboard(conn),
            "past": db.past_rounds(conn),
            "awards": db.recent_awards(conn),
            "casino": casino.summary(conn),
            "team_counts": db.team_counts(conn),
            "prize": db.MAIN_MATCH_PRIZE,
            "team_prize": db.TEAM_MATCH_PRIZE,
            "base_url": _public_url(request),
            "game_alive": hub.game is not None, "PK_DRAW": db.PK_DRAW, "settled": finale.stage(conn),
            "danmaku": db.danmaku_on(conn), "opening": db.opening_on(conn), "intro": db.intro_on(conn), "fighters": (fighters := _fighters(conn)), "people_v": _people_v(fighters), "versus": hub.versus,
            "game_skip": getattr(hub.game, "solo", False) and not hasattr(hub.game, "controls"), "game_wait": bool(hub.game and hub.game.holding),
            "game_controls": hub.game.controls() if hasattr(hub.game, "controls") else None,
            "msg": request.query_params.get("msg"),
            "err": request.query_params.get("err"),
        }
        ctx.update(_live_ctx(conn, rnd))
        ctx.update(_pk_ctx(conn, rnd, None))
        ctx["pick"] = db.pk_pick(conn, rnd)
    return templates.TemplateResponse(request, "admin.html", ctx)


@app.get("/admin/screen", response_class=HTMLResponse)
def admin_screen(request: Request):
    """投影用大螢幕：比賽中顯示比賽畫面（觀眾視角），下注中顯示下注狀況，沒比賽時顯示排行榜。
    比賽開始、結束會自己切換畫面，不用碰電腦。"""
    _require_admin(request)
    with db.read() as conn:
        rnd = db.active_round(conn)
        ctx = {"round": rnd, "board": db.leaderboard(conn), "min_bet": db.MIN_BET,
               "data_url": "/admin/leaderboard/data", "epoch": db.get_epoch(conn), "opening": db.opening_on(conn), "intro": db.intro_on(conn), "team_prize": db.TEAM_MATCH_PRIZE,
               "fighters": (fighters := _fighters(conn)), "people_v": _people_v(fighters), **_ceremony_ctx(conn), **_finale_ctx(conn)}
        ctx.update(_live_ctx(conn, rnd))
        ctx.update(_pk_ctx(conn, rnd, None))
        ctx["crowd"] = []
        def add(u, side):          # 沒有角色圖的人也要上：團體賽用剪影，其他用灰色小人
            if u:
                ctx["crowd"].append({"uid": u["id"], "side": side, "team": u["team"], "name": u["name"], "vars": char_vars(u["avatar"])})
        if rnd and rnd["kind"] == "pk" and rnd["game"] in TEAM_GAMES:   # 團體賽：兩隊的人都上大螢幕
            for side, team in (("A", rnd["team_a"]), ("B", rnd["team_b"])):
                for m in db.team_members(conn, team):
                    add(db.get_user(conn, m["id"]), side)
        elif rnd and rnd["kind"] == "pk" and rnd["game"] in SOLO_GAMES:   # 全員賽：每個人都上
            for u in db.users(conn):
                add(db.get_user(conn, u["id"]), "S")
        elif rnd and rnd["kind"] == "pk" and rnd["game"] not in SOLO_GAMES:   # PK：兩位選手
            add(ctx.get("pk_a"), "A")
            add(ctx.get("pk_b"), "B")
    return templates.TemplateResponse(request, "screen.html", ctx)


def _people_v(fighters) -> int:
    """名單的版本：有人換隊、改名、換角色圖就會變，大螢幕靠它知道要重新整理。"""
    return zlib.crc32(repr(fighters).encode())


def _fighters(conn) -> list[dict]:
    """選角畫面用：所有玩家。"""
    return [{"id": u["id"], "name": u["name"], "team": u["team"], "vars": char_vars(u["avatar"])} for u in db.users(conn)]


def _ceremony_ctx(conn) -> dict:
    """大螢幕的抽獎／選禮物畫面。大螢幕本身就是公布的地方，所以拿得到已公布的最新結果。"""
    c = shop.ceremony(conn, spoiler=True)
    if c["current"]:                          # 沒選角色的用同名照片：規則在 db.BALANCE_SQL
        c["current"]["avatar"] = db.get_user(conn, c["current"]["user_id"])["avatar"]
    people = {u["id"]: {"id": u["id"], "name": u["name"], "team": u["team"], "vars": char_vars(u["avatar"])}
              for u in db.users(conn) if shop.my_gift(conn, u["id"])}
    hand = None            # 交禮物的畫面：誰把幾號交給誰；交換時另外帶最後一位回送的禮物
    last = c["picks"][-1] if c["picks"] else None
    if c["stage"] == "draw" and last and last["open"]:
        giver, back = last["gift_id"], None
        if last["swap_with"]:
            t = c["picks"][last["swap_with"] - 1]
            giver, back = t["user_id"], t["no"]
        g = shop.my_gift(conn, giver)
        clues = [] if back else [g[f"clue{i}"] for i in (1, 2, 3)]      # 揭曉是誰之前，先一條一條公布線索
        hand = {"giver": people[giver], "to": people[last["user_id"]], "no": last["no"], "back": back, "clues": clues,
                "owner": last["owner"], "age": max(0.0, time.time() - last["announced_at"])}
    gone = {p["user_id"] for p in (c["picks"][:-1] if c["phase"] == "spin" else c["picks"])}
    box = [shop.tickets(conn, uid) for uid in people if uid not in gone]     # 箱子裡還有幾個人的券
    return {"c": c, "box_people": len(box), "box_tickets": sum(box), "in_ceremony": c["stage"] in shop.CEREMONY, "shop_open": shop.is_open(conn), "hand": hand,
            "people": list(people.values()), "gift_nos": [g["no"] for g in shop.gifts_for(conn, 0)],
            "ceremony_v": "|".join(map(str, (c["stage"], "shown" if hand else c["phase"], len(c["picks"]), c["total"],
                                              db.get_epoch(conn))))}


@app.get("/admin/screen/ceremony")
def admin_screen_ceremony(request: Request):
    """儀式進行中大螢幕每秒問一次。spin = 剛抽出、動畫要播的那一位。"""
    _require_admin(request)
    with db.read() as conn:
        ctx = _ceremony_ctx(conn)
    spin, picks = None, ctx["c"]["picks"]
    if ctx["c"]["phase"] == "spin":
        spin = {"pos": picks[-1]["pos"], "uid": picks[-1]["user_id"], "tickets": ctx["box_tickets"],
                "age": max(0.0, time.time() - picks[-1]["drawn_at"])}
    return JSONResponse({"v": ctx["ceremony_v"], "spin": spin,
                         "html": templates.get_template("_ceremony.html").render(ctx)})


def _finale_ctx(conn) -> dict:
    """大螢幕的頒獎、選禮物、總表。"""
    f = finale.view(conn)
    return {"f": f, "in_finale": f["stage"] in finale.ON_SCREEN, "finale_v": finale.screen_v(f, db.get_epoch(conn)),
            "fresh": time.time() - float(finale._meta(conn, "finale_at") or 0) < 15}


@app.get("/admin/screen/finale")
def admin_screen_finale(request: Request):
    """結算、選禮物時大螢幕每秒問一次。"""
    _require_admin(request)
    with db.read() as conn:
        ctx = _finale_ctx(conn)
    return JSONResponse({"v": ctx["finale_v"], "on": ctx["in_finale"], "open_in": ctx["f"]["open_in"], "bgm": "party" if ctx["f"]["stage"] == "rank" else "gifts",
                         "html": templates.get_template("_finale.html").render(ctx)})


@app.get("/admin/screen/state")
def admin_screen_state(request: Request):
    _require_admin(request)
    with db.read() as conn:
        rnd = db.active_round(conn)
        epoch = db.get_epoch(conn)
        mall = [shop.stage(conn) in shop.CEREMONY, shop.is_open(conn)]
        people_v, opening, intro = _people_v(_fighters(conn)), db.opening_on(conn), db.intro_on(conn)
        pick, in_finale = db.pk_pick(conn, rnd), finale.stage(conn) in finale.ON_SCREEN
    return JSONResponse({"finale": in_finale, "opening": opening, "intro": intro, "people": people_v, "round": rnd["id"] if rnd else None, "ceremony": mall[0], "shop_open": mall[1],
                         "status": rnd["status"] if rnd else None, "epoch": epoch, "pick": pick,
                         "progress": hub.game.host_status() if hub.game else "", "wait": bool(hub.game and hub.game.holding),
                         "controls": hub.game.controls() if hasattr(hub.game, "controls") else None})


@app.get("/admin/screen/board", response_class=HTMLResponse)
def admin_screen_board(request: Request):
    """大螢幕排行榜的內容（每 5 秒換一次）。"""
    _require_admin(request)
    with db.read() as conn:
        ctx = {"board": db.leaderboard(conn), "min_bet": db.MIN_BET}
    return templates.TemplateResponse(request, "_scrboard.html", ctx)


@app.get("/admin/screen/draw")
def admin_screen_draw(request: Request):
    """PK 選選手：大螢幕常常問，照著預覽、輪轉、停下。只有這裡拿得到還沒公布的人。"""
    _require_admin(request)
    with db.read() as conn:
        return JSONResponse(db.pk_pick(conn, db.active_round(conn), screen=True))


def _opt_teams(conn, rnd) -> dict:
    """每個選項對應的隊伍（顯示顏色用，不再顯示 A／B）：
    團體賽用兩隊；PK 用兩位選手自己的隊。"""
    out = {"A": None, "B": None}
    if rnd is None:
        return out
    if rnd["team_a"]:
        return {"A": rnd["team_a"], "B": rnd["team_b"]}
    for side in "AB":
        pid = rnd[f"player_{side.lower()}"]
        u = db.get_user(conn, pid) if pid else None
        out[side] = u["team"] if u else None
    return out


def _live_ctx(conn, rnd):
    if rnd is None:
        return {"bets": [], "total_a": 0, "total_b": 0, "count_a": 0, "count_b": 0,
                "opt_team": _opt_teams(conn, rnd)}
    bets = db.round_bets(conn, rnd["id"])
    return {
        "bets": bets,
        "total_a": sum(b["amount"] for b in bets if b["choice"] == "A"),
        "total_b": sum(b["amount"] for b in bets if b["choice"] == "B"),
        "count_a": sum(1 for b in bets if b["choice"] == "A"),
        "count_b": sum(1 for b in bets if b["choice"] == "B"),
        "opt_team": _opt_teams(conn, rnd),
    }


@app.get("/admin/live", response_class=HTMLResponse)
def admin_live(request: Request, screen: bool = False):
    """管理員頁、大螢幕（screen=1）每幾秒抓一次，只更新下注狀況區塊。"""
    _require_admin(request)
    with db.read() as conn:
        rnd = db.active_round(conn)
        ctx = {"round": rnd, **_live_ctx(conn, rnd)}
    return templates.TemplateResponse(request, "_bets.html" if screen else "_live.html", ctx)


def _board_ctx(conn, data_url="/leaderboard/data", me=None, back=None):
    board = db.leaderboard(conn)
    return {"board": board, "teams": db.team_board(board), "round": db.active_round(conn), "min_bet": db.MIN_BET,
            "data_url": data_url, "me": me, "back": back}


@app.get("/leaderboard", response_class=HTMLResponse)
def public_leaderboard(request: Request):
    """公開排行榜（不用登入，可以投影到大螢幕），每 5 秒自動更新。"""
    with db.read() as conn:
        ctx = _board_ctx(conn)
    return templates.TemplateResponse(request, "leaderboard.html", ctx)


@app.get("/leaderboard/data", response_class=HTMLResponse)
def public_leaderboard_data(request: Request, me: int | None = None):
    with db.read() as conn:
        ctx = _board_ctx(conn, me=me)
    return templates.TemplateResponse(request, "_board.html", ctx)


@app.get("/p/{token}/leaderboard", response_class=HTMLResponse)
def player_leaderboard(request: Request, token: str):
    """玩家從自己的頁面點進來：標出自己、有返回鍵。"""
    with db.read() as conn:
        user = db.get_user_by_token(conn, token)
        if user is None:
            raise HTTPException(404)
        ctx = _board_ctx(conn, data_url=f"/leaderboard/data?me={user['id']}", me=user["id"],
                         back=f"/p/{token}")
    return templates.TemplateResponse(request, "leaderboard.html", ctx)


@app.get("/admin/leaderboard", response_class=HTMLResponse)
def admin_leaderboard(request: Request):
    """後台的獨立排行榜頁（適合投影），每 5 秒自動更新。"""
    _require_admin(request)
    with db.read() as conn:
        ctx = _board_ctx(conn, data_url="/admin/leaderboard/data")
    return templates.TemplateResponse(request, "leaderboard.html", ctx)


@app.get("/admin/leaderboard/data", response_class=HTMLResponse)
def admin_leaderboard_data(request: Request):
    _require_admin(request)
    with db.read() as conn:
        ctx = _board_ctx(conn)
    return templates.TemplateResponse(request, "_board.html", ctx)


def _admin_action(request: Request, fn, *args, ok: str):
    _require_admin(request)
    try:
        fn(*args)
    except db.BetError as e:
        return redirect("/admin", str(e), error=True)
    return redirect("/admin", ok)


@app.post("/admin/rounds")
def admin_create_round(request: Request, kind: str = Form("pk"), game: str = Form(""),
                       team_a: str = Form(""), team_b: str = Form(""), setting: str = Form(""),
                       clip_mode: str = Form(""), clips: list[str] = Form([])):
    _require_admin(request)
    ok = {"pk": "PK 盤已建立，選兩位選手上場。", "team": "團體賽已建立，準備好就按「開始」。",
          "solo": "全員賽已建立，請大家先開好頁面" + ("（和麥克風）" if game == "voice" else "") + "，準備好就按「開始」。"}.get(kind, "已建立。")
    if game == ListenGame.key:
        bank, bad = ListenGame.refresh()
        if not bank:
            return redirect("/admin", "；".join(bad), error=True)
        picks = [u for c in bank if (u := clip_url(c)) in clips] if clip_mode == "pick" else []
        if clip_mode == "pick" and not picks:
            return redirect("/admin", "還沒選題目，至少勾一題。", error=True)
        setting = str(len(picks)) if picks else setting
    try:
        db.create_round(kind, game or None, team_a or None, team_b or None, setting.strip() or None)
    except db.BetError as e:
        return redirect("/admin", str(e), error=True)
    if game == ListenGame.key:
        ListenGame.choose(picks)
    hub.versus = None
    db.set_opening(2)                       # 沒按 GAME START、沒按「介紹完了」就直接開盤：也算開始了
    return redirect("/admin", ok)


@app.post("/admin/rounds/{round_id}/pick")
async def admin_pick_pk(request: Request, round_id: int, side: str = Form(...), do: str = Form(...), user: int = Form(0)):
    """選一邊的 PK 選手（動作看 db.pick_pk）。不換頁，一律回傳現在的狀態。"""
    _require_admin(request)
    err = None
    try:
        await asyncio.to_thread(db.pick_pk, round_id, side, do, user)
    except db.BetError as e:
        err = str(e)
    with db.read() as conn:
        pick = db.pk_pick(conn, db.get_round(conn, round_id))
    await hub.to_screen({"type": "versus", "v": {"round": round_id}})      # 叫大螢幕馬上來問，不用等下一次輪詢
    return JSONResponse({"pick": pick, "error": err})


@app.post("/admin/rounds/{round_id}/open-bets")
def admin_open_pk(request: Request, round_id: int):
    return _admin_action(request, db.open_pk, round_id, ok="開放下注！")


@app.post("/admin/rounds/{round_id}/start")
async def admin_start_pk(request: Request, round_id: int, pick: str = Form("")):
    """pick：全員賽主持人指定的出題者（空白 = 用輪盤抽）。"""
    _require_admin(request)
    if hub.game is not None:
        return redirect("/admin", "已經有一場 PK 在進行中。", error=True)
    try:
        rnd = await asyncio.to_thread(db.start_pk, round_id)
    except db.BetError as e:
        return redirect("/admin", str(e), error=True)
    await hub.start(rnd, int(pick) if pick.isdigit() else None)
    return redirect("/admin", "已開始！")


@app.post("/admin/rounds/{round_id}/lock-start")
async def admin_lock_start(request: Request, round_id: int):
    """PK 盤：關盤＋開始一次完成。"""
    _require_admin(request)
    if hub.game is not None:
        return redirect("/admin", "已經有一場 PK 在進行中。", error=True)
    try:
        await asyncio.to_thread(db.lock_round, round_id)
        rnd = await asyncio.to_thread(db.start_pk, round_id)
    except db.BetError as e:
        return redirect("/admin", str(e), error=True)
    await hub.start(rnd)
    return redirect("/admin", "已關盤，比賽開始！")


@app.post("/admin/rounds/{round_id}/skip")
async def admin_skip(request: Request, round_id: int):
    """不等還沒連上的手機，直接開始；全員賽也用來跳過目前的等待（例如等出題、看排行榜）。"""
    _require_admin(request)
    g = hub.game
    if g is None or g.round_id != round_id or not hasattr(g, "skip"):
        return redirect("/admin", "這場比賽不能跳過。", error=True)
    g.skip()
    return redirect("/admin", "已跳到下一步。")


@app.post("/admin/rounds/{round_id}/host")
async def admin_host(request: Request, round_id: int, do: str = Form(...), at: str = Form(...)):
    """主持人的按鈕（重播、揭曉…）。按到舊畫面的、連按兩下的不算；一律回傳現在的按鈕。"""
    _require_admin(request)
    g = hub.game
    if g is None or g.round_id != round_id or not hasattr(g, "host"):
        return JSONResponse({"controls": None}, status_code=409)
    return JSONResponse({"done": g.host(do, at), "controls": g.controls()})


@app.get("/admin/clips", response_class=HTMLResponse)
def admin_clips(request: Request):
    """聽廣告猜句子的題庫：試播每一題、對字幕的時間。清單不放答案，主持人自己也可以玩；要看答案得自己點開。"""
    _require_admin(request)
    bank, bad = clips.load()
    played = ListenGame.played()
    return templates.TemplateResponse(request, "admin_clips.html", {
        "clips": [{**c, "url": clips.url(c), "played": clips.url(c) in played, "cover_text": clips.cover_text(c["cover"]), "lines_text": clips.lines_text(c["lines"]),
                   "t_text": " ".join(f"{v:g}" for v in c["t"])} for c in bank], "bad": bad,
        "msg": request.query_params.get("msg"), "err": request.query_params.get("err"),
    })


@app.post("/admin/clips/save")
def admin_clip_save(request: Request, video: str = Form(...), was: float = Form(...), start: float = Form(...), end: float = Form(...),
                    play_from: float = Form(...), play_to: float = Form(...), t: str = Form(""), lines: str = Form(""), shift: float = Form(0),
                    sub: float = Form(95), cover: str = Form(""), use: bool = Form(False), save: bool = Form(True)):
    """改一題。video＋原本的開始秒數 = 哪一題。save=0：只檢查，把播放器要的東西傳回去（試播還沒存的數字）。"""
    _require_admin(request)
    try:
        with clips.LOCK:
            data = clips.read_raw()
            clip = next((c for c in data if isinstance(c, dict) and c.get("video") == video and c.get("start") == was), None)
            if clip is None:
                raise ValueError("題庫剛剛被改過，請重新整理這一頁")
            clip.update({"from": round(play_from, 2), "to": round(play_to, 2), "start": round(start, 3), "end": round(end, 3), "t": clips.parse_times(t),
                         "lines": clips.parse_lines(lines), "shift": round(shift, 3), "sub": sub, "cover": clips.parse_cover(cover), "use": use})
            if p := clips.problems(clip):
                raise ValueError("；".join(p))
            if save:
                clips.save(data)
    except (ValueError, OSError) as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    clip = clips.filled(clip)
    rows = [{"text": x["text"], "tap": clips.units(x["text"])[:clips.spoken(x["text"])]} for x in clip["lines"]]
    return JSONResponse({"clip": clips.for_screen(clip), "answer": clip["answer"], "was": clip["start"], "lines": clips.lines_text(clip["lines"]),
                         "rows": [*rows, {"text": clip["answer"], "tap": list(clips.letters(clip["answer"]))}]})


@app.post("/admin/rounds/{round_id}/lock")
def admin_lock(request: Request, round_id: int):
    return _admin_action(request, db.lock_round, round_id, ok="已關盤，玩家無法再下注或修改。")


@app.post("/admin/rounds/{round_id}/reopen")
def admin_reopen(request: Request, round_id: int):
    return _admin_action(request, db.reopen_round, round_id, ok="已重新開盤。")


@app.post("/admin/rounds/{round_id}/settle")
def admin_settle(request: Request, round_id: int, result: str = Form(...)):
    return _admin_action(request, db.settle_round, round_id, result, ok=f"已結算，正確答案：{result}。")


@app.post("/admin/rounds/{round_id}/void")
async def admin_void(request: Request, round_id: int):
    _require_admin(request)
    try:
        await asyncio.to_thread(db.void_round, round_id)
    except db.BetError as e:
        return redirect("/admin", str(e), error=True)
    await hub.stop(round_id)
    with db.read() as conn:
        rnd = db.get_round(conn, round_id)
    return redirect("/admin", "已作廢這一場（不會發點數）。" if rnd and rnd["game"] in NOBET_GAMES else "已作廢，所有下注退還。")


@app.post("/admin/versus")
async def admin_versus(request: Request, a: str = Form(""), b: str = Form(""), game: str = Form(""), setting: str = Form("")):
    """後台選團體賽隊伍時，大螢幕同步顯示選角畫面。a、b 是隊伍，沒帶 = 收起來。"""
    _require_admin(request)
    ok = a in db.TEAMS and b in db.TEAMS and game in TEAM_GAMES
    val = int(setting) if setting.strip().isdigit() else None
    hub.versus = {"a": a, "b": b, "game": game, **({"setting": val} if val is not None else {})} if ok else None
    await hub.to_screen({"type": "versus", "v": hub.versus})
    return Response(status_code=204)


# ======================= 彈幕（手機送字，大螢幕飄過）=======================

DM_MAX, DM_GAP = 24, 1          # 一則最多幾個字；同一個人隔幾秒才能再送
DM_BURST, DM_WINDOW = 12, 6     # 全部人加起來：幾秒內最多幾則，免得塞滿大螢幕
_dm_last: dict[int, float] = {}
DM_SAME = 3                     # 匿名的同一句先併成 ×2、×3，滿了就另外飄一則；大螢幕滿了才繼續併，不擋人
_dm_recent: deque[list] = deque(maxlen=DM_BURST)      # [什麼時候, 哪一句, 併了幾次]
# 連線紀錄會印出玩家的專屬連結，匿名彈幕就對得出是誰，所以送彈幕不記
logging.getLogger("uvicorn.access").addFilter(lambda r: "/danmaku" not in r.getMessage())


@app.post("/p/{token}/danmaku")
async def danmaku_send(token: str, text: str = Form(""), anon: str = Form("")):
    """內容不存檔。匿名時連大螢幕都不會收到名字。"""
    with db.read() as conn:
        user, on = _player(conn, token), db.danmaku_on(conn)
    text = " ".join("".join(c for c in text if c.isprintable() or c in "\u200d\t\n").split())[:DM_MAX]     # 拿掉看不見的字元
    if not on:
        return JSONResponse({"error": "主持人把彈幕關掉了。"}, status_code=403)
    if getattr(hub.game, "quiet", False) and text not in CANS[hub.game.key]["play"]:      # 罐頭的不會洩漏答案，可以送
        return JSONResponse({"error": "正在猜題，比完再送。"}, status_code=403)
    if not text.strip("\u200d "):
        return JSONResponse({"error": "先打幾個字再送出。"}, status_code=400)
    now = time.monotonic()
    if now - _dm_last.get(user["id"], -DM_GAP) < DM_GAP:
        return JSONResponse({"error": f"送太快了，等 {DM_GAP} 秒再送。"}, status_code=429)
    live = [d for d in _dm_recent if now - d[0] < DM_WINDOW]
    same = next((d for d in reversed(live) if anon and d[1] == text), None)
    again = bool(same) and (same[2] < DM_SAME or len(live) == DM_BURST)
    if not again and len(live) == DM_BURST:
        return JSONResponse({"error": "大螢幕彈幕滿了，等幾秒再送。"}, status_code=429)
    _dm_last[user["id"]] = now
    if again:
        same[2] += 1
    else:
        _dm_recent.append([now, text if anon else "", 1])
    msg = {"type": "dm", "text": text, "again": again, **({} if anon else {"name": user["name"], "team": user["team"]})}
    if getattr(hub.game, "key", "") == "listen":      # 聽廣告：大家的手機上面也看得到彈幕
        await hub.broadcast({**msg, "round": hub.game.round_id})
    else:
        await hub.to_screen(msg)
    return JSONResponse({"ok": True})


EMOJI = "👏 ❤️ 🔥 😡 💩 🤡 🤮 🥱".split()       # 手機上可以直接點的表情，最多 10 個
templates.env.globals["EMOJI"] = EMOJI
templates.env.globals["DM_GENERAL"] = GENERAL
_emo_last: dict[int, float] = {}


def danmaku_open() -> bool:
    with db.read() as conn:
        return db.danmaku_on(conn)


templates.env.globals["danmaku_open"] = danmaku_open


def bgm_volume() -> int:
    with db.read() as conn:
        return db.bgm_volume(conn)


templates.env.globals["bgm_volume"] = bgm_volume


@app.post("/p/{token}/danmaku/emoji")
async def danmaku_emoji(token: str, e: str = Form(""), to: str = Form("")):
    """e：第幾個表情，連點的接在一起（"0022"）。to：丟給 A 還是 B。大螢幕不會收到是誰送的。"""
    with db.read() as conn:
        user, on = _player(conn, token), db.danmaku_on(conn)
    if not on or getattr(hub.game, "quiet", False):
        return Response(status_code=403)
    picks = [EMOJI[int(c)] for c in e[:12] if c in "0123456789"[:len(EMOJI)]]
    now = time.monotonic()
    if picks and now - _emo_last.get(user["id"], -1) >= .2:
        _emo_last[user["id"]] = now
        await hub.to_screen({"type": "emo", "e": picks, "to": to if to in ("A", "B") else ""})
    return Response(status_code=204)


@app.post("/admin/opening")
async def admin_opening(request: Request, value: int = Form(...)):
    """0 = 按下 GAME START（大螢幕演特效，接著是遊戲介紹），1 = 回到開場畫面，2 = 介紹完了。"""
    _require_admin(request)
    if not value:
        await hub.to_screen({"type": "gamestart"})
    await asyncio.to_thread(db.set_opening, value)
    return redirect("/admin", {0: "大螢幕要放遊戲介紹了，講完按「介紹完了」。", 1: "大螢幕回到開場畫面了。"}.get(value, "介紹完了，可以開第一場。"))


@app.post("/admin/danmaku")
async def admin_danmaku(request: Request, value: int = Form(...)):
    _require_admin(request)
    await asyncio.to_thread(db.set_danmaku, bool(value))
    if not value:
        await hub.to_screen({"type": "dm_off"})
    return redirect("/admin", "彈幕已開啟。" if value else "彈幕已關閉，大螢幕上的也清掉了。")


@app.post("/admin/bgm")
async def admin_bgm(request: Request, value: int = Form(..., ge=0, le=100)):
    _require_admin(request)
    await asyncio.to_thread(db.set_bgm_volume, value)
    await hub.to_screen({"type": "bgm", "v": value})
    return redirect("/admin", f"背景音樂音量 {value}。" if value else "背景音樂已關掉。")


# ======================= 即時連線（PK 觀戰 / 連打）=======================

# ---------------- 聲音模仿：上傳錄音、播放錄音 ----------------
MAX_WAV = 16000 * 2 * 11 + 44          # 16kHz 16-bit 單聲道，最多約 11 秒


@app.post("/pk/voice")
async def pk_voice(request: Request):
    import base64
    try:
        body = await request.json()
        token, round_id, role = body["t"], int(body["round"]), body["role"]
        wav = base64.b64decode(body["wav"], validate=True)
    except Exception:
        return JSONResponse({"error": "資料格式不正確。"}, status_code=400)
    with db.read() as conn:
        user = db.get_user_by_token(conn, str(token))
    if user is None:
        return JSONResponse({"error": "連結無效。"}, status_code=403)
    g = hub.game
    if g is None or g.round_id != round_id or not hasattr(g, "submit"):
        return JSONResponse({"error": "比賽已經結束了。"}, status_code=409)
    if not (wav[:4] == b"RIFF" and wav[8:12] == b"WAVE" and len(wav) <= MAX_WAV):
        return JSONResponse({"error": "錄音太長或格式不對。"}, status_code=400)
    err = await g.submit(user["id"], role, wav, body.get("feats"))
    if err:
        return JSONResponse({"error": err}, status_code=400)
    # 模仿：馬上告訴本人相似度（別人要到排行榜才看得到）
    score = g.imits.get(user["id"], {}).get("score") if role == "imitate" else None
    return JSONResponse({"ok": True, "score": score})


@app.get("/pk/clip/{round_id}/{clip_id}")
def pk_clip(round_id: int, clip_id: str):
    g = hub.game
    wav = getattr(g, "clips", {}).get(clip_id) if g is not None and g.round_id == round_id else None
    if wav is None:
        raise HTTPException(404, "錄音不存在或比賽已結束。")
    return Response(wav, media_type="audio/wav", headers={"Cache-Control": "no-store"})


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    """玩家用 ?t=<token> 連線；管理員用登入的 session。選手送 JSON 動作（見 game.py 各遊戲的 handle）。"""
    token = ws.query_params.get("t")
    user_id = None
    if token:
        with db.read() as conn:
            user = db.get_user_by_token(conn, token)
        if user is None:
            await ws.close(code=4404)
            return
        user_id = user["id"]
    elif ws.session.get("admin") is not True:
        await ws.close(code=4403)
        return

    await ws.accept()
    hub.clients[ws] = user_id
    try:
        if hub.game:
            await hub.send(ws, hub.game.message())
            if user_id is None and (extra := hub.game.private()):
                await hub.send(ws, extra)
        elif user_id is None:             # 大螢幕：斷線期間可能已經收掉，沒有也要送
            await hub.send(ws, {"type": "versus", "v": hub.versus})
        while True:
            hub.handle(user_id, await ws.receive_text())
    except WebSocketDisconnect:
        pass
    finally:
        hub.clients.pop(ws, None)
        if hub.game and hub.game.holding:          # 等大家的時候有人斷線：畫面上的名單要跟著變
            hub.game.mark()


@app.post("/admin/players")
def admin_add_player(request: Request, name: str = Form(""), team: str = Form("")):
    return _admin_action(request, db.create_user, name, team, ok=f"已新增玩家「{name.strip()}」。")


@app.post("/admin/players/{user_id}/team")
def admin_set_team(request: Request, user_id: int, team: str = Form("")):
    return _admin_action(request, db.set_team, user_id, team,
                         ok=f"已改為「{db.TEAMS.get(team, '未分隊')}」。")


@app.post("/admin/players/{user_id}/avatar")
def admin_set_avatar(request: Request, user_id: int, avatar: str = Form("")):
    return _admin_action(request, db.set_avatar, user_id, avatar, char_names(),
                         ok=f"角色已改為「{avatar}」。" if avatar else "角色已改為自動，有同名照片就會用。")


@app.post("/admin/awards")
def admin_award(request: Request, target: str = Form(""), amount: str = Form(""),
                reason: str = Form("")):
    _require_admin(request)
    try:
        msg = db.award(target, int(amount), reason)
    except ValueError:
        return redirect("/admin", "點數必須是整數。", error=True)
    except db.BetError as e:
        return redirect("/admin", str(e), error=True)
    return redirect("/admin", msg)


@app.post("/admin/awards/{batch}/undo")
def admin_undo_award(request: Request, batch: str):
    return _admin_action(request, db.undo_award, batch, ok="已撤銷這筆發放。")


@app.post("/admin/reset-game")
async def admin_reset_game(request: Request):
    _require_admin(request)
    if hub.game:                               # 比賽打到一半：先停掉，大螢幕和手機才會跟著換
        await hub.stop(hub.game.round_id)
    hub.versus = None
    path = await asyncio.to_thread(db.reset_game)
    return redirect("/admin", f"已重新開始，大螢幕回到 GAME START，所有人回到 {db.INITIAL_POINTS} 點。舊資料備份在 {os.path.relpath(path, BASE_DIR)}")


@app.post("/admin/players/{user_id}/delete")
def admin_delete_player(request: Request, user_id: int):
    _require_admin(request)
    try:
        name = db.delete_user(user_id)
    except db.BetError as e:
        return redirect("/admin", str(e), error=True)
    return redirect("/admin", f"已刪除玩家「{name}」。")


@app.post("/admin/players/{user_id}/reset")
def admin_reset_link(request: Request, user_id: int):
    return _admin_action(request, db.reset_token, user_id, ok="已重新產生連結，舊連結失效。")


# ---------- 商場控台 ----------

@app.get("/admin/shop", response_class=HTMLResponse)
def admin_shop(request: Request):
    _require_admin(request)
    if not shop.MALL_OPEN:
        return redirect("/admin")
    with db.read() as conn:
        ctx = {"rows": shop.admin_rows(conn), "c": shop.ceremony(conn), "open": shop.is_open(conn),
               "prices": shop.prices(conn), "free": shop.FREE_TICKETS, "version": shop.version(conn),
               "gift_nos": [g["no"] for g in shop.gifts_for(conn, 0) if not g["taken_by"]],
               "has_round": db.active_round(conn) is not None,
               "msg": request.query_params.get("msg"), "err": request.query_params.get("err")}
    return templates.TemplateResponse(request, "admin_shop.html", ctx)


@app.get("/admin/shop/state")
def admin_shop_state(request: Request):
    _require_admin(request)
    with db.read() as conn:
        return JSONResponse({"v": shop.version(conn)})


def _admin_shop_action(request: Request, fn, *args, ok: str | None = None):
    _require_admin(request)
    if not shop.MALL_OPEN:
        return redirect("/admin")
    try:
        msg = fn(*args)
    except db.BetError as e:
        return redirect("/admin/shop", str(e), error=True)
    return redirect("/admin/shop", ok or msg)


@app.post("/admin/shop/open")
def admin_shop_open(request: Request, value: int = Form(...)):
    return _admin_shop_action(request, shop.set_open, bool(value), ok="商場開門了！" if value else "商場已打烊。")


@app.post("/admin/shop/prices")
def admin_shop_prices(request: Request, clue1: str = Form(""), clue2: str = Form(""),
                      clue3: str = Form(""), ticket: str = Form("")):
    return _admin_shop_action(request, shop.set_prices,
                              {"clue1": clue1, "clue2": clue2, "clue3": clue3, "ticket": ticket}, ok="價格已更新。")


@app.post("/admin/shop/pick")
def admin_shop_pick(request: Request, no: int = Form(...), pos: int = Form(...)):
    return _admin_shop_action(request, shop.pick_gift, None, no, pos)


@app.post("/admin/shop/swap")
def admin_shop_swap(request: Request, target: int = Form(...), pos: int = Form(...)):
    return _admin_shop_action(request, shop.swap_gift, None, target, pos)


_SHOP_STEPS = {
    "start-draw": (shop.start_draw, "開始抽獎，抽獎券已停售。"),
    "draw": (shop.draw_next, "開獎中，請看大螢幕！"),
    "announce": (shop.announce, None),
    "rechoose": (shop.rechoose, "已請他重選。"),
    "reveal": (shop.reveal, "大螢幕顯示總表。"),
    "end": (shop.end, "大螢幕已回到排行榜。"),
    "reset-draw": (shop.reset_draw, "抽獎結果已清除，回到抽獎之前。"),
}


@app.post("/admin/shop/step/{step}")
def admin_shop_step(request: Request, step: str):
    if step not in _SHOP_STEPS:
        raise HTTPException(404)
    fn, ok = _SHOP_STEPS[step]
    return _admin_shop_action(request, fn, ok=ok)


# ---------- 結算、選禮物（finale.py） ----------

def _finale_page(request: Request, **extra):
    with db.read() as conn:
        f, rnd = finale.view(conn), db.active_round(conn)
        ctx = {"f": f, "v": finale.admin_v(conn), "round": rnd, "board": f["ranks"] or db.leaderboard(conn),
               "msg": request.query_params.get("msg"), "err": request.query_params.get("err"), "bad": [], **extra}
    totals = [u["total"] for u in ctx["board"]]
    ctx["ties"] = {t for t in totals if totals.count(t) > 1}
    return templates.TemplateResponse(request, "admin_finale.html", ctx)


@app.get("/admin/finale", response_class=HTMLResponse)
def admin_finale(request: Request):
    _require_admin(request)
    return _finale_page(request)


@app.get("/admin/finale/state")
def admin_finale_state(request: Request):
    _require_admin(request)
    with db.read() as conn:
        return JSONResponse({"v": finale.admin_v(conn)})


@app.post("/admin/finale/list", response_class=HTMLResponse)
def admin_finale_list(request: Request, text: str = Form("")):
    """貼上整份清單。看不懂的幾行留在輸入框裡，改好可以再送一次。"""
    _require_admin(request)
    try:
        n, bad = finale.save_list(text)
    except db.BetError as e:
        return redirect("/admin/finale", str(e), error=True)
    if bad:
        return _finale_page(request, bad=bad, saved=n)
    return redirect("/admin/finale", f"收下 {n} 份禮物。" if n else "還沒貼上清單。", error=not n)


async def _finale_action(request: Request, fn, *args, ok: str | None = None):
    _require_admin(request)
    try:
        await asyncio.to_thread(fn, *args)
    except db.BetError as e:
        return redirect("/admin/finale", str(e), error=True)
    await hub.to_screen({"type": "finale"})          # 大螢幕馬上換，不用等下一次詢問
    return redirect("/admin/finale", ok)


@app.post("/admin/finale/gift")
async def admin_finale_gift(request: Request, no: int = Form(...), price: int = Form(...), tags: str = Form("")):
    return await _finale_action(request, finale.save_gift, no, price, tags, ok=f"{no} 號存好了。")


@app.post("/admin/finale/gift/delete")
async def admin_finale_gift_delete(request: Request, no: int = Form(...)):
    return await _finale_action(request, finale.delete_gift, no, ok=f"{no} 號刪掉了。")


@app.post("/admin/finale/give")
async def admin_finale_give(request: Request, no: int = Form(...), user_id: int = Form(...)):
    return await _finale_action(request, finale.give, no, user_id)


@app.post("/admin/finale/take")
async def admin_finale_take(request: Request, no: int = Form(...)):
    return await _finale_action(request, finale.take, no)


@app.post("/admin/finale/turn")
async def admin_finale_turn(request: Request, at: int = Form(...)):
    return await _finale_action(request, finale.turn, at)


_FINALE_STEPS = {
    "settle": (finale.settle, "結算好了，大螢幕正在頒獎。"),
    "cancel": (finale.cancel, "已取消結算，可以繼續比賽。"),
    "start": (finale.start, None),
    "race": (finale.race, None),
    "back": (finale.back, "已清掉，回到頒獎畫面。"),
    "finish": (finale.finish, "結束，大螢幕回到排行榜。"),
    "reopen": (finale.reopen, "大螢幕再放一次總表。"),
}


@app.post("/admin/finale/step/{step}")
async def admin_finale_step(request: Request, step: str):
    if step not in _FINALE_STEPS:
        raise HTTPException(404)
    fn, ok = _FINALE_STEPS[step]
    return await _finale_action(request, fn, ok=ok)

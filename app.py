import asyncio
import os
import secrets
import time
from urllib.parse import quote

from fastapi import FastAPI, Form, HTTPException, Request, WebSocket, WebSocketDisconnect
from markupsafe import Markup
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

import casino
import db
import shop
from pk.hub import hub
from pk.registry import GAME_INFO, NOBET_GAMES, PK_GAMES, SOLO_GAMES, TEAM_GAMES, client_js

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
    """角色圖的網址代號；換了圖（修改時間變）代號就變，瀏覽器會重抓。沒有這個角色回傳 None。"""
    if not name or name not in char_names():
        return None
    import hashlib
    mtime = os.path.getmtime(os.path.join(CHARS_DIR, f"{name}.png"))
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
    8 思考、9 點擊、10 說話、11 唱歌（tools/import_sheet.py 的 ROW_KEYS）。"""
    cid = char_id(name)
    if not cid:
        return ""
    import json, struct
    with open(os.path.join(CHARS_DIR, f"{name}.png"), "rb") as f:
        w, h = struct.unpack(">II", f.read(24)[16:24])
    # <名字>.json（轉檔時產生）：k = 圖的密度倍率，rope = 拔河繩子在格子裡的高度
    meta = {}
    try:
        with open(os.path.join(CHARS_DIR, f"{name}.json"), encoding="utf-8") as f:
            meta = json.load(f)
    except (OSError, ValueError):
        pass
    k = meta.get("k", 1) or 1
    return (f"--sheet: var(--ch-{cid}); --fw: {w / 8 / k:g}px; --fh: {h / SPRITE_ROWS / k:g}px; "
            f"--rows: {SPRITE_ROWS}; --rope: {meta.get('rope', 0.706)}")


templates.env.globals["char_names"] = char_names
templates.env.globals["char_vars"] = char_vars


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
from pk.registry import SETTINGS as GAME_SETTINGS  # noqa: E402
templates.env.globals["GAME_SETTINGS"] = GAME_SETTINGS
templates.env.globals["GAME_CLIENT_JS"] = Markup(client_js())

# 遊戲需要的第三方 JS（例如聲音模仿用的 Meyda）：一樣內嵌，不讓瀏覽器另外抓（會被 ngrok 警告頁擋）
_vendor_cache: dict = {}


def vendor_js(game: str | None) -> Markup:
    from pk.registry import SPEC_BY_KEY
    name = getattr(SPEC_BY_KEY.get(game), "VENDOR_JS", None)
    if not name:
        return Markup("")
    if name not in _vendor_cache:
        with open(os.path.join(BASE_DIR, "static", "vendor", name), encoding="utf-8") as f:
            _vendor_cache[name] = Markup(f.read().replace("</", "<\\/"))
    return _vendor_cache[name]


templates.env.globals["vendor_js"] = vendor_js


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
    available = user["balance"] + (bet["amount"] if bet else 0)
    return templates.TemplateResponse(request, "player.html", {
        **pk,
        "user": user, "round": rnd, "bet": bet, "history": history, "epoch": epoch, "adj": adj,
        "shop": shop_entry,
        "max_bet": available if db.MAX_BET is None else min(db.MAX_BET, available), "min_bet": db.MIN_BET,
        # 剩不到最低注額就等於出局
        "eliminated": user["balance"] < db.MIN_BET and user["pending"] == 0,
        "msg": request.query_params.get("msg"), "err": request.query_params.get("err"),
    })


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
    return _manifest(f"DS科大賭場 · {user['name']}", "DS科大賭場", f"/p/{token}")


@app.get("/admin/manifest.webmanifest")
def admin_manifest():
    return _manifest("DS科大賭場 · 後台", "DS賭場後台", "/admin")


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
    return JSONResponse({"shop": mall["key"], "my_pick": mall["turn"],
                         "round": rnd["id"] if rnd else None,
                         "status": rnd["status"] if rnd else None, "mine": mine,
                         "epoch": epoch, "adj": adj, "team": user["team"]})


# ======================= 娛樂城（玩家自己玩） =======================

@app.get("/p/{token}/casino", response_class=HTMLResponse)
def casino_page(request: Request, token: str):
    with db.read() as conn:
        user = _player(conn, token)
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
    with db.read() as conn:
        rnd = db.active_round(conn)
        ctx = {
            "round": rnd,
            "board": db.leaderboard(conn),
            "past": db.past_rounds(conn),
            "awards": db.recent_awards(conn),
            "casino": casino.summary(conn),
            "team_counts": db.team_counts(conn),
            "prize": db.MAIN_MATCH_PRIZE,
            "team_prize": db.TEAM_MATCH_PRIZE,
            "base_url": _public_url(request),
            "game_alive": hub.game is not None,
            "game_skip": hub.game is not None and hasattr(hub.game, "skip"),
            "msg": request.query_params.get("msg"),
            "err": request.query_params.get("err"),
        }
        ctx.update(_live_ctx(conn, rnd))
        ctx.update(_pk_ctx(conn, rnd, None))
        ctx["draw"] = db.pk_draw(conn, rnd)
        ctx["drawn"] = [db.get_user(conn, rnd[k]) for k in ("player_a", "player_b")] if ctx["draw"] and ctx["draw"]["done"] else []
    return templates.TemplateResponse(request, "admin.html", ctx)


@app.get("/admin/screen", response_class=HTMLResponse)
def admin_screen(request: Request):
    """投影用大螢幕：比賽中顯示比賽畫面（觀眾視角），下注中顯示下注狀況，沒比賽時顯示排行榜。
    比賽開始、結束會自己切換畫面，不用碰電腦。"""
    _require_admin(request)
    with db.read() as conn:
        rnd = db.active_round(conn)
        ctx = {"round": rnd, "board": db.leaderboard(conn), "min_bet": db.MIN_BET,
               "data_url": "/admin/leaderboard/data", "epoch": db.get_epoch(conn),
               **_ceremony_ctx(conn)}
        ctx.update(_live_ctx(conn, rnd))
        ctx.update(_pk_ctx(conn, rnd, None))
        ctx["wheel"] = [{"id": u["id"], "name": u["name"], "team": u["team"], "vars": char_vars(u["avatar"])}
                        for u in db.users(conn)] if rnd and rnd["status"] == "voting" else []
        ctx["crowd"] = []
        def add(u, side, always=False):
            if u and (always or char_id(u["avatar"])):
                ctx["crowd"].append({"uid": u["id"], "side": side, "team": u["team"], "name": u["name"], "vars": char_vars(u["avatar"])})
        if rnd and rnd["kind"] == "pk" and rnd["game"] in TEAM_GAMES:   # 團體賽：兩隊有角色的人都上大螢幕
            for side, team in (("A", rnd["team_a"]), ("B", rnd["team_b"])):
                for m in db.team_members(conn, team):
                    add(db.get_user(conn, m["id"]), side)
        elif rnd and rnd["kind"] == "pk" and rnd["game"] in SOLO_GAMES:   # 全員賽：每個人都上，沒設角色的用灰色小人
            for u in db.users(conn):
                add(db.get_user(conn, u["id"]), "S", always=True)
        elif rnd and rnd["kind"] == "pk" and rnd["game"] not in SOLO_GAMES:   # PK：兩位選手
            add(ctx.get("pk_a"), "A")
            add(ctx.get("pk_b"), "B")
    return templates.TemplateResponse(request, "screen.html", ctx)


def _ceremony_ctx(conn) -> dict:
    """大螢幕的抽獎／選禮物畫面。大螢幕本身就是公布的地方，所以拿得到已公布的最新結果。"""
    c = shop.ceremony(conn, spoiler=True)
    people = {u["id"]: {"id": u["id"], "name": u["name"], "team": u["team"], "vars": char_vars(u["avatar"])}
              for u in db.users(conn) if shop.my_gift(conn, u["id"])}
    hand = None            # 交禮物的畫面：誰把幾號交給誰；交換時另外帶最後一位回送的禮物
    last = c["picks"][-1] if c["picks"] else None
    if c["stage"] == "draw" and last and last["open"]:
        giver, back = last["gift_id"], None
        if last["swap_with"]:
            t = c["picks"][last["swap_with"] - 1]
            giver, back = t["user_id"], t["no"]
        hand = {"giver": people[giver], "to": people[last["user_id"]], "no": last["no"], "back": back,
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


@app.get("/admin/screen/state")
def admin_screen_state(request: Request):
    _require_admin(request)
    with db.read() as conn:
        rnd = db.active_round(conn)
        epoch = db.get_epoch(conn)
        mall = [shop.stage(conn) in shop.CEREMONY, shop.is_open(conn)]
    return JSONResponse({"round": rnd["id"] if rnd else None, "ceremony": mall[0], "shop_open": mall[1],
                         "status": rnd["status"] if rnd else None, "epoch": epoch,
                         "progress": hub.game.host_status() if hub.game else ""})


@app.get("/admin/screen/board", response_class=HTMLResponse)
def admin_screen_board(request: Request):
    """大螢幕排行榜的內容（每 5 秒換一次）。"""
    _require_admin(request)
    with db.read() as conn:
        ctx = {"board": db.leaderboard(conn), "min_bet": db.MIN_BET}
    return templates.TemplateResponse(request, "_scrboard.html", ctx)


@app.get("/admin/screen/draw")
def admin_screen_draw(request: Request):
    """PK 抽籤中：大螢幕常常問，抽了就轉輪盤。"""
    _require_admin(request)
    with db.read() as conn:
        rnd = db.active_round(conn)
        d = db.pk_draw(conn, rnd)
        out = {"n": d["n"], "age": d["age"], "fixed": d["fixed"], "a": rnd["player_a"], "b": rnd["player_b"]} if d else {"n": None}
    return JSONResponse(out)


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
def admin_live(request: Request):
    """管理員頁每幾秒抓一次，只更新下注狀況區塊。"""
    _require_admin(request)
    with db.read() as conn:
        rnd = db.active_round(conn)
        ctx = {"round": rnd, **_live_ctx(conn, rnd)}
    return templates.TemplateResponse(request, "_live.html", ctx)


def _board_ctx(conn, data_url="/leaderboard/data", me=None, back=None):
    return {"board": db.leaderboard(conn), "round": db.active_round(conn), "min_bet": db.MIN_BET,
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
                       draw: str = Form("")):
    """draw=1：PK 盤建立後直接抽籤（大螢幕馬上轉輪盤）。"""
    _require_admin(request)
    ok = {"pk": "PK 盤已建立，按「抽籤」抽出兩位選手。", "team": "團體賽已建立，準備好就按「開始」。",
          "solo": "全員賽已建立，請大家先開好頁面（和麥克風），準備好就按「開始」。"}.get(kind, "已建立。")
    try:
        db.create_round(kind, game or None, team_a or None, team_b or None, setting.strip() or None)
    except db.BetError as e:
        return redirect("/admin", str(e), error=True)
    if kind == "pk" and draw:
        with db.read() as conn:
            rnd = db.active_round(conn)
        try:
            db.draw_pk(rnd["id"])
        except db.BetError as e:
            return redirect("/admin", f"PK 盤已建立，但抽籤失敗：{e}", error=True)
        ok = "PK 盤已建立，開始抽籤，看大螢幕！"
    return redirect("/admin", ok)


@app.post("/admin/rounds/{round_id}/draw")
def admin_draw_pk(request: Request, round_id: int, a: str = Form(""), b: str = Form("")):
    return _admin_action(request, db.draw_pk, round_id, a, b,
                         ok="選手登場，看大螢幕！" if a and b else "開始抽籤，看大螢幕！")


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
    """全員賽：跳過目前的等待（例如等出題、等大家模仿、看排行榜），直接進下一步。"""
    _require_admin(request)
    g = hub.game
    if g is None or g.round_id != round_id or not hasattr(g, "skip"):
        return redirect("/admin", "這場比賽不能跳過。", error=True)
    g.skip()
    return redirect("/admin", "已跳到下一步。")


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
        while True:
            hub.handle(user_id, await ws.receive_text())
    except WebSocketDisconnect:
        pass
    finally:
        hub.clients.pop(ws, None)


@app.post("/admin/players")
def admin_add_player(request: Request, name: str = Form(""), team: str = Form("")):
    return _admin_action(request, db.create_user, name, team, ok=f"已新增玩家「{name.strip()}」。")


@app.post("/admin/players/{user_id}/team")
def admin_set_team(request: Request, user_id: int, team: str = Form("")):
    return _admin_action(request, db.set_team, user_id, team,
                         ok=f"已改為{db.TEAMS.get(team, '未分隊')}。")


@app.post("/admin/players/{user_id}/avatar")
def admin_set_avatar(request: Request, user_id: int, avatar: str = Form("")):
    return _admin_action(request, db.set_avatar, user_id, avatar, char_names(),
                         ok=f"角色已改為「{avatar}」。" if avatar else "已取消角色。")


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
def admin_reset_game(request: Request, confirm: str = Form("")):
    _require_admin(request)
    if confirm.strip() != "重新開始":
        return redirect("/admin", "請輸入「重新開始」四個字確認。", error=True)
    path = db.reset_game()
    return redirect("/admin", f"已重新開始，所有人回到 {db.INITIAL_POINTS} 點。舊資料備份在 {os.path.relpath(path, BASE_DIR)}")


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

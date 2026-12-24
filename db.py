"""SQLite 存取層。

點數不另外存欄位，而是推算出來：
  餘額 = 1000
       + 已結算且押對的 amount
       - 已結算且押錯的 amount
       - 開盤中/已關盤（尚未結算）的 amount   ← 下注當下先扣
       + adjustments 的 delta 總和            ← 主賽獎勵、小遊戲得分等
       - purchases 的 price 總和              ← 商場買的線索與抽獎券
  作廢的輪次不計入（等於全額退還）。
"""

import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
INSTANCE_DIR = os.path.join(BASE_DIR, "instance")
DB_PATH = os.environ.get("BET_DB", os.path.join(INSTANCE_DIR, "bets.db"))

INITIAL_POINTS = 1000
MAX_BET = None              # None = 沒有上限，可以 ALL IN（只受餘額限制）
MIN_BET = 10
MAIN_MATCH_PRIZE = 500
TEAM_MATCH_PRIZE = 1000     # 團體賽每一場的勝隊，每位成員自動 +1000（改這裡時，pk/games 的 jump、shake、tug 說明文字也要改）

# 順序即顯示順序
TEAMS = {"red": "Red Team", "yellow": "Yellow Team", "green": "Green Team"}

# 遊戲名稱與說明在 pk/games/ 各檔；延遲轉接，避免啟動時跟遊戲模組互抓。
def _catalog(name):
    from pk.registry import GAME_INFO, PK_GAMES, SOLO_GAMES, TEAM_GAMES
    return {"PK_GAMES": PK_GAMES, "TEAM_GAMES": TEAM_GAMES, "SOLO_GAMES": SOLO_GAMES, "GAME_INFO": GAME_INFO}[name]


def __getattr__(name):
    if name in ("PK_GAMES", "TEAM_GAMES", "SOLO_GAMES", "GAME_INFO"):
        return _catalog(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    token       TEXT NOT NULL UNIQUE,
    team        TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

-- 點數異動：主賽獎勵、小遊戲得分、手動調整。batch 用來把「發給整隊」的多筆歸成一組（可整組撤銷）
CREATE TABLE IF NOT EXISTS adjustments (
    id          INTEGER PRIMARY KEY,
    user_id     INTEGER NOT NULL REFERENCES users(id),
    delta       INTEGER NOT NULL,
    reason      TEXT NOT NULL,
    target      TEXT NOT NULL,
    batch       TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS adjustments_user ON adjustments (user_id);

-- kind: pk = 輪盤抽 2 人 → 下注 → 連打對決 → 自動結算
-- status 流程：
--   （normal 是以前的一般盤，已經拿掉，只有舊資料庫可能還有紀錄）
--   pk:     voting → open → locked → playing → settled
--   任一未結算狀態都可 → void（全額退還）
CREATE TABLE IF NOT EXISTS rounds (
    id          INTEGER PRIMARY KEY,
    title       TEXT NOT NULL,
    option_a    TEXT NOT NULL,
    option_b    TEXT NOT NULL,
    kind        TEXT NOT NULL DEFAULT 'normal' CHECK (kind IN ('normal', 'pk')),
    game        TEXT,
    status      TEXT NOT NULL CHECK (status IN ('voting', 'open', 'locked', 'playing', 'settled', 'void')),
    result      TEXT CHECK (result IN ('A', 'B')),
    player_a    INTEGER,
    player_b    INTEGER,
    score_a     INTEGER,
    score_b     INTEGER,
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    closed_at   TEXT,
    settled_at  TEXT
);

-- 同一時間最多只能有一輪尚未結束
CREATE UNIQUE INDEX IF NOT EXISTS one_active_round
    ON rounds ((1)) WHERE status IN ('voting', 'open', 'locked', 'playing');

-- 舊版 PK 盤的投票（現在改用輪盤抽籤，表留著給舊資料庫）
CREATE TABLE IF NOT EXISTS votes (
    round_id     INTEGER NOT NULL,
    voter_id     INTEGER NOT NULL,
    candidate_id INTEGER NOT NULL,
    PRIMARY KEY (round_id, voter_id)
);

-- epoch：每次「重新開始」換一個新值，讓玩家端的開獎彈窗記錄跟著重置
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
INSERT OR IGNORE INTO meta (key, value) VALUES ('epoch', '0');

-- 娛樂城（玩家自己玩的拉霸、骰寶、猜大小）：每一手一筆。
-- status = open 表示還在進行中（猜大小連猜中），押注已先扣掉；done 時 payout 是拿回的總額（0 = 輸）
CREATE TABLE IF NOT EXISTS casino (
    id          INTEGER PRIMARY KEY,
    user_id     INTEGER NOT NULL REFERENCES users(id),
    game        TEXT NOT NULL,
    bet         INTEGER NOT NULL CHECK (bet > 0),
    payout      INTEGER NOT NULL DEFAULT 0,
    status      TEXT NOT NULL DEFAULT 'done' CHECK (status IN ('open', 'done')),
    state       TEXT NOT NULL DEFAULT '{}',
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS casino_user ON casino (user_id);
CREATE UNIQUE INDEX IF NOT EXISTS casino_one_open ON casino (user_id) WHERE status = 'open';

CREATE TABLE IF NOT EXISTS bets (
    id          INTEGER PRIMARY KEY,
    user_id     INTEGER NOT NULL REFERENCES users(id),
    round_id    INTEGER NOT NULL REFERENCES rounds(id),
    choice      TEXT NOT NULL CHECK (choice IN ('A', 'B')),
    amount      INTEGER NOT NULL CHECK (amount > 0),
    updated_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    UNIQUE (user_id, round_id)
);

-- 商場（見 shop.py）。gifts：每個人準備的交換禮物；no 是對外顯示的隨機編號
CREATE TABLE IF NOT EXISTS gifts (
    user_id     INTEGER PRIMARY KEY REFERENCES users(id),
    no          INTEGER NOT NULL UNIQUE,
    clue1       TEXT NOT NULL,
    clue2       TEXT NOT NULL,
    clue3       TEXT NOT NULL
);

-- 買過的線索與抽獎券；price 是當時付的總價
CREATE TABLE IF NOT EXISTS purchases (
    id          INTEGER PRIMARY KEY,
    user_id     INTEGER NOT NULL REFERENCES users(id),
    kind        TEXT NOT NULL CHECK (kind IN ('clue', 'ticket')),
    gift_id     INTEGER REFERENCES gifts(user_id),
    level       INTEGER,
    qty         INTEGER NOT NULL DEFAULT 1 CHECK (qty > 0),
    price       INTEGER NOT NULL CHECK (price >= 0),
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    UNIQUE (user_id, gift_id, level)
);

-- 抽到的順位與選到的禮物；swap_with = 最後一位跟第幾順位交換
CREATE TABLE IF NOT EXISTS picks (
    pos         INTEGER PRIMARY KEY,
    user_id     INTEGER NOT NULL UNIQUE REFERENCES users(id),
    gift_id     INTEGER UNIQUE REFERENCES gifts(user_id),
    swap_with   INTEGER,
    drawn_at    REAL NOT NULL,
    announced_at REAL                  -- 主持人按下公布的時間，NULL = 還沒公布
);

-- 最後選的禮物（見 finale.py）：編號、原價、標籤（空白分開）；user_id = 誰選走了
CREATE TABLE IF NOT EXISTS prizes (
    no          INTEGER PRIMARY KEY,
    price       INTEGER NOT NULL,
    tags        TEXT NOT NULL,
    user_id     INTEGER UNIQUE REFERENCES users(id)
);

-- 結算時固定下來的名次：pos 是排隊的先後，rank 同分會一樣（同一組，一起選）
CREATE TABLE IF NOT EXISTS finale_ranks (
    user_id     INTEGER PRIMARY KEY REFERENCES users(id),
    pos         INTEGER NOT NULL UNIQUE,
    rank        INTEGER NOT NULL,
    total       INTEGER NOT NULL
);
"""

# avatar：主持人選的角色（picked），沒選就用同名的照片（users() 也一樣）；有沒有那張圖由 app.char_vars 判斷
BALANCE_SQL = f"""
SELECT u.id, u.name, u.token, u.team, COALESCE(u.avatar, u.name) AS avatar, u.avatar AS picked,
       {INITIAL_POINTS} + COALESCE(SUM(CASE
           WHEN r.status = 'settled' AND b.choice = r.result THEN  b.amount
           WHEN r.status = 'settled'                         THEN -b.amount
           WHEN r.status IN ('open', 'locked', 'playing')    THEN -b.amount
           ELSE 0 END), 0)
       + (SELECT COALESCE(SUM(a.delta), 0) FROM adjustments a WHERE a.user_id = u.id)
       + (SELECT COALESCE(SUM(CASE WHEN c.status = 'done' THEN c.payout - c.bet ELSE -c.bet END), 0)
          FROM casino c WHERE c.user_id = u.id)
       - (SELECT COALESCE(SUM(s.price), 0) FROM purchases s WHERE s.user_id = u.id) AS balance,
       COALESCE(SUM(CASE WHEN r.status IN ('open', 'locked', 'playing')
                         THEN b.amount ELSE 0 END), 0)
       + (SELECT COALESCE(SUM(c.bet), 0) FROM casino c
          WHERE c.user_id = u.id AND c.status = 'open') AS pending
FROM users u
LEFT JOIN bets b   ON b.user_id = u.id
LEFT JOIN rounds r ON r.id = b.round_id
"""


class BetError(Exception):
    """給使用者看的錯誤訊息。"""


def connect() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, isolation_level=None, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def init_db() -> None:
    conn = connect()
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(SCHEMA)
    # 舊資料庫的 users 沒有 team 欄位 → 補上（既有資料保留）
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(users)")}
    if "team" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN team TEXT")
    if "avatar" not in cols:             # 主持人幫玩家選的像素角色（static/chars/<名字>.png）
        conn.execute("ALTER TABLE users ADD COLUMN avatar TEXT")
    _migrate_rounds_for_pk(conn)
    round_cols = {r["name"] for r in conn.execute("PRAGMA table_info(rounds)")}
    if "game" not in round_cols:
        conn.execute("ALTER TABLE rounds ADD COLUMN game TEXT")
        conn.execute("UPDATE rounds SET game = 'tap' WHERE kind = 'pk'")
    for col in ("team_a", "team_b"):
        if col not in round_cols:
            conn.execute(f"ALTER TABLE rounds ADD COLUMN {col} TEXT")
    if "setting" not in round_cols:      # 主持人開盤時選的關卡數／遊玩時間（NULL = 遊戲預設）
        conn.execute("ALTER TABLE rounds ADD COLUMN setting INTEGER")
    if "announced_at" not in {r["name"] for r in conn.execute("PRAGMA table_info(picks)")}:
        conn.execute("ALTER TABLE picks ADD COLUMN announced_at REAL")
    # 遊戲拿掉了，卻還有一場沒打完：作廢退款，不然每一頁都會壞，連作廢都按不到
    games = list(_catalog("GAME_INFO"))
    conn.execute(f"""UPDATE rounds SET status = 'void', settled_at = datetime('now', 'localtime')
                     WHERE status IN ('voting', 'open', 'locked', 'playing') AND game NOT IN ({','.join('?' * len(games))})""", games)
    conn.close()


def _migrate_rounds_for_pk(conn) -> None:
    """舊版 rounds 表沒有 PK 欄位、status 也不允許 voting/playing → 重建表格（既有資料保留）。"""
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'rounds'").fetchone()[0]
    if "'voting'" in sql:
        return
    old_cols = "id, title, option_a, option_b, status, result, created_at, closed_at, settled_at"
    new_table = SCHEMA.split("CREATE TABLE IF NOT EXISTS rounds", 1)[1].split(";", 1)[0]
    conn.execute("PRAGMA foreign_keys = OFF")  # 重建期間 bets 的外鍵暫時不檢查
    conn.executescript(f"""
        BEGIN IMMEDIATE;
        CREATE TABLE rounds_new {new_table};
        INSERT INTO rounds_new ({old_cols}) SELECT {old_cols} FROM rounds;
        DROP TABLE rounds;
        ALTER TABLE rounds_new RENAME TO rounds;
        CREATE UNIQUE INDEX one_active_round
            ON rounds ((1)) WHERE status IN ('voting', 'open', 'locked', 'playing');
        COMMIT;
    """)
    conn.execute("PRAGMA foreign_keys = ON")


@contextmanager
def read():
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def write():
    """BEGIN IMMEDIATE：取得寫入鎖，避免「關盤」與「下注」同時發生時的競態。"""
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


# ---------- 查詢 ----------

def get_user_by_token(conn, token: str):
    return conn.execute(BALANCE_SQL + " WHERE u.token = ? GROUP BY u.id", (token,)).fetchone()


def get_user(conn, user_id: int):
    return conn.execute(BALANCE_SQL + " WHERE u.id = ? GROUP BY u.id", (user_id,)).fetchone()


def leaderboard(conn):
    """依總點數（餘額＋押注中）排序；同分並列、下一名次跳號（1, 1, 3）。"""
    rows = conn.execute(
        BALANCE_SQL + " GROUP BY u.id ORDER BY balance + pending DESC, u.name"
    ).fetchall()
    board, prev_total, rank = [], None, 0
    for i, r in enumerate(rows, start=1):
        total = r["balance"] + r["pending"]
        if total != prev_total:
            rank, prev_total = i, total
        board.append({**dict(r), "total": total, "rank": rank})
    return board


def team_board(board) -> list[dict]:
    """隊伍排名：比每人平均點數，人數不同也公平。board 是 leaderboard() 的結果。"""
    out = []
    for key in TEAMS:
        totals = [u["total"] for u in board if u["team"] == key]
        if totals:
            out.append({"team": key, "size": len(totals), "avg": round(sum(totals) / len(totals))})
    out.sort(key=lambda t: -t["avg"])
    for t in out:
        t["rank"] = 1 + sum(o["avg"] > t["avg"] for o in out)
    return out


ACTIVE = ("voting", "open", "locked", "playing")


def active_round(conn):
    return conn.execute(
        "SELECT * FROM rounds WHERE status IN ('voting', 'open', 'locked', 'playing')"
    ).fetchone()


# PK 盤選選手：status 沿用 'voting'（舊資料庫的欄位限制），意思是「還在選兩位」。
# 1P、2P 各選各的，定了就寫進 player_a／player_b；選到一半的（點了還沒確認、正在抽哪一邊）放在 meta 的 pk_pick。
SIDES = {"a": "1P", "b": "2P"}
PK_DRAW = 3            # 按「抽」到公布的秒數，要比大螢幕輪轉停下（_pkdraw.html 的 DRAW）長一點


def pk_pick(conn, rnd, screen: bool = False) -> dict | None:
    """兩位選手選到哪裡：a／b = 已經定的人，try_a／try_b = 點了一下還沒確認的人，spin = 正在抽哪一邊（"ab" = 兩邊一起），
    age = 抽了幾秒。按「抽」的當下就決定好了，大螢幕停下來之前只有 screen 拿得到（win = {哪一邊: 誰}）。"""
    if rnd is None or rnd["status"] != "voting":
        return None
    row = conn.execute("SELECT value FROM meta WHERE key = 'pk_pick'").fetchone()
    s, ids, now = json.loads(row["value"]) if row else {}, {u["id"] for u in users(conn)}, time.time()
    out = {k: v if v in ids else None for k, v in      # 選到一半被刪掉的人不算
           {"a": rnd["player_a"], "b": rnd["player_b"], "try_a": s.get("try_a"), "try_b": s.get("try_b")}.items()}
    age = max(0.0, now - s.get("at", 0))
    if not s.get("spin") or age >= PK_DRAW:
        return {**out, "spin": None}
    win = {k: out[k] for k in s["spin"]}
    out.update(dict.fromkeys(win), spin=s["spin"], age=age)
    return {**out, "win": win} if screen else out


def get_round(conn, round_id: int):
    return conn.execute("SELECT * FROM rounds WHERE id = ?", (round_id,)).fetchone()


def get_bet(conn, user_id: int, round_id: int):
    return conn.execute(
        "SELECT * FROM bets WHERE user_id = ? AND round_id = ?", (user_id, round_id)
    ).fetchone()


def user_history(conn, user_id: int):
    """已結算的下注 + 點數異動，新的在前。key 用來判斷玩家看過哪些結果（開獎彈窗）。"""
    return conn.execute(
        """SELECT * FROM (
             SELECT 'bet' AS kind, 'r' || r.id AS key, r.id, r.settled_at AS at,
                    r.title, r.option_a, r.option_b, r.status, r.result,
                    b.choice, b.amount, NULL AS delta
             FROM bets b JOIN rounds r ON r.id = b.round_id
             WHERE b.user_id = ? AND r.status IN ('settled', 'void')
             UNION ALL
             SELECT 'award', 'a' || a.id, a.id, a.created_at,
                    a.reason, NULL, NULL, NULL, NULL, NULL, NULL, a.delta
             FROM adjustments a WHERE a.user_id = ?
           ) ORDER BY at DESC, key DESC""",
        (user_id, user_id),
    ).fetchall()


def adjustments_version(conn, user_id: int) -> str:
    """玩家頁輪詢用：點數異動有增減時這個值會變。"""
    r = conn.execute("SELECT COUNT(*) AS n, COALESCE(MAX(id), 0) AS m FROM adjustments WHERE user_id = ?",
                     (user_id,)).fetchone()
    return f"{r['n']}:{r['m']}"


def recent_awards(conn, limit: int = 30):
    return conn.execute(
        """SELECT batch, target, reason, delta, COUNT(*) AS n, MIN(created_at) AS at
           FROM adjustments GROUP BY batch ORDER BY MIN(id) DESC LIMIT ?""",
        (limit,),
    ).fetchall()


def team_counts(conn) -> dict:
    rows = conn.execute("SELECT team, COUNT(*) AS n FROM users WHERE team IS NOT NULL GROUP BY team")
    return {r["team"]: r["n"] for r in rows}


def round_bets(conn, round_id: int):
    """該輪所有玩家（含沒下注的）及其下注。"""
    return conn.execute(
        """SELECT u.id AS user_id, u.name, u.team, b.choice, b.amount, b.updated_at
           FROM users u
           LEFT JOIN bets b ON b.user_id = u.id AND b.round_id = ?
           ORDER BY b.choice IS NULL, b.choice, b.amount DESC, u.name""",
        (round_id,),
    ).fetchall()


def past_rounds(conn):
    return conn.execute(
        """SELECT r.*,
                  COALESCE(SUM(CASE WHEN b.choice = 'A' THEN b.amount END), 0) AS total_a,
                  COALESCE(SUM(CASE WHEN b.choice = 'B' THEN b.amount END), 0) AS total_b,
                  COUNT(b.id) AS bet_count
           FROM rounds r LEFT JOIN bets b ON b.round_id = r.id
           WHERE r.status IN ('settled', 'void')
           GROUP BY r.id ORDER BY r.id DESC"""
    ).fetchall()


def users(conn):
    return conn.execute("SELECT id, name, team, COALESCE(avatar, name) AS avatar FROM users ORDER BY id").fetchall()


# ---------- 玩家動作 ----------

def place_bet(user_id: int, choice: str | None, amount: int) -> str:
    with write() as conn:
        rnd = active_round(conn)
        if rnd is None or rnd["status"] != "open":
            raise BetError("目前沒有開盤中的輪次，無法下注。")

        # PK 盤：被選中的兩人只能押自己；團體賽：兩隊隊員只能押自己的隊
        if rnd["kind"] == "pk":
            own = my_side(conn, rnd, user_id)
            if own and choice != own:
                raise BetError("你的隊伍正在比賽，只能押自己的隊。" if rnd["game"] in _catalog("TEAM_GAMES")
                               else "你是 PK 選手，只能押自己。")

        user = get_user(conn, user_id)
        existing = get_bet(conn, user_id, rnd["id"])
        # 餘額已扣掉本輪舊注，所以可用額度要加回來
        available = user["balance"] + (existing["amount"] if existing else 0)
        limit = available if MAX_BET is None else min(MAX_BET, available)

        if amount < MIN_BET:
            raise BetError(f"最少要押 {MIN_BET} 點。")
        if amount > limit:
            raise BetError(f"最多只能押 {limit} 點。")

        if choice not in ("A", "B"):
            raise BetError("請選擇 A 或 B。")

        conn.execute(
            """INSERT INTO bets (user_id, round_id, choice, amount) VALUES (?, ?, ?, ?)
               ON CONFLICT (user_id, round_id) DO UPDATE SET
                   choice = excluded.choice, amount = excluded.amount,
                   updated_at = datetime('now', 'localtime')""",
            (user_id, rnd["id"], choice, amount),
        )
        label = rnd["option_a"] if choice == "A" else rnd["option_b"]
        return f"{'已修改' if existing else '已下注'}：{label} {amount} 點。"


def my_side(conn, rnd, user_id: int | None) -> str | None:
    """這位玩家在這一輪是 A 方、B 方，還是旁觀（None）。"""
    if rnd is None or rnd["kind"] != "pk" or rnd["status"] == "voting" or user_id is None:      # 還在選：手機不能先知道
        return None
    if rnd["game"] in _catalog("SOLO_GAMES"):          # 全員賽：每個玩家都是參賽者
        return "S" if conn.execute("SELECT 1 FROM users WHERE id = ?", (user_id,)).fetchone() else None
    if rnd["game"] in _catalog("TEAM_GAMES"):
        row = conn.execute("SELECT team FROM users WHERE id = ?", (user_id,)).fetchone()
        team = row["team"] if row else None
        return {rnd["team_a"]: "A", rnd["team_b"]: "B"}.get(team) if team else None
    return {rnd["player_a"]: "A", rnd["player_b"]: "B"}.get(user_id)


def team_members(conn, team: str):
    return conn.execute("SELECT id, name FROM users WHERE team = ? ORDER BY id", (team,)).fetchall()


# ---------- 管理員動作 ----------

def _game_setting(game: str, value) -> tuple[int | None, str]:
    """檢查主持人填的關卡數／時間，回傳（要存的值, 盤名後綴）。沒填就用遊戲預設。"""
    from pk.registry import SPEC_BY_KEY
    spec = SPEC_BY_KEY.get(game)
    st = getattr(spec, "SETTING", None)
    if not st:
        return None, ""
    if value in (None, ""):
        value = st["default"]
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise BetError(f"{st['label']}必須是整數。")
    if not st["min"] <= value <= st["max"]:
        raise BetError(f"{st['label']}要介於 {st['min']} 到 {st['max']}。")
    return value, " · " + spec.setting_text(value)


def create_round(kind: str, game: str | None = None, team_a: str | None = None, team_b: str | None = None,
                 setting=None) -> None:
    pk_games, team_games, solo_games = _catalog("PK_GAMES"), _catalog("TEAM_GAMES"), _catalog("SOLO_GAMES")
    if kind == "solo":
        game = game or next(iter(solo_games), None)
        if game not in solo_games:
            raise BetError("請選擇全員賽遊戲。")
        with read() as conn:
            if len(users(conn)) < 2:
                raise BetError("至少要有 2 位玩家才能玩全員賽。")
        setting, suffix = _game_setting(game, setting)
        title = solo_games[game][0] + suffix
        option_a = option_b = "全員"
        team_a = team_b = None
        kind, status = "pk", "locked"   # 全員賽不抽籤、不下注，直接等主持人開始
    elif kind == "team":
        game = game or next(iter(team_games), None)
        if game not in team_games:
            raise BetError("請選擇團體賽遊戲。")
        if team_a not in TEAMS or team_b not in TEAMS or team_a == team_b:
            raise BetError("請選兩支不同的隊伍。")
        with read() as conn:
            for t in (team_a, team_b):
                if not team_members(conn, t):
                    raise BetError(f"{TEAMS[t]} 沒有任何隊員。")
        option_a, option_b = TEAMS[team_a], TEAMS[team_b]
        setting, suffix = _game_setting(game, setting)
        title = f"{team_games[game][0]}：{option_a} vs {option_b}{suffix}"
        kind, status = "pk", "locked"   # 團體賽不抽籤、不下注，直接等主持人開始
    elif kind == "pk":
        team_a = team_b = None
        if game not in pk_games:
            raise BetError("請選擇 PK 遊戲。")
        setting, suffix = _game_setting(game, setting)
        title = pk_games[game][0] + suffix     # 題目就是遊戲名稱（加上本場的關卡數／時間）
        option_a = option_b = ""       # 抽籤後才會填入兩位選手的名字
        with read() as conn:
            if len(users(conn)) < 2:
                raise BetError("至少要有 2 位玩家才能 PK。")
        status = "voting"
    else:
        raise BetError("盤的種類不正確。")
    import finale
    with write() as conn:
        finale.check_open(conn)
        if active_round(conn):
            raise BetError("目前還有未結算的輪次，請先結算或作廢。")
        conn.execute("DELETE FROM meta WHERE key = 'pk_pick'")
        conn.execute(
            """INSERT INTO rounds (title, option_a, option_b, kind, game, status, team_a, team_b, setting)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (title, option_a, option_b, kind, game, status, team_a, team_b, setting),
        )


def pick_pk(round_id: int, side: str, do: str, user_id: int = 0) -> None:
    """後台決定一邊的選手。do：try 點名字（大螢幕先預覽）、set 同一個人再點一次、spin 抽（side = "ab" 兩邊一起抽）、clear 換人。
    兩個後台同時按、連點兩下：一樣的動作做第二次不會怎樣。"""
    if side not in SIDES and (side, do) != ("ab", "spin") or do not in ("try", "set", "spin", "clear"):
        raise BetError("不知道要做什麼，請重新整理。")
    with write() as conn:
        s = pk_pick(conn, get_round(conn, round_id))
        if s is None:
            raise BetError("這一輪已經不是在選選手了。")
        by_id, other = {u["id"]: u for u in users(conn)}, "b" if side == "a" else "a"
        put, state = {}, {}                    # put = 這次定下來的人：{哪一邊: 誰}
        if s["spin"]:
            if do == "spin" and side == s["spin"]:
                return
            raise BetError("還在抽，等大螢幕停下來。")
        elif do == "clear":
            put, state = {side: None}, {k: s[k] for k in ("try_a", "try_b")}
        elif taken := next((k for k in side if s[k]), None):
            if do == "set" and s[side] == user_id:
                return
            raise BetError(f"{SIDES[taken]} 已經是 {by_id[s[taken]]['name']}，要換先按「換人」。")
        elif do == "spin":
            pool = [u for u in by_id.values() if u["id"] not in (s["a"], s["b"])]
            if len(pool) < len(side):
                raise BetError("人不夠，沒辦法抽。")
            put, state = dict(zip(side, secrets.SystemRandom().sample(pool, len(side)))), {"spin": side, "at": time.time()}
        else:
            if user_id not in by_id:
                raise BetError("找不到這位玩家。")
            if user_id == s[other]:
                raise BetError(f"{by_id[user_id]['name']} 已經是 {SIDES[other]} 了。")
            state = {f"try_{other}": s[f"try_{other}"]} if s[f"try_{other}"] != user_id else {}      # 同一個人不能兩邊都預覽
            if do == "try":
                state[f"try_{side}"] = user_id
            else:
                put = {side: by_id[user_id]}
        for k, who in put.items():
            conn.execute(f"UPDATE rounds SET player_{k} = ?, option_{k} = ? WHERE id = ?",
                         (who["id"] if who else None, who["name"] if who else "", round_id))
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('pk_pick', ?)", (json.dumps(state),))


def open_pk(round_id: int) -> None:
    """兩位選手都定了，開放下注。"""
    with write() as conn:
        s = pk_pick(conn, get_round(conn, round_id))
        if not (s and s["a"] and s["b"]):
            raise BetError("兩位選手都定了才能開放下注。")
        conn.execute("UPDATE rounds SET status = 'open' WHERE id = ?", (round_id,))


def start_pk(round_id: int):
    """已關盤的 PK 盤 → 比賽中。回傳該輪資料。"""
    with write() as conn:
        rnd = get_round(conn, round_id)
        if rnd is None or rnd["kind"] != "pk" or rnd["status"] != "locked":
            raise BetError("必須是已關盤的 PK 盤才能開始。")
        if rnd["game"] == "live":
            raise BetError("現場對決請直接按「A 贏 / B 贏」結算。")
        conn.execute("UPDATE rounds SET status = 'playing' WHERE id = ?", (round_id,))
        return get_round(conn, round_id)


def finish_pk(round_id: int, score_a: int, score_b: int, result: str | None) -> str | None:
    """依遊戲判定自動結算；result 為 None（平手）則作廢退還。回傳實際結果。
    團體賽：勝隊每位成員自動 +TEAM_MATCH_PRIZE（記在發放紀錄，可撤銷）。"""
    with write() as conn:
        rnd = get_round(conn, round_id)
        if rnd is None or rnd["status"] != "playing":
            return None  # 期間被作廢了
        conn.execute(
            """UPDATE rounds SET status = ?, result = ?, score_a = ?, score_b = ?,
                                 settled_at = datetime('now', 'localtime') WHERE id = ?""",
            ("settled" if result else "void", result, score_a, score_b, round_id),
        )
        team_games = _catalog("TEAM_GAMES")
        if result and rnd["game"] in team_games:
            team = rnd["team_a"] if result == "A" else rnd["team_b"]
            members = team_members(conn, team)
            reason = f"{team_games[rnd['game']][0]}勝利（{TEAMS[team]}）"
            batch = secrets.token_hex(6)
            conn.executemany(
                "INSERT INTO adjustments (user_id, delta, reason, target, batch) VALUES (?, ?, ?, ?, ?)",
                [(m["id"], TEAM_MATCH_PRIZE, reason, TEAMS[team], batch) for m in members],
            )
    return result


def finish_solo(round_id: int, awards: list[tuple[int, int, str]]) -> bool:
    """全員賽結束：標記結算並依名次發點數。期間被作廢就不發，回傳 False。"""
    with write() as conn:
        rnd = get_round(conn, round_id)
        if rnd is None or rnd["status"] != "playing":
            return False
        conn.execute("UPDATE rounds SET status = 'settled', settled_at = datetime('now', 'localtime') WHERE id = ?",
                     (round_id,))
        if awards:
            batch = secrets.token_hex(6)
            conn.executemany(
                "INSERT INTO adjustments (user_id, delta, reason, target, batch) VALUES (?, ?, ?, ?, ?)",
                [(uid, delta, reason, "全員賽", batch) for uid, delta, reason in awards],
            )
    return True


def _transition(round_id: int, frm: tuple[str, ...], sql: str, params: tuple, err: str):
    with write() as conn:
        rnd = get_round(conn, round_id)
        if rnd is None or rnd["status"] not in frm:
            raise BetError(err)
        conn.execute(sql, params)


def lock_round(round_id: int) -> None:
    _transition(round_id, ("open",),
                "UPDATE rounds SET status = 'locked', closed_at = datetime('now', 'localtime') WHERE id = ?",
                (round_id,), "這一輪不是開盤中，無法關盤。")


def reopen_round(round_id: int) -> None:
    with read() as conn:
        rnd = get_round(conn, round_id)
    if rnd is not None and (rnd["game"] in _catalog("TEAM_GAMES") or rnd["game"] in _catalog("SOLO_GAMES")):
        raise BetError("團體賽、全員賽不開放下注。")
    _transition(round_id, ("locked",),
                "UPDATE rounds SET status = 'open', closed_at = NULL WHERE id = ?",
                (round_id,), "這一輪不是已關盤狀態，無法重新開盤。")


def settle_round(round_id: int, result: str) -> None:
    if result not in ("A", "B"):
        raise BetError("結果必須是 A 或 B。")
    with read() as conn:
        rnd = get_round(conn, round_id)
    if rnd is not None and rnd["kind"] == "pk" and rnd["game"] != "live":
        raise BetError("PK 盤會依比賽結果自動結算。")
    _transition(round_id, ("locked",),
                "UPDATE rounds SET status = 'settled', result = ?, settled_at = datetime('now', 'localtime') WHERE id = ?",
                (result, round_id), "必須先關盤才能結算。")


def void_round(round_id: int) -> None:
    _transition(round_id, ACTIVE,
                "UPDATE rounds SET status = 'void', settled_at = datetime('now', 'localtime') WHERE id = ?",
                (round_id,), "只有未結算的輪次可以作廢。")


def _check_team(team: str | None) -> str | None:
    team = team or None
    if team is not None and team not in TEAMS:
        raise BetError("隊伍不正確。")
    return team


def create_user(name: str, team: str | None = None) -> None:
    name = name.strip()
    if not name:
        raise BetError("請輸入名字。")
    team = _check_team(team)
    with write() as conn:
        if conn.execute("SELECT 1 FROM users WHERE name = ?", (name,)).fetchone():
            raise BetError(f"「{name}」已經存在。")
        conn.execute("INSERT INTO users (name, token, team) VALUES (?, ?, ?)",
                     (name, secrets.token_urlsafe(16), team))


def set_team(user_id: int, team: str | None) -> None:
    team = _check_team(team)
    with write() as conn:
        conn.execute("UPDATE users SET team = ? WHERE id = ?", (team, user_id))


def set_avatar(user_id: int, avatar: str | None, choices) -> None:
    avatar = (avatar or "").strip() or None
    if avatar is not None and avatar not in choices:
        raise BetError("沒有這個角色。")
    with write() as conn:
        conn.execute("UPDATE users SET avatar = ? WHERE id = ?", (avatar, user_id))


def award(target: str, amount: int, reason: str) -> str:
    """發點數，沒寫原因就記「加點」或「扣點」。target = 'team:<red|yellow|green>' 或 'user:<id>'；amount 可為負數（扣點）。"""
    if amount == 0:
        raise BetError("點數不能是 0。")
    reason = reason.strip() or ("加點" if amount > 0 else "扣點")
    kind, _, value = target.partition(":")
    with write() as conn:
        if kind == "team" and value in TEAMS:
            members = conn.execute("SELECT id FROM users WHERE team = ?", (value,)).fetchall()
            label = TEAMS[value]
        elif kind == "user" and value.isdigit():
            members = conn.execute("SELECT id, name FROM users WHERE id = ?", (int(value),)).fetchall()
            label = members[0]["name"] if members else ""
        else:
            raise BetError("請選擇發放對象。")
        if not members:
            raise BetError(f"{label or '對象'}沒有任何玩家。")
        batch = secrets.token_hex(6)
        conn.executemany(
            "INSERT INTO adjustments (user_id, delta, reason, target, batch) VALUES (?, ?, ?, ?, ?)",
            [(m["id"], amount, reason, label, batch) for m in members],
        )
    sign = "+" if amount > 0 else ""
    return f"已發放：{label}（{len(members)} 人）各 {sign}{amount} 點，原因：{reason}。"


def undo_award(batch: str) -> None:
    with write() as conn:
        if conn.execute("DELETE FROM adjustments WHERE batch = ?", (batch,)).rowcount == 0:
            raise BetError("找不到這筆發放紀錄。")


def get_epoch(conn) -> str:
    row = conn.execute("SELECT value FROM meta WHERE key = 'epoch'").fetchone()
    return row["value"] if row else "0"


def danmaku_on(conn) -> bool:
    """彈幕開關（後台控制），預設開。"""
    row = conn.execute("SELECT value FROM meta WHERE key = 'danmaku'").fetchone()
    return row is None or row["value"] == "1"


def bgm_volume(conn) -> int:
    """大螢幕背景音樂的音量 0～100（後台控制），0 = 關掉。"""
    row = conn.execute("SELECT value FROM meta WHERE key = 'bgm'").fetchone()
    return int(row["value"]) if row else 50


def set_bgm_volume(value: int) -> None:
    with write() as conn:
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('bgm', ?)", (str(value),))


def set_danmaku(value: bool) -> None:
    with write() as conn:
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('danmaku', ?)", (str(int(value)),))


def opening_on(conn) -> bool:
    """開場畫面：還沒按過 GAME START。重新開始後會再出現；直接開盤也算開始了。"""
    return conn.execute("SELECT 1 FROM meta WHERE key = 'started'").fetchone() is None


def intro_on(conn) -> bool:
    """遊戲介紹頁：按了 GAME START 之後，到主持人按「介紹完了」或開第一場為止。"""
    return conn.execute("SELECT 1 FROM meta WHERE key = 'started' AND value = 'intro'").fetchone() is not None


def set_opening(value: int) -> None:
    """1 = 開場畫面，0 = 按下 GAME START、進遊戲介紹，2 = 介紹完了。"""
    with write() as conn:
        if value == 1:
            conn.execute("DELETE FROM meta WHERE key = 'started'")
        else:
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('started', ?)", ('1' if value else 'intro',))


KEEP_BACKUPS = 5


def backup(tag: str) -> str:
    """把目前的資料庫完整複製到 instance/backups/，回傳備份檔路徑。"""
    from datetime import datetime
    folder = os.path.join(os.path.dirname(DB_PATH), "backups")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"bets-{datetime.now():%Y%m%d-%H%M%S}-{tag}.db")
    src, dst = connect(), sqlite3.connect(path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    # 只留最新的 KEEP_BACKUPS 份，舊的刪掉，不會越積越多
    old = sorted((f for f in os.listdir(folder) if f.startswith("bets-") and f.endswith(".db")), reverse=True)
    for f in old[KEEP_BACKUPS:]:
        for ext in ("", "-wal", "-shm"):
            try:
                os.remove(os.path.join(folder, f + ext))
            except OSError:
                pass
    return path


def reset_game() -> str:
    """清空所有輪次、下注、點數異動、最後的結算（所有人回到初始點數），保留玩家、隊伍、連結與禮物清單。"""
    import finale
    import shop
    path = backup("before-reset")
    with write() as conn:
        shop.reset(conn)
        finale.reset(conn)
        conn.execute("DELETE FROM adjustments")
        conn.execute("DELETE FROM casino")
        conn.execute("DELETE FROM votes")
        conn.execute("DELETE FROM bets")
        conn.execute("DELETE FROM rounds")
        conn.execute("DELETE FROM meta WHERE key IN ('clips_played', 'started')")          # 聽廣告猜句子的題目重新從頭出；回到開場畫面
        conn.execute("UPDATE meta SET value = ? WHERE key = 'epoch'", (secrets.token_hex(4),))
    return path


def delete_user(user_id: int) -> str:
    """刪除玩家與其所有下注（每人點數獨立計算，不影響其他玩家）。回傳玩家名字。"""
    with read() as conn:
        user = conn.execute("SELECT name FROM users WHERE id = ?", (user_id,)).fetchone()
        drawing = conn.execute("SELECT 1 FROM picks").fetchone()
    if user is None:
        raise BetError("找不到這位玩家。")
    if drawing:
        raise BetError("已經開始抽禮物，不能刪除玩家。")
    backup("before-delete")
    import finale
    with write() as conn:
        if finale.stage(conn):
            raise BetError("最後得分已經結算，要先取消結算才能刪除玩家。")
        # 別人買過他的線索也一起刪掉，等於自動退費
        conn.execute("DELETE FROM purchases WHERE user_id = ? OR gift_id = ?", (user_id, user_id))
        conn.execute("DELETE FROM gifts WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM adjustments WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM casino WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM votes WHERE voter_id = ? OR candidate_id = ?", (user_id, user_id))
        conn.execute("DELETE FROM bets WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
    return user["name"]


def reset_token(user_id: int) -> None:
    with write() as conn:
        conn.execute("UPDATE users SET token = ? WHERE id = ?",
                     (secrets.token_urlsafe(16), user_id))


if __name__ == "__main__":          # python3 db.py：選 PK 選手的小檢查（用暫時的資料庫）
    import tempfile
    from collections import Counter
    DB_PATH = os.path.join(tempfile.mkdtemp(), "t.db")
    clock = [1000.0]
    time.time = lambda: clock[0]

    def state(screen=False):
        with read() as c:
            return pk_pick(c, active_round(c), screen)

    def fails(fn, *args):
        try:
            fn(*args)
        except BetError:
            return True

    init_db()
    for n in ("甲", "乙", "丙"):
        create_user(n)
    create_round("pk", "tap")
    pick_pk(1, "a", "try", 1); pick_pk(1, "a", "try", 1)
    assert state()["try_a"] == 1 and not state()["a"] and fails(open_pk, 1)
    pick_pk(1, "b", "try", 1)
    assert state()["try_a"] is None and state()["try_b"] == 1
    pick_pk(1, "a", "set", 1); pick_pk(1, "a", "set", 1)
    assert state()["a"] == 1 and state()["try_b"] is None
    assert fails(pick_pk, 1, "a", "set", 2) and fails(pick_pk, 1, "b", "try", 1) and fails(pick_pk, 1, "b", "try", 9)
    pick_pk(1, "b", "spin"); win = state(True)["win"]["b"]; pick_pk(1, "b", "spin")      # 連點兩下「抽」只抽一次
    assert state()["spin"] == "b" and fails(pick_pk, 1, "a", "clear") and fails(pick_pk, 1, "a", "spin") and fails(pick_pk, 1, "ab", "spin")
    assert win in (2, 3) and state(True)["win"] == {"b": win} and state()["b"] is None and "win" not in state() and fails(open_pk, 1)
    with read() as c:
        assert my_side(c, active_round(c), win) is None
    clock[0] += PK_DRAW
    assert state()["b"] == win and state()["spin"] is None and fails(pick_pk, 1, "ab", "spin")
    got = Counter()
    for _ in range(600):
        pick_pk(1, "b", "clear"); pick_pk(1, "b", "spin"); clock[0] += PK_DRAW
        got[state()["b"]] += 1
    assert set(got) == {2, 3} and min(got.values()) > 220, got
    both = Counter()
    for _ in range(900):                                                           # 兩邊一起抽：不會同一個人，六種組合都會出現
        pick_pk(1, "a", "clear"); pick_pk(1, "b", "clear"); pick_pk(1, "ab", "spin")
        assert state()["a"] is state()["b"] is None and fails(open_pk, 1)
        clock[0] += PK_DRAW
        both[state()["a"], state()["b"]] += 1
    assert len(both) == 6 and all(a != b for a, b in both) and min(both.values()) > 90, both
    pick_pk(1, "a", "clear"); pick_pk(1, "b", "clear"); pick_pk(1, "a", "set", 1); pick_pk(1, "b", "set", 2)
    open_pk(1)
    with read() as c:
        r = active_round(c)
        assert (r["status"], r["player_a"], r["option_a"]) == ("open", 1, "甲") and (r["player_b"], r["option_b"]) == (2, "乙")
        assert my_side(c, r, 1) == "A" and pk_pick(c, r) is None
    void_round(1); create_round("pk", "tap"); pick_pk(2, "a", "spin"); void_round(2); create_round("pk", "tap")      # 抽到一半作廢，下一場從頭選
    assert state()["spin"] is None and fails(pick_pk, 2, "a", "spin")
    print("選手怎麼選：正常", dict(got))

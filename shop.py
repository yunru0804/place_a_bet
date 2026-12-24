"""商場：交換禮物的線索券與抽獎券，以及之後的抽順序、選禮物。

流程（meta.shop_stage）：
  shop   → 大家填線索；主持人開店後可以買線索、抽獎券
  draw   → 一位一位來：抽出一位 → 他用手機選編號（選完馬上公布）→ 禮物主人現場交給他 → 抽下一位
           （抽獎券停售；線索還能買，主持人可以關掉）
  reveal → 全部公布完，大螢幕顯示「誰送給誰」總表
  end    → 儀式結束，大螢幕回到排行榜
最後一位如果只剩自己的禮物，就指定前面一位交換。

禮物以「準備的人的 user_id」識別，對外只顯示編號（gifts.no）。
花掉的點數不另外存，餘額由 db.BALANCE_SQL 扣掉 purchases.price 總和。
"""

import random
import time

import db
from db import BetError

_rng = random.SystemRandom()

MALL_OPEN = False           # False = 收起來：順序改看最後得分，由主持人在 /admin/finale 選（finale.py）。舊規則留著，改成 True 就回來
DEFAULT_PRICES = {"clue1": 200, "clue2": 300, "clue3": 500, "ticket": 500}
FREE_TICKETS = 1            # 每位參加者送的抽獎券
MAX_TICKETS_PER_BUY = 100_000   # 只是防呆的上限，實際上受籌碼限制
CLUE_MAX_LEN = 80
DRAW_SECONDS = 14           # 大螢幕開獎演出的長度（templates/_drawshow.html 的時間表）；這段時間手機和後台先不公布結果
HANDOVER_SECONDS = 19       # 大螢幕「交禮物」演出的長度（同一個檔案）；播完才公布到手機
CEREMONY = ("draw", "reveal")


# ---------- 設定 ----------

def _meta(conn, key: str, default: str) -> str:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def _set_meta(conn, key: str, value) -> None:
    conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) "
                 "ON CONFLICT (key) DO UPDATE SET value = excluded.value", (key, str(value)))


def stage(conn) -> str:
    return _meta(conn, "shop_stage", "shop") if MALL_OPEN else "shop"


def is_open(conn) -> bool:
    return MALL_OPEN and _meta(conn, "shop_open", "0") == "1"


def prices(conn) -> dict:
    return {k: int(_meta(conn, "price_" + k, str(v))) for k, v in DEFAULT_PRICES.items()}


def sells(conn) -> dict:
    """現在買得到什麼。"""
    st, op = stage(conn), is_open(conn)
    return {"clue": op and st in ("shop", "draw"), "ticket": op and st == "shop"}


# ---------- 查詢 ----------

def my_gift(conn, user_id: int):
    return conn.execute("SELECT * FROM gifts WHERE user_id = ?", (user_id,)).fetchone()


def gift_editable(conn, user_id: int) -> bool:
    """還沒填：抽順序前都能填。填過：店沒開、也還沒有人買過，才能改。"""
    if stage(conn) != "shop":
        return False
    if my_gift(conn, user_id) is None:
        return True
    sold = conn.execute("SELECT 1 FROM purchases WHERE gift_id = ?", (user_id,)).fetchone()
    return not is_open(conn) and sold is None


def tickets(conn, user_id: int) -> int:
    """手上的抽獎券張數（含送的）。"""
    n = conn.execute("SELECT COALESCE(SUM(qty), 0) AS n FROM purchases WHERE user_id = ? AND kind = 'ticket'",
                     (user_id,)).fetchone()["n"]
    return FREE_TICKETS + n


def gifts_for(conn, user_id: int) -> list[dict]:
    """這位玩家看到的禮物清單：只帶買過的線索內容，沒買的一律不送到手機上。"""
    owned = {(r["gift_id"], r["level"]) for r in conn.execute(
        "SELECT gift_id, level FROM purchases WHERE user_id = ? AND kind = 'clue'", (user_id,))}
    taken = {r["gift_id"]: r for r in ceremony(conn, viewer=user_id)["picks"] if r["gift_id"]}
    out = []
    for g in conn.execute("SELECT * FROM gifts ORDER BY no"):
        clues = [g[f"clue{lv}"] if (g["user_id"], lv) in owned else None for lv in (1, 2, 3)]
        n = sum(c is not None for c in clues)
        t = taken.get(g["user_id"])
        out.append({"no": g["no"], "mine": g["user_id"] == user_id, "clues": clues, "count": n,
                    "next": n + 1 if n < 3 else None, "taken_by": t["name"] if t else None})
    return out


def _picks(conn):
    return conn.execute(
        """SELECT p.*, u.name, u.team, u.avatar, g.no, o.name AS owner
           FROM picks p JOIN users u ON u.id = p.user_id
           LEFT JOIN gifts g ON g.user_id = p.gift_id
           LEFT JOIN users o ON o.id = p.gift_id
           ORDER BY p.pos""").fetchall()


def ceremony(conn, spoiler: bool = False, viewer: int | None = None) -> dict:
    """抽順序與選禮物的進度。

    phase：idle 等主持人抽下一位／spin 大螢幕開獎中／choose 等他選／chosen 選好了等公布／
           handover 剛公布／done 全部公布完。
    spoiler=False（手機、後台）時，動畫還在播的結果先不給；還沒公布的選擇只有本人（viewer）看得到。"""
    picks = [dict(p) for p in _picks(conn)]
    st, now = stage(conn), time.time()
    total = conn.execute("SELECT COUNT(*) AS n FROM gifts").fetchone()["n"]
    last = picks[-1] if picks else None
    spinning = bool(last) and now - last["drawn_at"] < DRAW_SECONDS
    handing = bool(last) and last["announced_at"] is not None and now - last["announced_at"] < HANDOVER_SECONDS
    current, swap = None, False
    if st != "draw":
        phase = st
    elif last is None:
        phase = "idle"
    elif spinning:
        phase = "spin"
    elif last["announced_at"] is None:
        phase = "chosen" if last["gift_id"] or last["swap_with"] else "choose"
        current = last
        used = {p["gift_id"] for p in picks[:-1]}
        left = [g["user_id"] for g in conn.execute("SELECT user_id FROM gifts") if g["user_id"] not in used]
        swap = left == [last["user_id"]]
    else:
        phase = "handover" if handing else ("done" if len(picks) == total else "idle")
    for p in picks:
        p["open"] = p["announced_at"] is not None and (spoiler or p is not last or not handing)
        if not p["open"] and not (viewer is not None and p["user_id"] == viewer):
            p["gift_id"] = p["no"] = p["owner"] = None
    if handing and last["swap_with"] and not spoiler:      # 交換還在播：對方手上先維持原本的樣子
        t = picks[last["swap_with"] - 1]
        t["gift_id"] = t["no"] = t["owner"] = None
    if phase == "spin" and not spoiler:
        picks = picks[:-1]
    return {"stage": st, "phase": phase, "picks": picks, "total": total, "current": current, "swap": swap}


def version(conn, user_id: int | None = None) -> str:
    """畫面輪詢用：有影響畫面的變動時，這個值就會變。"""
    if not MALL_OPEN:          # 還開著舊頁面的手機會重新整理，然後被帶回首頁
        return "closed"
    c = ceremony(conn)
    parts = [c["stage"], int(is_open(conn)), *prices(conn).values(), c["total"], len(c["picks"]),
             c["phase"], ",".join(str(p["gift_id"] or 0) for p in c["picks"]), db.get_epoch(conn)]
    if user_id is None:        # 後台還要看大家買了多少
        parts.append(conn.execute("SELECT COALESCE(MAX(id), 0) || '.' || COUNT(*) AS v FROM purchases").fetchone()["v"])
    return "|".join(map(str, parts))


def entry(conn, user_id: int) -> dict:
    """玩家首頁「商場」入口要顯示的狀態。"""
    c = ceremony(conn)
    turn = c["phase"] == "choose" and c["current"]["user_id"] == user_id
    need = MALL_OPEN and my_gift(conn, user_id) is None and c["stage"] == "shop"
    give_to = next((p["name"] for p in c["picks"] if p["open"] and p["gift_id"] == user_id), None)
    return {"stage": c["stage"], "open": is_open(conn), "need_gift": need, "turn": turn, "give_to": give_to,
            "key": f"{c['stage']}:{int(is_open(conn))}:{int(turn)}:{int(need)}:{give_to or ''}"}


def admin_rows(conn) -> list[dict]:
    """後台名單：誰填了、買了多少。刻意不含線索內容，也不含誰是哪個編號。"""
    return [dict(r) for r in conn.execute(
        """SELECT u.id, u.name, u.team, g.user_id IS NOT NULL AS filled,
                  (SELECT COALESCE(SUM(qty), 0) FROM purchases p WHERE p.user_id = u.id AND p.kind = 'ticket') AS bought,
                  (SELECT COUNT(*) FROM purchases p WHERE p.user_id = u.id AND p.kind = 'clue') AS clues,
                  (SELECT COALESCE(SUM(price), 0) FROM purchases p WHERE p.user_id = u.id) AS spent
           FROM users u LEFT JOIN gifts g ON g.user_id = u.id ORDER BY filled, u.id""")]


# ---------- 玩家動作 ----------

def save_gift(user_id: int, clues: list[str]) -> str:
    clues = [" ".join(c.split()) for c in clues]
    if not all(clues):
        raise BetError("三條線索都要填。")
    if any(len(c) > CLUE_MAX_LEN for c in clues):
        raise BetError(f"每條線索最多 {CLUE_MAX_LEN} 個字。")
    with db.write() as conn:
        if not gift_editable(conn, user_id):
            raise BetError("線索已經開賣，不能再改了。" if my_gift(conn, user_id) else "已經開始抽順序，來不及參加了。")
        if my_gift(conn, user_id):
            conn.execute("UPDATE gifts SET clue1 = ?, clue2 = ?, clue3 = ? WHERE user_id = ?", (*clues, user_id))
            return "線索已更新。"
        # 編號隨機，才不會從填寫順序猜出是誰的
        used = {r["no"] for r in conn.execute("SELECT no FROM gifts")}
        n = conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
        free = [i for i in range(1, n + 1) if i not in used] or [max(used) + 1]
        conn.execute("INSERT INTO gifts (user_id, no, clue1, clue2, clue3) VALUES (?, ?, ?, ?, ?)",
                     (user_id, _rng.choice(free), *clues))
        return "線索已送出！"


def _pay(conn, user_id: int, cost: int, expected: int) -> None:
    if my_gift(conn, user_id) is None:
        raise BetError("寫好 3 條禮物線索，才能開始購買。")
    if cost != expected:
        raise BetError("價格剛剛調整過，請再確認一次。")
    if db.get_user(conn, user_id)["balance"] < cost:
        raise BetError("籌碼不夠。")


def buy_ticket(user_id: int, qty: int, expected: int) -> str:
    """expected = 玩家畫面上看到的總價。"""
    if not 1 <= qty <= MAX_TICKETS_PER_BUY:
        raise BetError("張數不正確。")
    with db.write() as conn:
        if not sells(conn)["ticket"]:
            raise BetError("抽獎券現在沒有賣。")
        cost = prices(conn)["ticket"] * qty
        _pay(conn, user_id, cost, expected)
        conn.execute("INSERT INTO purchases (user_id, kind, qty, price) VALUES (?, 'ticket', ?, ?)",
                     (user_id, qty, cost))
        return f"買了 {qty} 張抽獎券，現在共有 {tickets(conn, user_id)} 張。"


def buy_clue(user_id: int, no: int, level: int, expected: int) -> str:
    with db.write() as conn:
        if not sells(conn)["clue"]:
            raise BetError("線索現在沒有賣。")
        gift = conn.execute("SELECT * FROM gifts WHERE no = ?", (no,)).fetchone()
        if gift is None:
            raise BetError("找不到這份禮物。")
        if gift["user_id"] == user_id:
            raise BetError("這是你自己的禮物。")
        if conn.execute("SELECT 1 FROM picks WHERE gift_id = ? AND announced_at IS NOT NULL", (gift["user_id"],)).fetchone():
            raise BetError("這份禮物已經被選走了。")
        have = conn.execute("SELECT COUNT(*) AS n FROM purchases WHERE user_id = ? AND gift_id = ?",
                            (user_id, gift["user_id"])).fetchone()["n"]
        if level <= have:
            raise BetError("這條線索你已經買過了。")
        if level != have + 1 or level > 3:
            raise BetError("線索要照順序解鎖。")
        cost = prices(conn)[f"clue{level}"]
        _pay(conn, user_id, cost, expected)
        conn.execute("INSERT INTO purchases (user_id, kind, gift_id, level, price) VALUES (?, 'clue', ?, ?, ?)",
                     (user_id, gift["user_id"], level, cost))
        return f"解鎖禮物 {no} 的第 {level} 條線索！"


def _choosing(conn, user_id: int | None, pos: int | None) -> dict:
    """確認現在輪到這個人選。user_id=None 代表主持人代選，pos 是他畫面上的順位，避免晚一步按到下一位。"""
    c = ceremony(conn, spoiler=True)
    if c["phase"] == "chosen" and c["current"]["user_id"] == user_id:
        raise BetError("你已經選好了，等主持人公布。")
    if c["phase"] != "choose":
        raise BetError("現在不是選禮物的時間。")
    cur = c["current"]
    if (user_id is not None and cur["user_id"] != user_id) or (user_id is None and cur["pos"] != pos):
        raise BetError("還沒輪到你。" if user_id is not None else "已經輪到下一位了，請看最新的畫面。")
    return c


def pick_gift(user_id: int | None, no: int, pos: int | None = None) -> str:
    with db.write() as conn:
        c = _choosing(conn, user_id, pos)
        cur = c["current"]
        if c["swap"]:
            raise BetError("只剩自己的禮物，請選一位交換。")
        gift = conn.execute("SELECT * FROM gifts WHERE no = ?", (no,)).fetchone()
        if gift is None:
            raise BetError("找不到這份禮物。")
        if gift["user_id"] == cur["user_id"]:
            raise BetError("不能選自己準備的禮物。")
        if any(p["gift_id"] == gift["user_id"] for p in c["picks"]):
            raise BetError("這份禮物已經被選走了。")
        conn.execute("UPDATE picks SET gift_id = ? WHERE pos = ?", (gift["user_id"], cur["pos"]))
        _announce(conn)                      # 選完就公布，不用等主持人按
        return f"你選了 {no} 號！請看大螢幕" if user_id is not None else f"已幫 {cur['name']} 選好並公布。"


def swap_gift(user_id: int | None, target_pos: int, pos: int | None = None) -> str:
    """最後一位只剩自己的禮物：指定前面一位交換。公布時才真的換手。"""
    with db.write() as conn:
        c = _choosing(conn, user_id, pos)
        cur = c["current"]
        if not c["swap"]:
            raise BetError("還有別的禮物可以選，不用交換。")
        target = next((p for p in c["picks"] if p["pos"] == target_pos and p["pos"] != cur["pos"]), None)
        if target is None:
            raise BetError("請選一位要交換的人。")
        conn.execute("UPDATE picks SET swap_with = ? WHERE pos = ?", (target["pos"], cur["pos"]))
        _announce(conn)
        return f"要和 {target['name']} 交換，請看大螢幕！"


# ---------- 主持人動作 ----------

def set_open(value: bool) -> None:
    with db.write() as conn:
        if value and stage(conn) not in ("shop", "draw"):
            raise BetError("交換禮物已經結束，商場不能再開。")
        _set_meta(conn, "shop_open", int(value))


def set_prices(values: dict) -> None:
    clean = {}
    for k in DEFAULT_PRICES:
        try:
            clean[k] = int(values.get(k, ""))
        except (TypeError, ValueError):
            raise BetError("價格必須是整數。")
        if not 0 <= clean[k] <= 1_000_000:
            raise BetError("價格不正確。")
    with db.write() as conn:
        for k, v in clean.items():
            _set_meta(conn, "price_" + k, v)


def start_draw() -> None:
    with db.write() as conn:
        if stage(conn) != "shop":
            raise BetError("已經開始抽獎了。")
        if conn.execute("SELECT COUNT(*) AS n FROM gifts").fetchone()["n"] < 2:
            raise BetError("至少要有 2 個人填好線索。")
        _set_meta(conn, "shop_stage", "draw")


def draw_next() -> None:
    """抽下一位：每張券機會相同，抽中的人剩下的券作廢。"""
    with db.write() as conn:
        c = ceremony(conn, spoiler=True)
        if c["phase"] in ("spin", "handover"):
            raise BetError("大螢幕動畫還在播，等一下再抽。")
        if c["phase"] in ("choose", "chosen"):
            raise BetError(f"{c['current']['name']} 的禮物還沒公布。")
        if c["phase"] != "idle":
            raise BetError("全部抽完了。" if c["phase"] == "done" else "現在不是抽獎的時間。")
        drawn = {p["user_id"] for p in c["picks"]}
        pool = [g["user_id"] for g in conn.execute("SELECT user_id FROM gifts") if g["user_id"] not in drawn]
        winner = _rng.choices(pool, weights=[tickets(conn, u) for u in pool])[0]
        conn.execute("INSERT INTO picks (pos, user_id, drawn_at) VALUES (?, ?, ?)",
                     (len(drawn) + 1, winner, time.time()))


def _announce(conn) -> dict:
    """公布這一位的選擇，大螢幕播放交禮物的畫面。"""
    c = ceremony(conn, spoiler=True)
    if c["phase"] != "chosen":
        raise BetError("他還沒選好。" if c["phase"] == "choose" else "現在沒有要公布的結果。")
    pos = c["current"]["pos"]
    if c["current"]["swap_with"]:
        target = conn.execute("SELECT * FROM picks WHERE pos = ?", (c["current"]["swap_with"],)).fetchone()
        conn.execute("UPDATE picks SET gift_id = ? WHERE pos = ?", (c["current"]["user_id"], target["pos"]))
        conn.execute("UPDATE picks SET gift_id = ? WHERE pos = ?", (target["gift_id"], pos))
    conn.execute("UPDATE picks SET announced_at = ? WHERE pos = ?", (time.time(), pos))
    return c


def announce() -> str:
    """主持人手動公布（選完會自動公布，這個留著備用）。"""
    with db.write() as conn:
        return f"已公布 {_announce(conn)['current']['name']} 的禮物！"


def rechoose() -> None:
    """公布前讓他重選。"""
    with db.write() as conn:
        c = ceremony(conn, spoiler=True)
        if c["phase"] != "chosen":
            raise BetError("只有選好、還沒公布時可以重選。")
        conn.execute("UPDATE picks SET gift_id = NULL, swap_with = NULL WHERE pos = ?", (c["current"]["pos"],))


def reveal() -> None:
    with db.write() as conn:
        if ceremony(conn, spoiler=True)["phase"] != "done":
            raise BetError("還有人的禮物沒公布。")
        _set_meta(conn, "shop_stage", "reveal")
        _set_meta(conn, "shop_open", 0)


def end() -> None:
    with db.write() as conn:
        if stage(conn) != "reveal":
            raise BetError("還沒全部公布。")
        _set_meta(conn, "shop_stage", "end")


def reset_draw() -> None:
    """清掉順序與選禮物的結果，回到抽順序之前（買過的券和線索保留）。"""
    with db.write() as conn:
        conn.execute("DELETE FROM picks")
        _set_meta(conn, "shop_stage", "shop")


def reset(conn) -> None:
    """「重新開始」用：清掉購買、抽獎和大家寫的線索，只保留價格。"""
    conn.execute("DELETE FROM picks")
    conn.execute("DELETE FROM purchases")
    conn.execute("DELETE FROM gifts")
    _set_meta(conn, "shop_stage", "shop")
    _set_meta(conn, "shop_open", 0)

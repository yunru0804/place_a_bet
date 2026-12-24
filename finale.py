"""活動最後：結算最後得分 → 照籌碼排隊，輪到的人在自己手機上選禮物 → 總表。主持人在 /admin/finale 決定什麼時候換下一組。

同分的用搶的：主持人按「開始搶」，倒數 3、2、1 後先點到的拿走。手機有狀況時，主持人可以在後台代選。

meta.finale：沒有 → 還沒結算
             rank → 名次固定了，大螢幕頒獎
             pick → 一組一組選禮物，meta.finale_turn 是輪到第幾組（0 開始），meta.finale_open 是這一組幾點開搶（沒有 = 還沒按「開始搶」）
             table → 大螢幕放總表
             end  → 結束，大螢幕回到排行榜
禮物只有編號、原價、標籤，不記是誰送的；是什麼由主持人現場揭曉。
"""

import itertools
import re
import time
import unicodedata

import db
from db import BetError

ON_SCREEN = ("rank", "pick", "table")          # 這幾個階段大螢幕放的是結算、選禮物
TAG_MAX, TAGS_MAX = 24, 10
LEAD_S = 4.5          # 按「開始搶」到開搶：最後 3 秒倒數，前面留時間讓每支手機都收到


def _meta(conn, key: str) -> str:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else ""


def _set(conn, **kv) -> None:
    for k, v in kv.items():
        if v:
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (k, str(v)))
        else:
            conn.execute("DELETE FROM meta WHERE key = ?", (k,))


def stage(conn) -> str:
    return _meta(conn, "finale")


def check_open(conn) -> None:
    """結算後不能再開比賽、玩娛樂城。"""
    if stage(conn):
        raise BetError("最後得分已經結算，不能再玩了。")


# ---------- 禮物清單 ----------

_ROW = re.compile(r"\s*(\d{1,2})\s*號?[\s,.、]+(?:NT\$?|\$)?\s*(\d{1,3}(?:,\d{3})+|\d{1,7})\s*元?(?:[\s,、](.*))?", re.I)


def _clean(no: int, price: int, tags: str) -> tuple[int, int, str]:
    tags = list(dict.fromkeys(t for t in re.split(r"[\s,、;；#＃\"]+", tags) if t))
    if not 1 <= no <= 99:
        raise BetError("編號要是 1～99。")
    if not 0 <= price <= 9_999_999:
        raise BetError("價格怪怪的，請再看一次。")
    if len(tags) > TAGS_MAX or any(len(t) > TAG_MAX for t in tags):
        raise BetError(f"標籤最多 {TAGS_MAX} 個，每個最多 {TAG_MAX} 個字。")
    return no, price, " ".join(tags)


def parse(text: str) -> tuple[list[tuple], list[dict]]:
    """整份清單 → （看得懂的 [(編號, 價格, 標籤)], 看不懂的 [{at, line, why}]）。"""
    good, bad = {}, []
    for at, line in enumerate(text.splitlines(), 1):
        plain = unicodedata.normalize("NFKC", line)
        if not plain.strip(" \t,") or (not good and not bad and not re.search(r"\d", plain)):      # 空的、標題列
            continue
        m = _ROW.fullmatch(plain)
        try:
            if not m:
                raise BetError("要寫：編號、價格、標籤。")
            # 標籤照原本打的收：NFKC 會把「，」「！」變半形
            tags = next((line[i:] for i in range(len(line)) if unicodedata.normalize("NFKC", line[i:]) == m[3]), m[3] or "")
            row = _clean(int(m[1]), int(m[2].replace(",", "")), tags)
            if row[0] in good:
                raise BetError(f"{row[0]} 號前面已經有了。")
            good[row[0]] = row
        except BetError as e:
            bad.append({"at": at, "line": line, "why": str(e)})
    return list(good.values()), bad


def _put(conn, no: int, price: int, tags: str) -> None:
    conn.execute("INSERT INTO prizes (no, price, tags) VALUES (?, ?, ?) ON CONFLICT (no) DO UPDATE SET price = excluded.price, tags = excluded.tags",
                 (no, price, tags))


def save_list(text: str) -> tuple[int, list[dict]]:
    """貼上整份：有寫到的編號更新，沒寫到的不動。選到一半也可以補。"""
    good, bad = parse(text)
    with db.write() as conn:
        for row in good:
            _put(conn, *row)
    return len(good), bad


def save_gift(no: int, price: int, tags: str) -> None:
    with db.write() as conn:
        _put(conn, *_clean(no, price, tags))


def delete_gift(no: int) -> None:
    with db.write() as conn:
        if not conn.execute("DELETE FROM prizes WHERE no = ? AND user_id IS NULL", (no,)).rowcount:
            raise BetError("這份已經有人選了，先收回才能刪。")


# ---------- 現在的狀況 ----------

def view(conn) -> dict:
    """groups：照籌碼排隊，同分的同一組；每個人的 gift 是他選的禮物（還沒選 = None）。"""
    st = stage(conn)
    gifts = [{**dict(g), "tags": g["tags"].split()} for g in conn.execute("SELECT * FROM prizes ORDER BY no")]
    has = {g["user_id"]: g for g in gifts if g["user_id"]}
    ranks = [{**dict(r), "gift": has.get(r["id"])} for r in conn.execute(
        """SELECT r.rank, r.total, r.total AS balance, 0 AS pending, u.id, u.name, u.team, COALESCE(u.avatar, u.name) AS avatar
           FROM finale_ranks r JOIN users u ON u.id = r.user_id ORDER BY r.pos""")]
    names = {r["id"]: r for r in ranks}
    groups = [list(g) for _, g in itertools.groupby(ranks, key=lambda r: r["rank"])]
    turn = min(int(_meta(conn, "finale_turn") or 0), max(0, len(groups) - 1))
    now = groups[turn] if st == "pick" and groups else []
    left = any(not g["user_id"] for g in gifts)
    race = left and sum(not r["gift"] for r in now) > 1          # 還有兩個人以上沒選，才需要搶
    open_at = float(_meta(conn, "finale_open") or 0)
    return {"stage": st, "ranks": ranks, "groups": groups, "turn": turn, "now": now, "left": left, "race": race, "open_at": open_at,
            "opened": not race or 0 < open_at <= time.time(),          # 現在手機上點得下去
            "open_in": max(0, open_at - time.time()) if race and open_at else None,          # 還有幾秒開搶；None = 沒有在倒數
            "gifts": [{**g, "taker": names.get(g["user_id"])} for g in gifts]}


def mine(conn, user_id: int) -> dict | None:
    """手機首頁要顯示的。ahead：前面還有幾組。"""
    v = view(conn)
    if not v["stage"]:
        return None
    me = next((r for r in v["ranks"] if r["id"] == user_id), None)
    at = next((i for i, g in enumerate(v["groups"]) if me in g), -1) if me else -1
    waiting = bool(me and me in v["now"] and not me["gift"])
    return {"stage": v["stage"], "me": me, "ahead": at - v["turn"], "turn": waiting and v["left"], "none": waiting and not v["left"]}


def picker(conn, user_id: int) -> dict:
    """輪到的人手機上的禮物（templates/_pick.html 一直來問）。"""
    v = view(conn)
    me = next((r for r in v["now"] if r["id"] == user_id), None)
    return {"turn": bool(me and not me["gift"] and v["left"]), "race": v["race"], "open_in": v["open_in"],
            "raced": v["open_at"] > 0,          # 這組開始搶過了：點一下就決定，只剩一個人也是
            "along": [r["name"] for r in v["now"] if r is not me and not r["gift"]],
            "gifts": [{"no": g["no"], "price": g["price"], "tags": g["tags"], "taker": g["taker"] and g["taker"]["name"]} for g in v["gifts"]]}


def screen_v(v: dict, epoch: str) -> str:
    """大螢幕畫面的版本：有變才換內容。"""
    return "|".join(map(str, (v["stage"], v["turn"], v["open_at"], v["opened"], ",".join(f"{g['no']}:{g['user_id'] or ''}:{g['price']}:{'#'.join(g['tags'])}" for g in v["gifts"]), epoch)))


def admin_v(conn) -> str:
    """後台畫面的版本。還沒結算時，名次預覽跟著籌碼變。"""
    v = view(conn)
    live = [(u["id"], u["total"]) for u in db.leaderboard(conn)] if not v["stage"] else ""
    return repr((screen_v(v, ""), live, bool(db.active_round(conn))))


# ---------- 主持人動作 ----------

def _need(conn, *stages: str) -> None:
    if stage(conn) not in stages:
        raise BetError("畫面已經更新了，請看現在的步驟。")


def settle() -> None:
    """把現在的名次固定下來。"""
    with db.write() as conn:
        if stage(conn):
            raise BetError("已經結算過了。")
        if rnd := db.active_round(conn):
            raise BetError(f"「{rnd['title']}」還沒結束，先比完或作廢，才能結算。")
        import casino                              # casino 也引用這個檔案，放這裡才不會互相卡住
        casino.cash_out_all(conn)
        board = db.leaderboard(conn)
        if not board:
            raise BetError("還沒有玩家。")
        conn.executemany("INSERT INTO finale_ranks (user_id, pos, rank, total) VALUES (?, ?, ?, ?)",
                         [(u["id"], i, u["rank"], u["total"]) for i, u in enumerate(board, 1)])
        _set(conn, finale="rank", finale_at=time.time(), started=1)


def cancel() -> None:
    """取消結算：籌碼、娛樂城、比賽都恢復成還在玩的樣子。"""
    with db.write() as conn:
        _need(conn, "rank")
        reset(conn)


def start() -> None:
    with db.write() as conn:
        _need(conn, "rank")
        if not conn.execute("SELECT 1 FROM prizes").fetchone():
            raise BetError("還沒有禮物，先在下面貼上清單。")
        _set(conn, finale="pick", finale_turn=0, finale_open=0)


def back() -> None:
    """回到頒獎畫面，選過的全部清掉。"""
    with db.write() as conn:
        _need(conn, "pick", "table", "end")
        conn.execute("UPDATE prizes SET user_id = NULL")
        _set(conn, finale="rank", finale_turn=0, finale_open=0)


def turn(at: int) -> None:
    """輪到第幾組（0 開始）。最後一組的下一組就是總表。"""
    with db.write() as conn:
        _need(conn, "pick", "table")
        n = len(view(conn)["groups"])
        _set(conn, **({"finale": "table"} if at >= n else {"finale": "pick", "finale_turn": max(0, at)}), finale_open=0)


def race() -> None:
    """同分的開始搶：手機和大螢幕一起倒數。"""
    with db.write() as conn:
        _need(conn, "pick")
        v = view(conn)
        if v["race"] and not v["open_at"]:          # 連按兩次不重新倒數
            _set(conn, finale_open=time.time() + LEAD_S)


def choose(user_id: int, no: int) -> None:
    """輪到的人自己在手機上選，選了就不能換。"""
    give(no, user_id, by_self=True)


def give(no: int, user_id: int, by_self: bool = False) -> None:
    """這份給他。主持人代選時，他原本選了別的就換過來。寫入有鎖，兩個人同時搶一份只有先到的拿到。"""
    with db.write() as conn:
        _need(conn, "pick")
        v = view(conn)
        if not any(r["id"] == user_id for r in v["now"]):
            raise BetError("還沒輪到你。" if by_self else "還沒輪到他，請看最新的畫面。")
        if by_self and any(r["id"] == user_id and r["gift"] for r in v["now"]):
            raise BetError("你已經選好了。")
        if by_self and not v["opened"]:
            raise BetError("還沒開始，等倒數完。")
        gift = next((g for g in v["gifts"] if g["no"] == no), None)
        if gift is None:
            raise BetError("找不到這份禮物。")
        if gift["taker"]:
            raise BetError(f"{no} 號被 {gift['taker']['name']} 選走了。")
        conn.execute("UPDATE prizes SET user_id = NULL WHERE user_id = ?", (user_id,))
        conn.execute("UPDATE prizes SET user_id = ? WHERE no = ?", (user_id, no))


def take(no: int) -> None:
    """收回，放回去給大家選。"""
    with db.write() as conn:
        _need(conn, "pick")
        conn.execute("UPDATE prizes SET user_id = NULL WHERE no = ?", (no,))


def finish() -> None:
    with db.write() as conn:
        _need(conn, "table")
        _set(conn, finale="end")


def reopen() -> None:
    """結束後再放一次總表。"""
    with db.write() as conn:
        _need(conn, "end")
        _set(conn, finale="table")


def reset(conn) -> None:
    """「重新開始」、取消結算用：只清結算和選的結果，禮物清單留著。"""
    conn.execute("DELETE FROM finale_ranks")
    conn.execute("UPDATE prizes SET user_id = NULL")
    _set(conn, finale=0, finale_turn=0, finale_open=0, finale_at=0)


if __name__ == "__main__":          # python3 finale.py：貼清單的小檢查
    want = [(1, 1000, "專注力訓練 視覺留白")]
    for line in ("1\t1000\t專注力訓練、視覺留白", "1 1000 專注力訓練、視覺留白", "1號，NT$1,000元，#專注力訓練 #視覺留白", "1,1,000,專注力訓練,視覺留白",
                 "編號\t價格\t標籤\n1\t１０００\t＃專注力訓練＃視覺留白\n\t\t\n"):
        assert parse(line) == (want, []), (line, parse(line))
    assert parse("5\t200")[0] == [(5, 200, "")] and parse("2,100,滅火器、減肥良藥")[0] == [(2, 100, "滅火器 減肥良藥")]
    assert parse("9 300 千言萬語，也比不上真心！、好看")[0] == [(9, 300, "千言萬語，也比不上真心！ 好看")]      # 句子裡的「，」不切
    good, bad = parse("編號\t價格\n1\t300\ta\n1\t400\tb\n兩號\t100\n3\t便宜\n0\t5\tc")
    assert [g[0] for g in good] == [1] and [b["at"] for b in bad] == [3, 4, 5, 6] and "已經有" in bad[0]["why"], (good, bad)
    print("貼清單的規則正常。")

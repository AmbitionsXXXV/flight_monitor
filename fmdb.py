"""共享 sqlite 访问层 —— Tier 1(Google Flights)与 Tier 2(飞猪 Fliggy)共用 prices.db。

一行 = 一次抓取的某 (路线, 去程日, 回程日, 口径, 数据源) 的最低价。

`source` 列区分数据源:
  - 'GFLIGHTS' —— Google Flights(monitor_tier1.py 写入)
  - 'FLIGGY'   —— 飞猪 Fliggy 真实可订价(compare.py / fliggy.py 写入)

历史兼容:旧库没有 source 列。ensure_schema() 会幂等地补列, 并把存量行回填为
'GFLIGHTS'(它们本就全是 Google 抓的), 不破坏任何已有历史价。

依赖标准库 sqlite3,无第三方依赖。
"""

from __future__ import annotations

import sqlite3

GFLIGHTS = "GFLIGHTS"  # Google Flights(Tier 1)
FLIGGY = "FLIGGY"  # 飞猪 Fliggy(Tier 2)

# key = (origin, dest, dep_date, ret_date, scope) —— 与 prices 表的查找维度一一对应
Key = tuple


def connect(db_path) -> sqlite3.Connection:
    """打开连接并确保表结构(含 source 列与索引)就绪。"""
    con = sqlite3.connect(db_path)
    ensure_schema(con)
    return con


def ensure_schema(con: sqlite3.Connection) -> None:
    """建表 + 幂等迁移 source 列。可对老库安全重复调用。"""
    con.execute("""
        CREATE TABLE IF NOT EXISTS prices (
            id        INTEGER PRIMARY KEY,
            ts        TEXT NOT NULL,      -- ISO 抓取时间(本地时区感知)
            origin    TEXT NOT NULL,
            dest      TEXT NOT NULL,      -- 目的地聚合标签(如 TYO / HND-NRT)
            dep_date  TEXT NOT NULL,
            ret_date  TEXT,
            scope     TEXT NOT NULL,      -- 'RT'(往返)
            price     INTEGER,            -- 报价币种下的整数价, NULL = 无结果/售罄
            dep_time  TEXT,               -- 去程首段当地起飞 HH:MM
            info      TEXT,               -- 机型 / 航司, 如 'ANA@HND Boeing 767'
            source    TEXT                -- 'GFLIGHTS' | 'FLIGGY'
        )""")
    # 老库迁移:补 source 列并回填存量行为 GFLIGHTS(它们都是 Google 抓的)
    cols = {r[1] for r in con.execute("PRAGMA table_info(prices)")}
    if "source" not in cols:
        con.execute("ALTER TABLE prices ADD COLUMN source TEXT")
        con.execute("UPDATE prices SET source=? WHERE source IS NULL", (GFLIGHTS,))
    con.execute("""CREATE INDEX IF NOT EXISTS idx_lookup
                   ON prices(origin,dest,dep_date,ret_date,scope,source,ts)""")
    con.commit()


def _where(key: Key, source: str) -> tuple[str, tuple]:
    return (
        "origin=? AND dest=? AND dep_date=? AND IFNULL(ret_date,'')=IFNULL(?,'') "
        "AND scope=? AND source=?",
        (*key, source),
    )


def insert(
    con: sqlite3.Connection,
    *,
    ts: str,
    origin: str,
    dest: str,
    dep_date: str,
    ret_date: str | None,
    scope: str,
    price: int | None,
    dep_time: str | None,
    info: str | None,
    source: str,
) -> None:
    con.execute(
        """INSERT INTO prices(ts,origin,dest,dep_date,ret_date,scope,price,dep_time,info,source)
           VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (ts, origin, dest, dep_date, ret_date, scope, price, dep_time, info, source),
    )
    con.commit()


def last_price(con: sqlite3.Connection, key: Key, source: str) -> int | None:
    """该 (口径, 数据源) 最近一次的有效价(跳过 NULL)。"""
    where, params = _where(key, source)
    row = con.execute(
        f"SELECT price FROM prices WHERE {where} AND price IS NOT NULL ORDER BY ts DESC LIMIT 1",
        params,
    ).fetchone()
    return row[0] if row else None


def all_time_low(con: sqlite3.Connection, key: Key, source: str) -> int | None:
    """该 (口径, 数据源) 历史最低价。"""
    where, params = _where(key, source)
    row = con.execute(
        f"SELECT MIN(price) FROM prices WHERE {where} AND price IS NOT NULL", params
    ).fetchone()
    return row[0] if row and row[0] is not None else None


def latest_row(
    con: sqlite3.Connection, key: Key, source: str, *, non_null: bool = False
) -> tuple | None:
    """该 (口径, 数据源) 最近一行的 (ts, price, dep_time, info);无则 None。

    non_null=True 时只取最近一条**有价**的行 —— 这样一次瞬时"售罄/无结果"(price=NULL)
    不会把上一条有效价从比价里抹掉(ts/price/dep_time/info 也都来自同一条有效行, 保持一致)。
    """
    where, params = _where(key, source)
    extra = " AND price IS NOT NULL" if non_null else ""
    return con.execute(
        f"SELECT ts,price,dep_time,info FROM prices WHERE {where}{extra} ORDER BY ts DESC LIMIT 1",
        params,
    ).fetchone()

#!/usr/bin/env python3
"""
Tier 1 机票监控 —— 往返机票自动盯价
数据源: Google Flights(经 `fast-flights` 库, 价格 == 真人在 google.com/flights 看到的价)

为什么用 fast-flights 做 Tier 1:
  - 免费、无需注册/密钥; 原生支持按航司过滤 (airlines=["NH"] = 全日空 ANA)、币种、直飞过滤
  - 价格贴近真实可订价, 适合塞进 launchd 定时跑
  - 唯一风险: Google 改协议时会暂时失效 -> 升级 `pip install -U fast-flights` 多半即修; 详见文末

监控逻辑(单口径 scope="RT"): 对配置里每个去程日各配同一回程日,
  航司白名单(可排除廉航, 对往返两段都生效) + 直飞 + 去程起飞落在时间窗内, 跨多个目的地机场取最低往返价。
价格 下跌≥DROP_PCT / 命中目标价 / 创历史新低 / 首次出现 时, 经 notify() 告警(飞书 + macOS 桌面通知)。

配置: 全部在 config.toml(从 config.example.toml 复制)。详见 README。
环境:  基于 uv。建/装依赖: `uv sync`(已生成 .venv + uv.lock)
手动:  uv run python monitor_tier1.py
环境变量(可选, 覆盖 config.toml 中对应项; 给 launchd 用):
  FM_LARK_ENABLE    "1" 用 lark-cli 让 bot 私聊你; "0" 关闭飞书
  FM_LARK_USER_ID   收件人 open_id
  FM_LARK_AS        bot | user
  FM_LARK_CLI_BIN   lark-cli 可执行路径
  FM_MACOS_NOTIFY   "1" 发 macOS 桌面通知; "0" 关闭
  FM_PROXY          抓 Google 用的代理(否则回退 HTTPS_PROXY)
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import sys
import time
from pathlib import Path

import fliggy
import fmconfig
import fmdb
import fmnotify

# ----------------------------------------------------------------------------
# 0. 配置 —— 改 config.toml, 不改这里。环境变量(FM_*)可临时覆盖通知/代理。
# ----------------------------------------------------------------------------
HERE = Path(__file__).resolve().parent
DB_PATH = HERE / "prices.db"
LOG_DIR = HERE / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)  # 确保 logs/ 存在(手动跑也会建)
LOG_PATH = LOG_DIR / "monitor.log"

_CFG = fmconfig.load()
_route = _CFG.get("route", {})
_filters = _CFG.get("filters", {})
_alerts = _CFG.get("alerts", {})
_lark = _CFG.get("notify", {}).get("lark", {})
_macos = _CFG.get("notify", {}).get("macos", {})
_net = _CFG.get("network", {})

ORIGIN = _route.get("origin", "PVG")
RT_DESTS = _route.get("dests", ["HND", "NRT"])  # 目的地候选机场, 取最低
# 落库时把多个目的地机场聚合成一个标签(默认用机场码拼接, 如 "HND-NRT")
DEST_LABEL = _route.get("dest_label") or "-".join(RT_DESTS)
OUTBOUND_DATES = _route.get("outbound_dates", [])  # 去程候选日期
RETURN_DATE = _route.get("return_date", "")  # 回程日; "" 则只监控单程去程
RETURN_PREFER = _route.get("return_prefer", "")  # 回程偏好备注(仅文案, 不参与过滤)
CURRENCY = _route.get("currency", "CNY")

# 航司白名单: airlines 过滤对往返两段都生效。留空 [] 则不按航司过滤(此时不排除廉航)。
FULLSERVICE = _filters.get("fullservice", [])
# 航司黑名单(IATA 两字码): 即便是全服务航司也不想要的。Google 侧没有"排除"参数,
# 故从白名单里剔除来实现(白名单为空时此黑名单对 Google 不生效; 飞猪侧 fliggy.py 始终生效)。
EXCLUDE = set(_filters.get("exclude_airlines", []))
FULLSERVICE_EFF = [a for a in FULLSERVICE if a not in EXCLUDE]  # 实际传给 Google 的白名单
NONSTOP_ONLY = _filters.get("nonstop_only", True)
# 去程起飞时间窗(当地时间, 小时, 含端点)。默认 0–23 即不限。
MORNING_DEP_FROM = _filters.get("morning_dep_from", 0)
MORNING_DEP_TO = _filters.get("morning_dep_to", 23)

TARGET_CNY = _alerts.get("target_price", 0)  # 命中即强提醒; 0 = 关闭目标价提醒
DROP_PCT = _alerts.get("drop_pct", 0.05)  # 相对上次价跌 >= 此比例触发"降价"提醒
REQUEST_GAP_SEC = _alerts.get("request_gap_sec", 3)  # 两次 Google 请求间隔, 别太密

# 通知渠道。飞书: 用 lark-cli 让 bot 私聊你。环境变量优先于 config.toml。
LARK_ENABLE = os.environ.get("FM_LARK_ENABLE", "1" if _lark.get("enable", True) else "0") == "1"
LARK_USER_ID = os.environ.get("FM_LARK_USER_ID", _lark.get("user_id", ""))
LARK_AS = os.environ.get("FM_LARK_AS", _lark.get("as", "bot"))
LARK_CLI_BIN = os.environ.get("FM_LARK_CLI_BIN", _lark.get("cli_bin", "lark-cli"))
MACOS_NOTIFY = os.environ.get("FM_MACOS_NOTIFY", "1" if _macos.get("enable", True) else "0") == "1"

# 代理: launchd 不继承终端代理。FM_PROXY 显式指定; 否则 config 的 network.proxy; 再回退 HTTPS_PROXY; 都没有则直连。
PROXY = (
    os.environ.get("FM_PROXY") or _net.get("proxy") or os.environ.get("HTTPS_PROXY") or ""
).strip() or None

# ----------------------------------------------------------------------------
# 1. 日志
# ----------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.FileHandler(LOG_PATH, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("flightmon")


# ----------------------------------------------------------------------------
# 2. 可插拔通知: 飞书(lark-cli bot 私聊) + macOS 桌面通知 + 日志
#    具体推送实现抽到 fmnotify(与 Tier 2 比价报告 compare.py 共用)。
# ----------------------------------------------------------------------------
_NOTIFIER = fmnotify.Notifier(
    lark_enable=LARK_ENABLE,
    lark_user_id=LARK_USER_ID,
    lark_as=LARK_AS,
    lark_cli_bin=LARK_CLI_BIN,
    macos_enable=MACOS_NOTIFY,
)
notify = _NOTIFIER.notify  # notify(title, body): 落日志 + 尽力推飞书/macOS


# ----------------------------------------------------------------------------
# 3. sqlite: 一行 = 一次抓取的某 (路线, 去程日, 回程日, 口径) 的最低价
#    表结构 / 查询抽到 fmdb(与 Tier 2 共用同一 prices.db, source 列区分数据源)。
# ----------------------------------------------------------------------------
# ----------------------------------------------------------------------------
# 4. fast-flights 搜索封装 (自带容错解析)
#    fast-flights 3.0.2 的 parse_js 对 Google 偶发的"无价格"条目会 IndexError 整批崩
#    (price = k[1][0][1] 越界, 在无航司过滤的大结果集上必现)。这里复用其 fetch_flights_html
#    取 HTML, 但逐条 try/except 自行解析, 跳过坏条目, 同时对未来字段漂移更皮实。
# ----------------------------------------------------------------------------
def _build_query(dest, dep_date, ret_date, airlines, nonstop):
    from fast_flights import FlightQuery, Passengers, create_filter

    max_stops = 0 if nonstop else None
    flights = [
        FlightQuery(
            date=dep_date,
            from_airport=ORIGIN,
            to_airport=dest,
            airlines=airlines,
            max_stops=max_stops,
        )
    ]
    if ret_date:
        flights.append(
            FlightQuery(
                date=ret_date,
                from_airport=dest,
                to_airport=ORIGIN,
                airlines=airlines,
                max_stops=max_stops,
            )
        )
    return create_filter(
        flights=flights,
        seat="economy",
        trip="round-trip" if ret_date else "one-way",
        passengers=Passengers(adults=1),
        currency=CURRENCY,
    )


def _fetch(dest, dep_date, ret_date, airlines, nonstop):
    """返回归一化行程列表: [{price, type, airlines, dep_hm, dep_hr, plane}, ...]"""
    from fast_flights.fetcher import fetch_flights_html
    from selectolax.lexbor import LexborHTMLParser

    q = _build_query(dest, dep_date, ret_date, airlines, nonstop)
    doc = LexborHTMLParser(fetch_flights_html(q, proxy=PROXY))
    script = doc.css_first(r"script.ds\:1")
    if script is None:
        return []
    try:
        data = script.text().split("data:", 1)[1].rsplit(",", 1)[0]
    except IndexError:
        return []
    if data.endswith("errorHasStatus: true"):
        return []
    payload = json.loads(data)
    try:
        body = payload[3][0]
    except (IndexError, TypeError):
        return []
    if body is None:
        return []

    out = []
    for k in body:
        try:
            flight = k[0]
            price = k[1][0][1]  # 坏条目在此越界 -> 被 except 跳过
            if price is None:
                continue
            leg0 = flight[2][0]  # 去程首段
            t = leg0[8]  # [时, 分]
            dep_hm = dep_hr = None
            if t and len(t) >= 2:
                dep_hr = int(t[0])
                dep_hm = f"{int(t[0]):02d}:{int(t[1]):02d}"
            out.append(
                {
                    "price": int(price),
                    "type": flight[0],
                    "airlines": flight[1] or [],
                    "dep_hm": dep_hm,
                    "dep_hr": dep_hr,
                    "plane": leg0[17] if len(leg0) > 17 else None,
                }
            )
        except (IndexError, TypeError, KeyError):
            continue
    return out


def best_rt(dep_date, ret_date):
    """航司白名单 + 直飞 + 去程时间窗 的最低往返价, 跨所有目的地机场。
    -> (price, dep_hm, info) 或 None; info 形如 'ANA@HND 08:25'。"""
    best = None
    for i, dest in enumerate(RT_DESTS):
        if i:
            time.sleep(REQUEST_GAP_SEC)
        for it in _fetch(dest, dep_date, ret_date, FULLSERVICE_EFF or None, nonstop=NONSTOP_ONLY):
            hr = it["dep_hr"]
            if hr is None or not (MORNING_DEP_FROM <= hr <= MORNING_DEP_TO):
                continue
            if best is None or it["price"] < best[0]:
                carrier = ",".join(it["airlines"]) or it["type"]
                best = (it["price"], it["dep_hm"], f"{carrier}@{dest} {it['plane'] or ''}".strip())
    return best


# ----------------------------------------------------------------------------
# 5. 落库 + 告警判定
# ----------------------------------------------------------------------------
def record(con, origin, dest, dep_date, ret_date, scope, result, *,
           source=fmdb.GFLIGHTS, book_url=None, alert=True):
    price, dep_time, info = result if result else (None, None, None)
    key = (origin, dest, dep_date, ret_date, scope)
    prev = fmdb.last_price(con, key, source)
    low = fmdb.all_time_low(con, key, source)

    fmdb.insert(
        con,
        ts=dt.datetime.now().astimezone().isoformat(timespec="seconds"),  # 本地时区感知 ISO
        origin=origin,
        dest=dest,
        dep_date=dep_date,
        ret_date=ret_date,
        scope=scope,
        price=price,
        dep_time=dep_time,
        info=info,
        source=source,
    )

    src_label = "飞猪" if source == fmdb.FLIGGY else "Google"
    tag = (
        f"{src_label} {origin}->{dest} 去{dep_date}"
        + (f" 回{ret_date}" if ret_date else "")
        + f" [{scope}]"
    )
    if price is None:
        log.info("%s : 无结果/售罄", tag)
        return

    detail = f"¥{price}" + (f"  {dep_time or ''} {info or ''}".rstrip())
    log.info("%s : %s (上次 %s, 历史低 %s)", tag, detail, prev, low)

    # alert=False 时只落库落日志不报警(预留给纯参照口径)
    if not alert:
        return

    # 下单指引: 飞猪是真实可订价 -> 直接给下单短链; Google 仅参考 -> 提示去核对/比价
    if source == fmdb.FLIGGY:
        guide = f"\n飞猪可直接下单: {book_url}" if book_url else ""
    else:
        guide = "\n去各 OTA 核对真实可订价再下单 (tier2_open.py / compare.py 出比价报告)"

    if TARGET_CNY and price <= TARGET_CNY:
        prefer = f"\n回程认准 {RETURN_PREFER}" if RETURN_PREFER else ""
        notify(f"[机票] 命中目标价 {tag}", f"{detail}\n<= 目标 ¥{TARGET_CNY}{prefer}{guide}")
    elif prev is not None and price <= prev * (1 - DROP_PCT):
        notify(f"[机票] 降价 {tag}", f"{prev} -> {detail}  (跌 {(1 - price / prev) * 100:.0f}%){guide}")
    elif prev is None:
        notify(f"[机票] 首次出现可订 {tag}", f"{detail}{guide}")
    elif low is not None and price < low:
        notify(f"[机票] 历史新低 {tag}", f"{detail}  (前低 ¥{low}){guide}")


# ----------------------------------------------------------------------------
# 6. 主流程
# ----------------------------------------------------------------------------
def _return_date() -> str | None:
    return RETURN_DATE or None


def run_once():
    con = fmdb.connect(DB_PATH)
    ret_date = _return_date()
    fliggy_on = fliggy.available()  # 飞猪已启用 + flyai-cli 可用 -> 同一轮也盯飞猪真实可订价
    for i, dep_date in enumerate(OUTBOUND_DATES):
        if i:
            time.sleep(REQUEST_GAP_SEC)
        # 1) Google Flights: 航司白名单 + 直飞 + 去程时间窗 的最低往返价(跨所有目的地机场)
        try:
            record(con, ORIGIN, DEST_LABEL, dep_date, ret_date, "RT", best_rt(dep_date, ret_date))
        except Exception as e:  # noqa: BLE001
            log.error("Google RT %s 失败: %s", dep_date, e)
        # 2) 飞猪 Fliggy: 同口径的最低往返真实可订价(经官方 flyai-cli)
        if fliggy_on:
            time.sleep(REQUEST_GAP_SEC)
            try:
                fres = fliggy.best_rt(dep_date, ret_date)
                if fres.error:
                    log.warning("飞猪 RT %s 取数失败: %s", dep_date, fres.error)
                b = fres.best
                record(
                    con, ORIGIN, DEST_LABEL, dep_date, ret_date, "RT",
                    (b.price, b.dep_hm, b.info) if b else None,
                    source=fmdb.FLIGGY, book_url=(b.jump_url if b else None),
                )
            except Exception as e:  # noqa: BLE001
                log.error("飞猪 RT %s 失败: %s", dep_date, e)
    con.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="跑一轮(默认即一轮)")
    ap.parse_args()
    log.info(
        "==== flightmon run start (return=%s, fliggy=%s, lark=%s, macos=%s) ====",
        RETURN_DATE or "单程",
        fliggy.available(),
        LARK_ENABLE,
        MACOS_NOTIFY,
    )
    try:
        run_once()
    except ModuleNotFoundError:
        log.error("缺少依赖, 请先在仓库目录下: uv sync")
        raise
    log.info("==== flightmon run done ====")

#!/usr/bin/env python3
"""Tier 2 飞猪(Fliggy)真实可订价 —— 经官方 `flyai-cli`(Fliggy MCP)合规取数。

为什么是它:
  携程/飞猪/Trip 直爬都有强反爬(滑块、签名、设备指纹),无人值守稳定直爬不现实,
  破签名/破验证码还踩 2025《反不正当竞争法》第 13 条红线(见 tier2_open.py 文末注释)。
  而 alibaba-flyai 官方开源的 `flyai-cli` 是飞猪自家 MCP 网关的合法客户端 ——
  传城市/日期, 返回结构化 JSON(含真实可订价与下单短链 jumpUrl), 零反爬风险。

本模块把 `flyai search-flight` 的结果归一化成与 Tier 1(monitor_tier1.py)同口径的行程,
并套用同一套过滤(航司白名单 + 直飞 + 去程时间窗 + 指定机场),好让两边的"最低往返价"可比。

安装:  npm i -g @fly-ai/flyai-cli   (需要 node;详见 README)
配置:  config.toml 的 [tier2.flyai](见 config.example.toml),复用 [route] / [filters]。
手动:  uv run python fliggy.py                       # 用 config 默认去/回程
       uv run python fliggy.py 2026-09-05 2026-09-09  # 指定去/回程
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field

import fmconfig

log = logging.getLogger("flightmon.fliggy")

# ----------------------------------------------------------------------------
# 配置 —— 复用 [route] / [filters],新增 [tier2.flyai]
# ----------------------------------------------------------------------------
_CFG = fmconfig.load()
_route = _CFG.get("route", {})
_filters = _CFG.get("filters", {})
_fly = _CFG.get("tier2", {}).get("flyai", {})

ORIGIN = _route.get("origin", "PVG")  # 精确出发机场 IATA(后置过滤用)
DESTS = _route.get("dests", ["HND", "NRT"])  # 精确到达机场候选(后置过滤用)
DEST_LABEL = _route.get("dest_label") or "-".join(DESTS)

# 与 Tier 1 同口径的过滤项(复用 [filters])
FULLSERVICE = set(_filters.get("fullservice", []))  # 航司白名单(IATA 两字码)
EXCLUDE = set(_filters.get("exclude_airlines", []))  # 航司黑名单(IATA 两字码), 任一航段命中即排除
NONSTOP_ONLY = _filters.get("nonstop_only", True)
DEP_FROM = _filters.get("morning_dep_from", 0)  # 去程起飞时间窗(当地时, 小时, 含端点)
DEP_TO = _filters.get("morning_dep_to", 23)

# 飞猪检索参数(传给 flyai-cli)
ENABLE = _fly.get("enable", True)
CLI_BIN = _fly.get("cli_bin", "flyai")
FLY_ORIGIN = _fly.get("origin") or "上海"  # 飞猪搜索用的出发城市/机场名(城市级更全)
FLY_DEST = _fly.get("destination") or "东京"  # 飞猪搜索用的到达城市/机场名
SORT_TYPE = int(_fly.get("sort_type", 3))  # 3 = 价低→高
SEAT_CLASS = _fly.get("seat_class", "")  # 如 "经济舱";留空不限
API_KEY = _fly.get("api_key", "")  # 飞猪AI开放平台 Key;留空=体验模式(结果可能受限)
TIMEOUT = int(_fly.get("timeout_sec", 120))
# 口径对齐开关
RESTRICT_AIRPORTS = _fly.get("restrict_airports", True)  # 只统计 route.origin/dests 指定机场
MATCH_FILTERS = _fly.get("match_filters", True)  # 套用 [filters] 白名单/直飞/时间窗

# 航班号前缀 = 营销航司 IATA 两字码:"CA929"->CA "9C6217"->9C "GK036"->GK
_FLIGHTNO_RE = re.compile(r"^([0-9A-Z]{2})\d")


# ----------------------------------------------------------------------------
# 数据结构
# ----------------------------------------------------------------------------
@dataclass
class Seg:
    """一个航段(去程/回程的一程),保留完整时刻 + 机场 + 航站楼信息供报告展示。"""

    journey: str  # "去程" / "回程" / "第N程"
    carrier: str | None  # 营销航司中文名, 如 "东航"
    no: str | None  # 航班号, 如 "MU521"
    seat: str | None  # 舱位名, 如 "经济舱"
    dep_code: str | None  # 出发机场码
    dep_name: str | None  # 出发机场简称, 如 "浦东"
    dep_term: str | None  # 出发航站楼, 如 "T2"
    dep_dt: str | None  # 出发当地时间 "YYYY-MM-DD HH:MM:SS"
    arr_code: str | None  # 到达机场码
    arr_name: str | None  # 到达机场简称
    arr_term: str | None  # 到达航站楼
    arr_dt: str | None  # 到达当地时间
    duration: str | None  # 本段历时(原样, 如 "185" 或 "185分钟")


@dataclass
class Itin:
    """一条归一化往返行程(对应 flyai 返回的一个 itemList 项)。"""

    price: int  # 含税往返总价(CNY 整数)
    dep_hm: str | None  # 去程首段当地起飞 HH:MM
    dep_hr: int | None  # 去程首段当地起飞小时
    carriers: list[str | None]  # 所有航段营销航司 IATA(用于白名单判定)
    lead_name: str | None  # 去程首段营销航司中文名, 如 "国航"
    lead_no: str | None  # 去程首段航班号, 如 "CA929"
    ob_dep: str | None  # 去程出发机场码
    ob_arr: str | None  # 去程到达机场码
    rb_dep: str | None  # 回程出发机场码(单程为 None)
    rb_arr: str | None  # 回程到达机场码(单程为 None)
    nonstop: bool  # 往返各段是否都直飞
    jump_url: str | None  # 飞猪下单短链
    total_min: int | None  # 总历时(分钟)
    segs: list[Seg] = field(default_factory=list)  # 去程 + 回程所有航段的完整信息
    raw: dict = field(repr=False, default_factory=dict)  # 原始 item(报告取详情用)

    @property
    def info(self) -> str:
        """与 Tier 1 同风格的简述: '国航 CA929@NRT'。"""
        carrier = " ".join(x for x in (self.lead_name, self.lead_no) if x)
        return f"{carrier}@{self.ob_arr}".strip() if self.ob_arr else carrier


@dataclass
class FliggyResult:
    """一次 best_rt 的结果: 过滤后的候选、最优项、平台提示与错误。"""

    dep_date: str
    ret_date: str | None
    items: list[Itin] = field(default_factory=list)  # 通过口径过滤的候选(按价升序)
    best: Itin | None = None  # 最低价候选
    raw_count: int = 0  # 飞猪原始返回条数(过滤前)
    system_message: str = ""  # 平台提示(如体验模式)
    trial: bool = False  # 是否体验模式(无 API Key)
    error: str = ""  # 取数失败原因(非空即失败)


# ----------------------------------------------------------------------------
# flyai-cli 调用 + 解析
# ----------------------------------------------------------------------------
def available() -> bool:
    """flyai-cli 是否可用(已启用 + 可执行存在)。"""
    return bool(ENABLE) and shutil.which(CLI_BIN) is not None


def _iata(flight_no: str | None) -> str | None:
    m = _FLIGHTNO_RE.match((flight_no or "").upper())
    return m.group(1) if m else None


def _to_int(x) -> int | None:
    try:
        return int(round(float(str(x))))
    except (TypeError, ValueError):
        return None


def _run(dep: str, ret: str | None) -> dict:
    """调 flyai-cli search-flight, 返回解析后的 JSON dict。失败抛 RuntimeError。"""
    args = [CLI_BIN, "search-flight", "--origin", FLY_ORIGIN, "--destination", FLY_DEST,
            "--dep-date", dep]
    if ret:
        args += ["--back-date", ret]
    if NONSTOP_ONLY and MATCH_FILTERS:
        args += ["--journey-type", "1"]  # 1 = 直飞
    args += ["--sort-type", str(SORT_TYPE)]
    if SEAT_CLASS:
        args += ["--seat-class-name", SEAT_CLASS]

    env = os.environ.copy()
    if API_KEY:
        env["FLYAI_API_KEY"] = API_KEY  # 尽力传 Key;flyai 也支持 `flyai config set`

    r = subprocess.run(args, capture_output=True, text=True, timeout=TIMEOUT, env=env, check=False)
    if r.returncode != 0:
        raise RuntimeError(f"flyai-cli rc={r.returncode}: {(r.stderr or r.stdout or '').strip()[:200]}")
    out = (r.stdout or "").strip()
    if not out:
        raise RuntimeError("flyai-cli 空输出(可能限流/无网络)")
    # flyai 输出单行 JSON 到 stdout;保险起见取最后一个以 '{' 开头的行
    data = None
    for line in reversed(out.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            data = json.loads(line)
            break
    if data is None:
        data = json.loads(out)
    # 守一手:非对象 JSON(数组/null/标量)也归到"失败"而非让上层 .get() 崩
    if not isinstance(data, dict):
        raise RuntimeError("flyai-cli 返回非对象 JSON(意外的输出格式)")
    return data


def _normalize(item: dict) -> Itin | None:
    """把一个 itemList 项归一化成 Itin;字段缺失/价格无效则返回 None。"""
    journeys = item.get("journeys") or []
    if not journeys:
        return None
    price = _to_int(item.get("ticketPrice"))
    if price is None:
        return None

    ob_segs = journeys[0].get("segments") or []
    if not ob_segs:
        return None
    lead = ob_segs[0]
    dep_dt = lead.get("depDateTime") or ""  # "2026-09-05 02:15:00"
    dep_hm = dep_hr = None
    if " " in dep_dt:
        hms = dep_dt.split(" ", 1)[1]
        dep_hm = hms[:5]
        try:
            dep_hr = int(hms[:2])
        except ValueError:
            dep_hr = None

    carriers: list[str | None] = []
    segs_full: list[Seg] = []
    nonstop = True
    for ji, j in enumerate(journeys):
        segs = j.get("segments") or []
        if len(segs) != 1:
            nonstop = False
        jlabel = "去程" if ji == 0 else ("回程" if ji == 1 else f"第{ji + 1}程")
        for s in segs:
            carriers.append(_iata(s.get("marketingTransportNo")))
            segs_full.append(
                Seg(
                    journey=jlabel,
                    carrier=s.get("marketingTransportName"),
                    no=s.get("marketingTransportNo"),
                    seat=s.get("seatClassName"),
                    dep_code=s.get("depStationCode"),
                    dep_name=s.get("depStationShortName") or s.get("depStationName"),
                    dep_term=s.get("depTerm"),
                    dep_dt=s.get("depDateTime"),
                    arr_code=s.get("arrStationCode"),
                    arr_name=s.get("arrStationShortName") or s.get("arrStationName"),
                    arr_term=s.get("arrTerm"),
                    arr_dt=s.get("arrDateTime"),
                    duration=s.get("duration"),
                )
            )

    # 回程(往返才有):取回程首段出发机场与末段到达机场
    rb_dep = rb_arr = None
    if len(journeys) >= 2:
        rb_segs = journeys[1].get("segments") or []
        if rb_segs:
            rb_dep = rb_segs[0].get("depStationCode")
            rb_arr = rb_segs[-1].get("arrStationCode")

    return Itin(
        price=price,
        dep_hm=dep_hm,
        dep_hr=dep_hr,
        carriers=carriers,
        lead_name=lead.get("marketingTransportName"),
        lead_no=lead.get("marketingTransportNo"),
        ob_dep=lead.get("depStationCode"),
        ob_arr=ob_segs[-1].get("arrStationCode"),
        rb_dep=rb_dep,
        rb_arr=rb_arr,
        nonstop=nonstop,
        segs=segs_full,
        jump_url=item.get("jumpUrl"),
        total_min=_to_int(item.get("totalDuration")),
        raw=item,
    )


def _passes(it: Itin) -> bool:
    """是否满足与 Tier 1 同口径的过滤。"""
    # 黑名单:任一航段(去/回程)命中即排除。始终生效(与 match_filters / 白名单是否设置无关)。
    if EXCLUDE and any(c in EXCLUDE for c in it.carriers):
        return False
    if MATCH_FILTERS:
        if NONSTOP_ONLY and not it.nonstop:
            return False
        if FULLSERVICE:
            cs = it.carriers
            if not cs or any(c is None or c not in FULLSERVICE for c in cs):
                return False
        if it.dep_hr is None or not (DEP_FROM <= it.dep_hr <= DEP_TO):
            return False
    if RESTRICT_AIRPORTS:
        dests = set(DESTS)
        # 去程必须 ORIGIN→某 DEST
        if it.ob_dep != ORIGIN or it.ob_arr not in dests:
            return False
        # 回程(往返才有)必须 某 DEST→ORIGIN —— 否则像 "回程落到 SHA 而非 PVG" 的票
        # 与 Tier 1(严格 PVG↔东京)口径不符, 会让比价虚高/虚低。两端东京机场可不同(同属东京)。
        if it.rb_dep is not None and (it.rb_dep not in dests or it.rb_arr != ORIGIN):
            return False
    return True


def best_rt(dep_date: str, ret_date: str | None) -> FliggyResult:
    """飞猪真实可订价里, 与 Tier 1 同口径的最低往返价。"""
    res = FliggyResult(dep_date=dep_date, ret_date=ret_date)
    if not available():
        res.error = "flyai-cli 不可用(未启用或未安装: npm i -g @fly-ai/flyai-cli)"
        return res
    try:
        data = _run(dep_date, ret_date)
    except Exception as e:  # noqa: BLE001
        res.error = str(e)
        return res

    res.system_message = (data.get("systemMessage") or "").strip()
    res.trial = "体验模式" in res.system_message or "trial" in res.system_message.lower()
    if data.get("status") not in (0, None):
        res.error = f"flyai status={data.get('status')} message={data.get('message')}"
        return res

    raw_items = ((data.get("data") or {}).get("itemList")) or []
    res.raw_count = len(raw_items)
    cand = [it for it in (_normalize(x) for x in raw_items) if it and _passes(it)]
    cand.sort(key=lambda it: it.price)
    res.items = cand
    res.best = cand[0] if cand else None
    return res


def match_outbound(items: list[Itin], dep_hm: str | None, arr: str | None) -> Itin | None:
    """在候选里找"同一去程航班"(去程起飞时刻 + 到达机场都吻合)的最低价行程。
    航司无关(只认时刻 + 机场, 一天里这班基本唯一), 用于和 Tier 1 跟踪的那班做同班比价。"""
    if not dep_hm:
        return None
    same = [it for it in items if it.dep_hm == dep_hm and (arr is None or it.ob_arr == arr)]
    return min(same, key=lambda it: it.price) if same else None


# ----------------------------------------------------------------------------
# CLI: 手动看飞猪当前真实可订价(过滤后)
# ----------------------------------------------------------------------------
def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    dep = argv[0] if len(argv) >= 1 else (_route.get("outbound_dates") or [""])[0]
    ret = argv[1] if len(argv) >= 2 else _route.get("return_date", "")
    if not dep:
        print("没有去程日期:命令行传入, 或在 config.toml 的 route.outbound_dates 里填。")
        return 2
    if not available():
        print("flyai-cli 不可用。安装: npm i -g @fly-ai/flyai-cli;或把 [tier2.flyai].enable 设 true。")
        return 2

    print(f"飞猪 Fliggy 真实可订价 | {FLY_ORIGIN}→{FLY_DEST} 去 {dep}{(' 回 ' + ret) if ret else ''}")
    print(f"口径: 白名单={'/'.join(sorted(FULLSERVICE)) or '不限'} 黑名单={'/'.join(sorted(EXCLUDE)) or '无'} "
          f"直飞={NONSTOP_ONLY} 去程窗={DEP_FROM}-{DEP_TO} "
          f"限机场={RESTRICT_AIRPORTS and f'{ORIGIN}->{DESTS}' or '不限'}\n")

    res = best_rt(dep, ret or None)
    if res.error:
        print(f"⚠️  取数失败: {res.error}")
        return 1
    print(f"飞猪原始返回 {res.raw_count} 条, 过滤后 {len(res.items)} 条符合口径:")
    for it in res.items[:10]:
        print(f"  ¥{it.price:<6} {it.dep_hm or '--:--'}  {it.info}  历时{it.total_min or '?'}分")
    if res.best:
        b = res.best
        print(f"\n✅ 最低: ¥{b.price}  {b.dep_hm} {b.info}")
        if b.jump_url:
            print(f"   下单: {b.jump_url}")
    else:
        print("\n(无符合口径的航班 —— 可放宽 [filters] 或把 [tier2.flyai].match_filters 设 false)")
    if res.trial:
        print(f"\nℹ️  {res.system_message}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

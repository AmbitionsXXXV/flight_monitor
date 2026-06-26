#!/usr/bin/env python3
"""比价 + 报告 —— Tier 1(Google Flights)对 Tier 2(飞猪 Fliggy 真实可订价)。

对 config 里每个 (去程日, 回程日) 同口径地取两边的最低往返价:
  - Google Flights:读 prices.db 里 monitor_tier1.py 最近落库的价(免费盯价口径)。
  - 飞猪 Fliggy   :经 flyai-cli 实时取真实可订价(见 fliggy.py),并落库留历史。

然后渲染三种"展示":
  1) 终端彩色对比表(一眼看谁更便宜、差多少);
  2) 自包含 HTML 报告(reports/compare-*.html,默认用浏览器打开)—— 卡片式、带下单短链;
  3) Markdown 报告(reports/compare-*.md,便于贴飞书/留档)。
可选 --lark 把摘要私聊推给你。

用法:
  uv run python compare.py                          # 用 config 默认去/回程, 出报告并打开
  uv run python compare.py 2026-09-05 2026-09-09    # 指定去/回程
  uv run python compare.py --no-open                # 只出文件不自动打开浏览器
  uv run python compare.py --no-fliggy              # 不联网, 仅用 DB 里已存的飞猪历史
  uv run python compare.py --lark                   # 额外把摘要私聊推给你(飞书)
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import logging
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import fliggy
import fmconfig
import fmdb
import fmnotify

log = logging.getLogger("flightmon.compare")

HERE = Path(__file__).resolve().parent
DB_PATH = HERE / "prices.db"
REPORTS_DIR = HERE / "reports"

_CFG = fmconfig.load()
_route = _CFG.get("route", {})
_filters = _CFG.get("filters", {})

ORIGIN = _route.get("origin", "PVG")
DESTS = _route.get("dests", ["HND", "NRT"])
DEST_LABEL = _route.get("dest_label") or "-".join(DESTS)
OUTBOUND_DATES = _route.get("outbound_dates", [])
RETURN_DATE = _route.get("return_date", "")
RETURN_PREFER = _route.get("return_prefer", "")
CURRENCY = _route.get("currency", "CNY")
REQUEST_GAP_SEC = _CFG.get("alerts", {}).get("request_gap_sec", 3)

# 口径描述(给报告抬头用)
FULLSERVICE = _filters.get("fullservice", [])
EXCLUDE = _filters.get("exclude_airlines", [])
NONSTOP_ONLY = _filters.get("nonstop_only", True)
DEP_FROM = _filters.get("morning_dep_from", 0)
DEP_TO = _filters.get("morning_dep_to", 23)


# ----------------------------------------------------------------------------
# 比价数据
# ----------------------------------------------------------------------------
@dataclass
class Lane:
    """一个 (去程日, 回程日) 的两边比价。

    比价口径:**优先同班** —— 拿 Tier 1 跟踪的那班(g_time + g_arr)去飞猪找同一航班(`f_same`)
    做头条价差;飞猪上若另有更便宜的航班(`f_best`),作为"更优建议"单列。
    """

    dep: str
    ret: str | None
    g_price: int | None = None  # Google 最近价(其跟踪的最低价航班)
    g_time: str | None = None  # 该航班去程起飞 HH:MM
    g_info: str | None = None
    g_arr: str | None = None  # 该航班去程到达机场(从 info 解析, 用于同班匹配)
    g_ts: str | None = None  # Google 价的抓取时间
    g_low: int | None = None  # Google 历史低
    f_res: fliggy.FliggyResult | None = None  # 飞猪实时结果
    f_low: int | None = None  # 飞猪历史低
    f_same: fliggy.Itin | None = (
        None  # 飞猪上与 Google 同一航班(同去程时刻 + 到达机场)的价
    )

    @property
    def f_best(self) -> fliggy.Itin | None:
        """飞猪整体最低(可能是另一更便宜航班 → 用于"更优建议")。"""
        return self.f_res.best if self.f_res else None

    @property
    def f_cmp(self) -> fliggy.Itin | None:
        """头条比价用的飞猪航班:优先同班, 没匹配到才退回整体最低。"""
        return self.f_same or self.f_best

    @property
    def same_matched(self) -> bool:
        """头条比价是否为"同一航班"(否则是飞猪最低价的近似对比)。"""
        return self.f_same is not None

    @property
    def f_price(self) -> int | None:
        return self.f_cmp.price if self.f_cmp else None

    @property
    def delta(self) -> int | None:
        """飞猪(头条航班) − Google(负数 = 飞猪更便宜)。"""
        if self.g_price is None or self.f_price is None:
            return None
        return self.f_price - self.g_price

    @property
    def delta_pct(self) -> float | None:
        if self.delta is None or not self.g_price:
            return None
        return self.delta / self.g_price * 100

    @property
    def cheaper(self) -> str | None:
        """'F' 飞猪更便宜 / 'G' Google 更便宜 / 'TIE' / None 数据不全。"""
        if self.g_price is None or self.f_price is None:
            return None
        if self.f_price < self.g_price:
            return "F"
        if self.g_price < self.f_price:
            return "G"
        return "TIE"

    @property
    def suggestion(self) -> fliggy.Itin | None:
        """飞猪上比"头条比价航班"更便宜的另一航班;没有则 None。"""
        b = self.f_best
        if b is None or self.f_cmp is None or b is self.f_cmp:
            return None
        return b if b.price < self.f_cmp.price else None

    @property
    def best_price(self) -> int | None:
        """这条 lane 真正能订到的最低价(Google 与飞猪整体最低里取小)。"""
        fb = self.f_best
        ps = [p for p in (self.g_price, fb.price if fb else None) if p is not None]
        return min(ps) if ps else None


def _now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _g_arr(info: str | None) -> str | None:
    """从 Google 的 info('ANA@HND Boeing 767')解析去程到达机场码('HND')。"""
    if not info or "@" not in info:
        return None
    tail = info.split("@", 1)[1].strip()
    return tail.split()[0] if tail else None


def _fmt_dt(s: str | None) -> str:
    """'2026-09-05 11:45:00' -> '09-05 11:45'。"""
    if not s:
        return ""
    try:
        d, t = s.split(" ", 1)
        return f"{d[5:]} {t[:5]}"
    except ValueError:
        return s


def _fmt_dur(x) -> str:
    """'185' / '185分钟' -> '3h05m'。"""
    digits = "".join(ch for ch in str(x or "") if ch.isdigit())
    if not digits:
        return ""
    h, m = divmod(int(digits), 60)
    return f"{h}h{m:02d}m" if h else f"{m}m"


def _seg_port(code: str | None, name: str | None, term: str | None) -> str:
    """'PVG 浦东 T2'(缺项自动省略)。"""
    return " ".join(x for x in (code, name, term) if x)


def _legs_html(itin: fliggy.Itin) -> str:
    """飞猪行程的去程 + 回程完整明细(时刻 + 机场 + 航站楼)。"""
    e = html.escape
    if not itin.segs:
        return f'<div class="detail">{e(itin.info)} {e(itin.dep_hm or "")}</div>'
    rows = []
    for s in itin.segs:
        head = " ".join(x for x in (s.journey, s.carrier, s.no, s.seat) if x)
        dep = f"{_fmt_dt(s.dep_dt)} {_seg_port(s.dep_code, s.dep_name, s.dep_term)}".strip()
        arr = f"{_fmt_dt(s.arr_dt)} {_seg_port(s.arr_code, s.arr_name, s.arr_term)}".strip()
        dur = _fmt_dur(s.duration)
        rows.append(
            f'<div class="leg"><span class="leg-j">{e(head)}</span>'
            f'<span class="leg-r">{e(dep)} → {e(arr)}{(" · " + dur) if dur else ""}</span></div>'
        )
    return '<div class="legs">' + "".join(rows) + "</div>"


def _legs_lines(itin: fliggy.Itin, indent: str = "      ") -> list[str]:
    """飞猪行程去/回程明细的纯文本行(终端/Markdown 用)。"""
    out = []
    for s in itin.segs:
        head = " ".join(x for x in (s.journey, s.carrier, s.no) if x)
        dep = f"{_fmt_dt(s.dep_dt)} {_seg_port(s.dep_code, s.dep_name, s.dep_term)}".strip()
        arr = f"{_fmt_dt(s.arr_dt)} {_seg_port(s.arr_code, s.arr_name, s.arr_term)}".strip()
        dur = _fmt_dur(s.duration)
        out.append(f"{indent}{head}: {dep} → {arr}{(' · ' + dur) if dur else ''}")
    return out


def gather(
    dep_dates: list[str], ret_date: str | None, *, use_fliggy: bool
) -> list[Lane]:
    """对每个去程日, 取 Google(DB)与飞猪(实时)两边的最低往返价。"""
    con = fmdb.connect(DB_PATH)
    lanes: list[Lane] = []
    for i, dep in enumerate(dep_dates):
        key = (ORIGIN, DEST_LABEL, dep, ret_date, "RT")
        lane = Lane(dep=dep, ret=ret_date)

        # 只取最近一条"有价"的 Google 行:一次瞬时售罄(price=NULL)不该把有效价从比价里抹掉
        g_row = fmdb.latest_row(con, key, fmdb.GFLIGHTS, non_null=True)
        if g_row:
            lane.g_ts, lane.g_price, lane.g_time, lane.g_info = g_row
            lane.g_arr = _g_arr(lane.g_info)
        lane.g_low = fmdb.all_time_low(con, key, fmdb.GFLIGHTS)

        if use_fliggy and fliggy.available():
            if i:
                time.sleep(REQUEST_GAP_SEC)  # 别把飞猪请求打太密
            res = fliggy.best_rt(dep, ret_date)
            lane.f_res = res
            # 优先同班比价:拿 Google 跟踪的那班(去程时刻 + 到达机场)去飞猪找同一航班
            lane.f_same = fliggy.match_outbound(res.items, lane.g_time, lane.g_arr)
            if res.best:  # 落库留历史(给飞猪也攒"历史低")
                fmdb.insert(
                    con,
                    ts=_now_iso(),
                    origin=ORIGIN,
                    dest=DEST_LABEL,
                    dep_date=dep,
                    ret_date=ret_date,
                    scope="RT",
                    price=res.best.price,
                    dep_time=res.best.dep_hm,
                    info=res.best.info,
                    source=fmdb.FLIGGY,
                )
            if res.error:
                log.warning("飞猪取数失败 %s: %s", dep, res.error)
        elif use_fliggy:
            lane.f_res = fliggy.FliggyResult(
                dep_date=dep,
                ret_date=ret_date,
                error="flyai-cli 不可用(未启用或未安装: npm i -g @fly-ai/flyai-cli)",
            )
        lane.f_low = fmdb.all_time_low(con, key, fmdb.FLIGGY)
        lanes.append(lane)
    con.close()
    return lanes


# ----------------------------------------------------------------------------
# 公共小工具
# ----------------------------------------------------------------------------
def _sym() -> str:
    return "¥" if CURRENCY == "CNY" else f"{CURRENCY} "


def _money(p: int | None) -> str:
    return f"{_sym()}{p}" if p is not None else "—"


def _trial_msg(lanes: list[Lane]) -> str:
    for ln in lanes:
        if ln.f_res and ln.f_res.trial and ln.f_res.system_message:
            return ln.f_res.system_message
    return ""


def _caliber() -> str:
    air = "/".join(FULLSERVICE) if FULLSERVICE else "不限航司"
    win = (
        f"{DEP_FROM:02d}-{DEP_TO:02d}时"
        if (DEP_FROM, DEP_TO) != (0, 23)
        else "不限时段"
    )
    ban = f" · 黑名单 {'/'.join(EXCLUDE)}" if EXCLUDE else ""
    return f"{'仅直飞' if NONSTOP_ONLY else '含中转'} · 去程{win} · {air}{ban}"


# ----------------------------------------------------------------------------
# 1) 终端表
# ----------------------------------------------------------------------------
def render_terminal(lanes: list[Lane], *, color: bool) -> str:
    def c(code: str, s: str) -> str:
        return f"\033[{code}m{s}\033[0m" if color else s

    sym = _sym()
    out: list[str] = []
    out.append(c("1", f"✈  比价 {ORIGIN}→{DEST_LABEL}  回 {RETURN_DATE or '单程'}"))
    out.append(c("2", f"   口径: {_caliber()}  ·  比价优先同班次"))
    out.append("")
    header = (
        f"  {'去程日':<12}{'Google':>10}{'飞猪同班':>14}{'差价':>10}   {'对比':<6}更省"
    )
    out.append(c("1", header))
    out.append("  " + "─" * (len(header) + 6))
    for ln in lanes:
        g = _money(ln.g_price)
        f = _money(ln.f_price)
        kind = "同班" if ln.same_matched else ("最低" if ln.f_cmp else "—")
        if ln.delta is None:
            delta = "—"
            mark = c("2", "数据不全")
        else:
            sign = "−" if ln.delta < 0 else ("+" if ln.delta > 0 else "±")
            delta = f"{sign}{sym}{abs(ln.delta)}"
            if ln.cheaper == "F":
                delta = c("32", delta)
                mark = c("32", f"飞猪省{abs(ln.delta_pct):.0f}%")
            elif ln.cheaper == "G":
                delta = c("33", delta)
                mark = c("33", f"Google省{abs(ln.delta_pct):.0f}%")
            else:
                mark = c("2", "持平")
        out.append(f"  {ln.dep:<12}{g:>10}{f:>14}{delta:>16}   {kind:<6}{mark}")
        # 飞猪头条航班的去/回程完整明细
        if ln.f_cmp and ln.f_cmp.segs:
            for line in _legs_lines(ln.f_cmp, indent="     飞猪 "):
                out.append(c("2", line))
        # 更优建议:飞猪上另有更便宜的航班
        sg = ln.suggestion
        if sg:
            save = (ln.f_cmp.price - sg.price) if ln.f_cmp else 0
            out.append(
                c("36", f"     💡 飞猪更优 {sym}{sg.price} (比同班省{sym}{save}):")
            )
            for line in _legs_lines(sg, indent="        "):
                out.append(c("36", line))
            if sg.jump_url:
                out.append(c("4", f"        下单: {sg.jump_url}"))
    out.append("")

    # 总结:全局最优
    best = _overall_best(lanes)
    if best:
        ln, src = best
        label = "飞猪 Fliggy" if src == "F" else "Google Flights"
        line = f"🏆 最优: {ln.dep} {label} {_money(ln.best_price)}"
        if src == "F" and ln.f_best:
            line += f"  ({ln.f_best.info} {ln.f_best.dep_hm or ''})".rstrip()
            if ln.f_best.jump_url:
                out.append(c("1", line))
                out.append(c("4", f"   下单: {ln.f_best.jump_url}"))
            else:
                out.append(c("1", line))
        else:
            out.append(c("1", line))
    tm = _trial_msg(lanes)
    if tm:
        out.append(c("2", f"ℹ  {tm}"))
    return "\n".join(out)


def _overall_best(lanes: list[Lane]) -> tuple[Lane, str] | None:
    """全行程真正能订到的最低价(飞猪侧用整体最低 f_best, 不限同班)。"""
    best: tuple[Lane, str] | None = None
    best_p = None
    for ln in lanes:
        fb = ln.f_best
        for p, src in ((ln.g_price, "G"), (fb.price if fb else None, "F")):
            if p is not None and (best_p is None or p < best_p):
                best_p, best = p, (ln, src)
    return best


# ----------------------------------------------------------------------------
# 2) HTML 报告(自包含, 可直接浏览器打开)
# ----------------------------------------------------------------------------
def render_html(lanes: list[Lane]) -> str:
    e = html.escape
    sym = _sym()
    gen = dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z")
    trial = _trial_msg(lanes)
    best = _overall_best(lanes)

    # —— 摘要 banner
    if best:
        ln, src = best
        src_label = "飞猪 Fliggy" if src == "F" else "Google Flights"
        sub = f"{e(ln.dep)} 去程 · {e(src_label)}"
        if src == "F" and ln.f_best:
            sub += f" · {e(ln.f_best.info)} {e(ln.f_best.dep_hm or '')}"
        banner = f"""
        <div class="hero">
          <div class="hero-label">全行程最优往返价</div>
          <div class="hero-price">{sym}{ln.best_price}</div>
          <div class="hero-sub">{sub}</div>
        </div>"""
    else:
        banner = '<div class="hero"><div class="hero-sub">暂无可比数据</div></div>'

    # —— 每个去程日一张卡
    cards = []
    for ln in lanes:
        cards.append(_html_card(ln))
    cards_html = "\n".join(cards)

    trial_html = f'<div class="trial">ℹ️ {e(trial)}</div>' if trial else ""

    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>flightmon 比价 · {e(ORIGIN)}→{e(DEST_LABEL)}</title>
<style>
  :root {{
    --bg:#0b1020; --card:#151b30; --card2:#1b2238; --line:#2a3350;
    --fg:#e8edf7; --muted:#8b97b5; --accent:#5b8cff;
    --win:#2ec36b; --lose:#f0a93b; --pill:#222c47;
  }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:linear-gradient(160deg,#0b1020,#0e1530 60%,#0b1020);
    color:var(--fg); font:15px/1.5 -apple-system,BlinkMacSystemFont,"PingFang SC","Segoe UI",sans-serif;
    -webkit-font-smoothing:antialiased; padding:32px 20px 56px; }}
  .wrap {{ max-width:920px; margin:0 auto; }}
  header h1 {{ font-size:22px; margin:0 0 4px; letter-spacing:.3px; }}
  header .meta {{ color:var(--muted); font-size:13px; }}
  header .caliber {{ margin-top:10px; display:inline-block; background:var(--pill);
    border:1px solid var(--line); color:#cdd7f0; padding:5px 12px; border-radius:999px; font-size:12.5px; }}
  .hero {{ margin:22px 0 8px; padding:22px 24px; border-radius:18px;
    background:linear-gradient(135deg,#22305c,#161d33); border:1px solid var(--line);
    box-shadow:0 10px 30px rgba(0,0,0,.35); }}
  .hero-label {{ color:#a9b8e0; font-size:13px; letter-spacing:.4px; text-transform:uppercase; }}
  .hero-price {{ font-size:42px; font-weight:800; margin:4px 0 2px;
    background:linear-gradient(90deg,#8fb3ff,#5b8cff); -webkit-background-clip:text;
    background-clip:text; color:transparent; }}
  .hero-sub {{ color:var(--muted); font-size:14px; }}
  .grid {{ display:grid; gap:14px; margin-top:16px; }}
  .card {{ background:var(--card); border:1px solid var(--line); border-radius:16px;
    overflow:hidden; box-shadow:0 6px 18px rgba(0,0,0,.25); }}
  .card-head {{ display:flex; align-items:center; justify-content:space-between;
    padding:14px 18px; border-bottom:1px solid var(--line); background:var(--card2); }}
  .card-head .date {{ font-weight:700; font-size:16px; }}
  .card-head .ret {{ color:var(--muted); font-size:12.5px; margin-left:8px; }}
  .verdict {{ font-size:12.5px; font-weight:700; padding:5px 11px; border-radius:999px; }}
  .verdict.F {{ color:#0a2417; background:var(--win); }}
  .verdict.G {{ color:#2a1c05; background:var(--lose); }}
  .verdict.TIE,.verdict.NA {{ color:#cdd7f0; background:var(--pill); }}
  .cols {{ display:grid; grid-template-columns:1fr 1fr; gap:1px; background:var(--line); }}
  .col {{ background:var(--card); padding:16px 18px; }}
  .col .src {{ color:var(--muted); font-size:12.5px; display:flex; align-items:center; gap:7px; }}
  .col .src .dot {{ width:8px; height:8px; border-radius:50%; }}
  .dot.g {{ background:#8fb3ff; }} .dot.f {{ background:#ff8f6b; }}
  .col .price {{ font-size:28px; font-weight:800; margin:6px 0 2px; }}
  .col.win .price {{ color:var(--win); }}
  .col .detail {{ color:#c3cce6; font-size:13px; }}
  .col .hist {{ color:var(--muted); font-size:12px; margin-top:6px; }}
  .col .na {{ color:var(--muted); font-size:14px; margin:10px 0; }}
  .book {{ display:inline-block; margin-top:10px; padding:7px 14px; border-radius:10px;
    background:linear-gradient(135deg,#5b8cff,#3f6fe0); color:#fff; text-decoration:none;
    font-size:13px; font-weight:600; }}
  .book:hover {{ filter:brightness(1.08); }}
  .delta {{ padding:10px 18px; font-size:13px; color:#c3cce6; border-top:1px solid var(--line);
    background:var(--card2); }}
  .delta b.win {{ color:var(--win); }} .delta b.lose {{ color:var(--lose); }}
  .legs {{ margin:6px 0 2px; display:flex; flex-direction:column; gap:7px; }}
  .leg {{ font-size:12.5px; line-height:1.45; }}
  .leg .leg-j {{ color:#9fb4e6; font-weight:600; }}
  .leg .leg-r {{ color:#c7d0e8; display:block; margin-top:1px; }}
  .col .tag {{ margin-left:auto; font-size:11px; padding:2px 8px; border-radius:999px;
    background:var(--pill); color:#aebbe0; border:1px solid var(--line); }}
  .col .tag.same {{ color:#bfe8cf; background:rgba(46,195,107,.12); border-color:rgba(46,195,107,.4); }}
  .tip {{ padding:11px 18px; font-size:13px; color:#cfe8ff; border-top:1px solid var(--line);
    background:rgba(91,140,255,.10); display:flex; align-items:center; gap:10px; flex-wrap:wrap; }}
  .tip .book {{ margin-top:0; padding:5px 11px; font-size:12px; }}
  .trial {{ margin-top:18px; padding:12px 16px; border-radius:12px; font-size:13px;
    color:#ffe2b0; background:rgba(240,169,59,.10); border:1px solid rgba(240,169,59,.35); }}
  footer {{ margin-top:26px; color:var(--muted); font-size:12px; line-height:1.7; }}
  footer .brand {{ color:#9fb4e6; }}
  a {{ color:var(--accent); }}
</style></head>
<body><div class="wrap">
  <header>
    <h1>✈️ flightmon 比价 · {e(ORIGIN)} → {e(DEST_LABEL)}</h1>
    <div class="meta">回程 {e(RETURN_DATE or "单程")}{(" · 认准 " + e(RETURN_PREFER)) if RETURN_PREFER else ""} · 生成于 {e(gen)}</div>
    <div class="caliber">同口径: {e(_caliber())}</div>
  </header>
  {banner}
  <div class="grid">
  {cards_html}
  </div>
  {trial_html}
  <footer>
    数据源: <b>Google Flights</b>(Tier 1 免费盯价口径, 取自本地 prices.db)
    对 <b>飞猪 Fliggy</b>(Tier 2 经官方 flyai-cli 实时取真实可订价)。
    两边均按上方同口径过滤后取最低<b>往返</b>价, 力求可比。<br>
    <span class="brand">Based on fly.ai real-time results</span> ·
    飞猪价为合规取数(官方 MCP, 不爬不破签名)· 下单前请在飞猪页面再核对含税总价与退改签条款。
  </footer>
</div></body></html>"""


def _html_card(ln: Lane) -> str:
    e = html.escape
    sym = _sym()
    cheaper = ln.cheaper
    verdict_cls = cheaper or "NA"
    verdict_txt = {
        "F": f"飞猪更便宜 {sym}{abs(ln.delta)}"
        if ln.delta is not None
        else "飞猪更便宜",
        "G": f"Google 更便宜 {sym}{abs(ln.delta)}"
        if ln.delta is not None
        else "Google 更便宜",
        "TIE": "两边持平",
        "NA": "数据不全",
    }[verdict_cls]

    # Google 列
    g_win = "win" if cheaper == "G" else ""
    if ln.g_price is not None:
        g_detail = " ".join(x for x in (ln.g_time, ln.g_info) if x)
        g_hist = f"历史低 {sym}{ln.g_low}" if ln.g_low is not None else ""
        if ln.g_ts:
            g_hist += (
                f"{' · ' if g_hist else ''}更新于 {e(ln.g_ts[:16].replace('T', ' '))}"
            )
        g_body = f"""
          <div class="price">{sym}{ln.g_price}</div>
          <div class="legs"><div class="leg">
            <span class="leg-j">去程(免费盯价基准)</span>
            <span class="leg-r">{e(g_detail) or "&nbsp;"}</span>
          </div></div>
          <div class="hist">{g_hist} · 回程明细见飞猪侧</div>"""
    else:
        g_body = (
            '<div class="na">prices.db 暂无此口径价<br>(先跑 monitor_tier1.py)</div>'
        )

    # 飞猪列(头条用同班价 f_cmp:同班优先, 没匹配到才退回整体最低)
    f_win = "win" if cheaper == "F" else ""
    fc = ln.f_cmp
    if fc is not None:
        tag = (
            '<span class="tag same">同班次</span>'
            if ln.same_matched
            else '<span class="tag">飞猪最低·非同班</span>'
        )
        f_hist = f"历史低 {sym}{ln.f_low}" if ln.f_low is not None else ""
        book = (
            f'<a class="book" href="{e(fc.jump_url)}" target="_blank">飞猪下单 →</a>'
            if fc.jump_url
            else ""
        )
        f_body = f"""
          <div class="price">{sym}{fc.price}</div>
          {_legs_html(fc)}
          <div class="hist">{f_hist}</div>
          {book}"""
    elif ln.f_res and ln.f_res.error:
        tag = ""
        f_body = f'<div class="na">{e(ln.f_res.error)}</div>'
    elif ln.f_res is not None:
        tag = ""
        f_body = '<div class="na">无符合口径的航班</div>'
    else:
        tag = ""
        f_body = '<div class="na">未查询飞猪</div>'

    # 差价行(同班 or 近似)
    if ln.delta is not None and ln.delta != 0:
        side = "win" if cheaper == "F" else "lose"
        word = "飞猪便宜" if cheaper == "F" else "飞猪贵"
        basis = "同班" if ln.same_matched else "最低价"
        delta_row = (
            f'<div class="delta">飞猪 vs Google({basis}): <b class="{side}">{word} '
            f"{sym}{abs(ln.delta)} ({abs(ln.delta_pct):.1f}%)</b></div>"
        )
    elif ln.delta == 0:
        delta_row = '<div class="delta">飞猪 vs Google(同班): 持平</div>'
    else:
        delta_row = ""

    # 更优建议行:飞猪上另有更便宜的航班
    sg = ln.suggestion
    if sg is not None:
        save = (ln.f_cmp.price - sg.price) if ln.f_cmp else 0
        sg_book = (
            f'<a class="book" href="{e(sg.jump_url)}" target="_blank">下单 →</a>'
            if sg.jump_url
            else ""
        )
        tip_row = (
            f'<div class="tip">💡 飞猪更优航班: <b>{e(sg.info)} {e(sg.dep_hm or "")}</b> '
            f'{sym}{sg.price} <span style="color:var(--win)">(比同班省 {sym}{save})</span>{sg_book}</div>'
        )
    else:
        tip_row = ""

    return f"""
    <div class="card">
      <div class="card-head">
        <div><span class="date">去 {e(ln.dep)}</span><span class="ret">回 {e(ln.ret or "单程")}</span></div>
        <div class="verdict {verdict_cls}">{verdict_txt}</div>
      </div>
      <div class="cols">
        <div class="col {g_win}">
          <div class="src"><span class="dot g"></span>Google Flights</div>{g_body}
        </div>
        <div class="col {f_win}">
          <div class="src"><span class="dot f"></span>飞猪 Fliggy{tag}</div>{f_body}
        </div>
      </div>
      {delta_row}
      {tip_row}
    </div>"""


# ----------------------------------------------------------------------------
# 3) Markdown 报告(贴飞书/留档)
# ----------------------------------------------------------------------------
def render_markdown(lanes: list[Lane]) -> str:
    sym = _sym()
    gen = dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z")
    out = [f"# ✈️ flightmon 比价 · {ORIGIN} → {DEST_LABEL}", ""]
    out.append(
        f"回程 **{RETURN_DATE or '单程'}** · 同口径: {_caliber()} · 生成于 {gen}"
    )
    out.append("")
    best = _overall_best(lanes)
    if best:
        ln, src = best
        label = "飞猪 Fliggy" if src == "F" else "Google Flights"
        line = f"🏆 **全行程最优**: {ln.dep} · {label} · **{sym}{ln.best_price}**"
        if src == "F" and ln.f_best and ln.f_best.jump_url:
            line += f" · [飞猪下单]({ln.f_best.jump_url})"
        out += [line, ""]
    out += [
        "比价**优先同班次**(Google 跟踪的那班 vs 飞猪同班),飞猪上另有更便宜航班则单列建议。",
        "",
    ]
    out += [
        "| 去程日 | Google | 飞猪同班 | 对比 | 差价 | 更省 |",
        "|---|---|---|---|---|---|",
    ]
    for ln in lanes:
        g = _money(ln.g_price)
        f = _money(ln.f_price)
        kind = "同班" if ln.same_matched else ("最低·非同班" if ln.f_cmp else "—")
        if ln.delta is None:
            d, mark = "—", "数据不全"
        else:
            sign = "−" if ln.delta < 0 else ("+" if ln.delta > 0 else "±")
            d = f"{sign}{sym}{abs(ln.delta)}"
            mark = (
                f"🟢 飞猪省 {abs(ln.delta_pct):.0f}%"
                if ln.cheaper == "F"
                else f"🟠 Google 省 {abs(ln.delta_pct):.0f}%"
                if ln.cheaper == "G"
                else "持平"
            )
        out.append(f"| {ln.dep} | {g} | {f} | {kind} | {d} | {mark} |")
    out.append("")
    # 更优建议:飞猪上比同班更便宜的另一航班
    sugg = [(ln, ln.suggestion) for ln in lanes if ln.suggestion]
    if sugg:
        out += ["**💡 飞猪更优航班建议(比同班更便宜):**", ""]
        for ln, sg in sugg:
            save = (ln.f_cmp.price - sg.price) if ln.f_cmp else 0
            link = f"[下单]({sg.jump_url})" if sg.jump_url else ""
            out.append(
                f"- 去 {ln.dep} · {sg.info} {sg.dep_hm or ''} · **{sym}{sg.price}** "
                f"(比同班省 {sym}{save}) {link}"
            )
        out.append("")
    # 飞猪头条航班的去/回程完整明细 + 下单短链
    detailed = [ln for ln in lanes if ln.f_cmp and ln.f_cmp.segs]
    if detailed:
        out += ["**飞猪头条航班行程明细(去程 + 回程):**", ""]
        for ln in detailed:
            fc = ln.f_cmp
            tag = "同班" if ln.same_matched else "最低·非同班"
            book = (
                f" · [{sym}{fc.price} 下单]({fc.jump_url})"
                if fc.jump_url
                else f" · {sym}{fc.price}"
            )
            out.append(f"- 去 {ln.dep} 回 {ln.ret or '单程'}({tag}){book}")
            for line in _legs_lines(fc, indent="  - "):
                out.append(line)
        out.append("")
    tm = _trial_msg(lanes)
    if tm:
        out += [f"> ℹ️ {tm}", ""]
    out.append(
        "_Based on fly.ai real-time results · 飞猪价为合规取数(官方 MCP),"
        "下单前请再核对含税总价与退改签条款。_"
    )
    return "\n".join(out)


def render_lark_text(lanes: list[Lane]) -> str:
    """飞书私聊用的紧凑摘要(纯文本)。"""
    sym = _sym()
    lines = [f"✈️ 比价 {ORIGIN}→{DEST_LABEL} 回{RETURN_DATE or '单程'}(优先同班)"]
    for ln in lanes:
        basis = "同班" if ln.same_matched else "最低"
        seg = f"· 去{ln.dep}: Google {_money(ln.g_price)} / 飞猪{basis} {_money(ln.f_price)}"
        if ln.delta is not None:
            seg += (
                f" → 飞猪省{abs(ln.delta)}"
                if ln.cheaper == "F"
                else f" → 飞猪贵{abs(ln.delta)}"
                if ln.cheaper == "G"
                else " → 持平"
            )
        lines.append(seg)
        sg = ln.suggestion
        if sg:
            save = (ln.f_cmp.price - sg.price) if ln.f_cmp else 0
            lines.append(
                f"  💡更优: {sg.info} {sg.dep_hm or ''} {sym}{sg.price}(省{sym}{save})"
            )
    best = _overall_best(lanes)
    if best:
        ln, src = best
        label = "飞猪" if src == "F" else "Google"
        lines.append(f"🏆 最优 {ln.dep} {label} {sym}{ln.best_price}")
        if src == "F" and ln.f_best and ln.f_best.jump_url:
            lines.append(f"下单: {ln.f_best.jump_url}")
    return "\n".join(lines)


# ----------------------------------------------------------------------------
# 落盘 + 主流程
# ----------------------------------------------------------------------------
def _write_reports(lanes: list[Lane]) -> Path:
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
    html_doc = render_html(lanes)
    md_doc = render_markdown(lanes)
    for name, doc in (
        (f"compare-{stamp}.html", html_doc),
        ("compare-latest.html", html_doc),
        (f"compare-{stamp}.md", md_doc),
        ("compare-latest.md", md_doc),
    ):
        (REPORTS_DIR / name).write_text(doc, encoding="utf-8")
    return REPORTS_DIR / "compare-latest.html"


def main(argv: list[str]) -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    ap = argparse.ArgumentParser(
        description="Tier1(Google) vs Tier2(飞猪 Fliggy) 比价 + 报告"
    )
    ap.add_argument(
        "dep", nargs="?", help="去程日 YYYY-MM-DD(默认用 config 全部去程候选日)"
    )
    ap.add_argument("ret", nargs="?", help="回程日 YYYY-MM-DD(默认用 config)")
    ap.add_argument(
        "--no-open", action="store_true", help="不自动用浏览器打开 HTML 报告"
    )
    ap.add_argument(
        "--no-html", action="store_true", help="不出 HTML/Markdown 文件, 只打印终端表"
    )
    ap.add_argument(
        "--no-fliggy", action="store_true", help="不联网查飞猪, 仅用 DB 已存的飞猪历史"
    )
    ap.add_argument("--lark", action="store_true", help="额外把摘要私聊推给你(飞书)")
    args = ap.parse_args(argv)

    if args.dep:
        dep_dates = [args.dep]
        ret_date = args.ret if args.ret is not None else (RETURN_DATE or None)
    else:
        dep_dates = OUTBOUND_DATES
        ret_date = RETURN_DATE or None
    if not dep_dates:
        print(
            "没有去程日期:命令行传入, 或在 config.toml 的 route.outbound_dates 里填。"
        )
        return 2

    if not args.no_fliggy and not fliggy.available():
        log.warning(
            "flyai-cli 不可用 —— 报告只含 Google 侧。装它: npm i -g @fly-ai/flyai-cli"
        )

    lanes = gather(dep_dates, ret_date, use_fliggy=not args.no_fliggy)

    print(render_terminal(lanes, color=sys.stdout.isatty()))

    if not args.no_html:
        latest = _write_reports(lanes)
        print(f"\n📄 报告: {latest}")
        print(f"        {latest.with_suffix('.md')}")
        if not args.no_open:
            subprocess.run(["open", str(latest)], check=False)

    if args.lark:
        fmnotify.from_config(_CFG).lark("[机票] 比价报告", render_lark_text(lanes))

    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

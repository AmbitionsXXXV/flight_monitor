#!/usr/bin/env python3
"""
Tier 2 —— 各 OTA 真实价人眼核对 (best-effort, 手动)

诚实结论(详见 README): 携程 / 飞猪 / Trip.com 这类站点都有强反爬 —— 滑块、签名、设备指纹。
"无人值守稳定直爬拿真实价" 不现实, 破签名 / 破验证码本身还踩 2025《反不正当竞争法》第 13 条红线。

所以 Tier 2 的正确姿势 = 当 Tier 1 报 "该买了" 时, 用这个脚本一键把各 OTA 的搜索页在你已登录
的浏览器里打开, 你 5 秒内人眼核对真实可订价再下单。零反爬风险、永不失效。

要打开哪些站点、什么航线, 全在 config.toml 的 [tier2.urls](模板里 {dep}/{ret} 会被替换成去/回程日期)。
去 / 回程日期默认取 config.toml 的 route.outbound_dates[0] 与 route.return_date, 命令行可覆盖:

  uv run python tier2_open.py                       # 用 config 默认去 / 回程
  uv run python tier2_open.py 2026-09-07            # 指定去程, 回程用 config 默认
  uv run python tier2_open.py 2026-09-05 2026-09-09 # 指定去程 + 回程

若想真正"抓"OTA 的价(脆弱、需手动过验证码), 见文件末尾的 nodriver 思路注释。
"""

import subprocess
import sys

import fmconfig

_CFG = fmconfig.load()
_route = _CFG.get("route", {})
_URLS: dict[str, str] = _CFG.get("tier2", {}).get("urls", {})

DEFAULT_DEP = (_route.get("outbound_dates") or [""])[0]
DEFAULT_RET = _route.get("return_date", "")


def build_urls(dep: str, ret: str) -> dict[str, str]:
    """把 config 里的 OTA 模板填上去 / 回程日期。模板缺 {ret} 也无妨(单程站点)。"""
    return {name: tpl.format(dep=dep, ret=ret) for name, tpl in _URLS.items()}


def main(argv):
    dep = argv[0] if len(argv) >= 1 else DEFAULT_DEP
    ret = argv[1] if len(argv) >= 2 else DEFAULT_RET

    if not _URLS:
        print("config.toml 里没有 [tier2.urls]:请配置要打开的 OTA 搜索页模板(见 config.example.toml)。")
        return
    if not dep:
        print("没有去程日期:在命令行传入, 或在 config.toml 的 route.outbound_dates 里填。")
        return

    urls = build_urls(dep, ret)
    print(f"打开 去 {dep}{(' 回 ' + ret) if ret else ''} 的 OTA 搜索页(人眼核对真实可订价):\n")
    for name, url in urls.items():
        print(f"  • {name}\n    {url}")
        subprocess.run(["open", url], check=False)  # macOS: 默认浏览器打开
    print("\n人眼核对含税总价与退改签条款再下单。")


if __name__ == "__main__":
    main(sys.argv[1:])

# ---------------------------------------------------------------------------
# 飞猪真实可订价 —— 已落地为合规方案: 见 fliggy.py(经官方 flyai-cli / 飞猪 Fliggy MCP),
# 并由 compare.py 与 Tier 1 的 Google 价同口径比价出报告。优先用它, 别自己硬爬。
#
# 自己硬爬各家页面(脆弱, 会坏, 验证码需手动过, 别无人值守跑) 的思路, 仅供参考:
#   pip install nodriver        # 直连 CDP, 比 Playwright/Selenium 更不易被识别
#   用"已登录的持久 Chrome profile + headed", 不解 DOM, 而是监听页面自己发的搜索 XHR:
#     携程 : 含 'batchSearch' / 'flightlist' 的 XHR JSON 里有完整 fare list
#     Trip : 含 'shopping' / 'batchSearch' 的 XHR JSON
#     飞猪 : 阿里 mtop 网关 'mtop.*' 请求(x-sign 签名), 最难 —— 所以才用官方 flyai-cli(见 fliggy.py)
#   检测到验证码(滑块/点选)就发通知、人工过, 不要自动破(法律红线)。
#   一天几次、一条航线、住宅 IP、headed、已登录 —— 这套"像人"的信号能让验证码极少触发。
# ---------------------------------------------------------------------------

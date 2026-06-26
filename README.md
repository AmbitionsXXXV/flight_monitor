# flightmon — 往返机票自动盯价 + 比价

往返机票盯价小工具,做三件事:

- **盯价**(`monitor_tier1.py`,launchd 每天 08:40 / 20:40 自动跑):每轮同口径地盯 **Google Flights** 与 **飞猪 Fliggy 真实可订价**,命中目标价 / 降价 / 历史新低就告警(飞书 + macOS)。
- **比价 + 报告**(`compare.py`):Google vs 飞猪,**优先同班次**比价,出终端表 + 卡片式 **HTML / Markdown 报告**(带飞猪下单短链)。
- **人眼核对**(`tier2_open.py`):一键打开各 OTA(携程 / 飞猪 / Trip)搜索页,下单前自己核对。

**口径**:对每个去程候选日各配同一回程日,航司白名单(排廉航)+ 直飞 + 去程起飞落在时间窗内,跨多个目的地机场取最低**往返**价。飞猪侧套用同一套过滤,两边才可比。

> 默认值(PVG⇄东京两场)只是示例。`config.toml` 被 `.gitignore` 忽略,你的行程、飞书 `open_id`、飞猪 `api_key` 都不进仓库。

---

## 快速开始

```bash
cd flightmon
uv python install 3.14        # uv 托管的独立 CPython(首次/换机)
uv sync                       # 按 uv.lock 建 .venv 装依赖
./scripts/arm64ify_venv.sh    # 削掉 protobuf 的 x86_64 切片(见末尾 Apple Silicon)
cp config.example.toml config.toml   # 改成你的航线/日期/通知

# 想用飞猪比价(可选,需 Node):
npm i -g @fly-ai/flyai-cli

uv run python monitor_tier1.py   # 手动盯一轮(Google + 飞猪)
uv run python compare.py         # 出比价报告并打开浏览器
```

## 用法

```bash
uv run python monitor_tier1.py                    # 盯一轮:Google + 飞猪,触发条件就告警
uv run python compare.py [dep] [ret]              # 比价报告(默认用 config 全部去程候选)
uv run python compare.py --no-open                #   只出文件,不开浏览器
uv run python compare.py --no-fliggy              #   不联网,仅用 DB 里已存的飞猪历史
uv run python compare.py --lark                   #   额外把摘要私聊推给你(飞书)
uv run python fliggy.py [dep] [ret]               # 只看飞猪当前真实可订价(过滤后)
uv run python tier2_open.py [dep] [ret]           # 一键打开各 OTA 搜索页人眼核对
```

**比价为何"优先同班"**:拿盯价跟踪的那班(去程时刻 + 到达机场,航司无关地认)去飞猪找**同一航班**做头条价差(真正"同票比同票");飞猪上若另有更便宜的航班,单列 `💡 飞猪更优` 建议;飞猪返回集里没那班时透明退回"飞猪最低·非同班"并标注。

---

## 配置(`config.toml`)

`cp config.example.toml config.toml` 后按需改;程序优先读 `config.toml`,缺失则回退 example(裸克隆也能跑个演示)。

| 段 / 键 | 含义 |
|---|---|
| `route.origin` / `dests` / `dest_label` | 出发机场 IATA / 目的地候选(取最低)/ 落库聚合标签(省略则机场码拼接) |
| `route.outbound_dates` / `return_date` | 去程候选日 / 回程日(留空 `""` 只盯单程) |
| `route.return_prefer` / `currency` | 回程偏好备注(仅文案)/ 报价币种 |
| `filters.fullservice` | 航司白名单(IATA 两字码,往返两段都生效);留空 `[]` 不过滤 |
| `filters.exclude_airlines` | 航司黑名单(IATA 两字码,任一航段命中即排除,如 `["MU","FM"]`)。飞猪侧始终生效;Google 侧靠从白名单剔除实现 |
| `filters.nonstop_only` | 仅直飞 |
| `filters.morning_dep_from` / `morning_dep_to` | 去程起飞时间窗(当地时,含端点;`0`/`23` 即不限) |
| `alerts.target_price` | 目标价,命中即强提醒(`0` 关闭) |
| `alerts.drop_pct` / `request_gap_sec` | 跌 ≥ 此比例触发降价提醒 / 请求间隔秒数 |
| `notify.lark.enable` / `user_id` / `as` / `cli_bin` | 飞书 bot 私聊开关 / 收件人 `open_id`(**敏感**) / 身份 / `lark-cli` 路径 |
| `notify.macos.enable` | macOS 桌面通知开关 |
| `network.proxy` | 抓 Google 用的代理(留空回退 `HTTPS_PROXY`) |
| `tier2.flyai.enable` | 飞猪总开关(盯价 + 比价);`false` 则只剩 Google 侧 |
| `tier2.flyai.cli_bin` | `flyai-cli` 路径;**launchd PATH 窄,后台盯价建议填绝对路径**(`which flyai`) |
| `tier2.flyai.origin` / `destination` | 飞猪搜索的出发/到达**城市名**(城市级更全,再按 `route` 后置过滤到具体机场) |
| `tier2.flyai.sort_type` / `seat_class` | 飞猪排序(`3`=价低→高)/ 舱位名(留空不限) |
| `tier2.flyai.api_key` | 飞猪AI开放平台 Key(**敏感**);留空 = 体验模式,结果可能受限 |
| `tier2.flyai.restrict_airports` / `match_filters` | 是否只统计 `route` 指定机场 / 是否套用 `[filters]`(均默认 `true`,使两边可比) |
| `[tier2.urls]` | `tier2_open.py` 一键打开的 OTA 搜索页模板(`{dep}`/`{ret}` 自动替换) |

环境变量(覆盖对应项,主要给 launchd 用):`FM_LARK_ENABLE` / `FM_LARK_USER_ID` / `FM_LARK_AS` / `FM_LARK_CLI_BIN` / `FM_MACOS_NOTIFY`(`1`/`0`),`FM_PROXY` / `HTTPS_PROXY`。

---

## 告警

每轮对每个去程日、每个数据源落库后,命中任一条件即经飞书 + macOS 告警(任一渠道失败都不致命,始终先落 `logs/monitor.log`):

| 条件 | 说明 |
|---|---|
| **命中目标价** | `price <= alerts.target_price` —— 最强提醒(飞猪附下单短链,Google 附比价指引) |
| **降价** | 相对上次价跌 `>= alerts.drop_pct` |
| **首次出现可订** | 该 (口径, 数据源) 第一次拿到价 |
| **历史新低** | 低于该 (口径, 数据源) 历史最低价 |

---

## 数据与日志

`prices.db`(sqlite):一行 = 一次抓取的某 `(路线, 去程日, 回程日, 口径, 数据源)` 最低价。关键列:`ts`、`origin`/`dest`、`dep_date`/`ret_date`、`scope`(`RT`)、`price`(`NULL`=无结果/售罄)、`dep_time`、`info`(如 `ANA@HND 767` / `东航 MU521@NRT`)、`source`(`GFLIGHTS` | `FLIGGY`)。老库无 `source` 列时首次运行自动补列并把存量行回填 `GFLIGHTS`,不破坏历史。

```bash
uv run python -c "import sqlite3;[print(r) for r in sqlite3.connect('prices.db').execute('select ts,source,dep_date,price,dep_time,info from prices order by ts desc limit 20')]"
```

- `logs/monitor.log` — 程序日志(每轮 start/done、每条价、ALERT)。
- `logs/launchd.{out,err}.log` — launchd 捕获的 stdout/stderr(`err` 正常应空)。
- `reports/compare-latest.{html,md}` — 最近一次比价报告(另存带时间戳的副本)。

---

## 后台定时(launchd)

每天 **08:40 / 20:40**;Mac 睡眠错过会唤醒补跑(`StartCalendarInterval` 特性)。

```bash
./scripts/install_launchd.sh         # 安装/加载(把模板里的路径换成本仓库绝对路径再 bootstrap)
launchctl kickstart -k gui/$(id -u)/com.flightmon.agent   # 手动触发一次,验证整条链路
launchctl print    gui/$(id -u)/com.flightmon.agent       # 查看状态/上次退出码
./scripts/uninstall_launchd.sh       # 停用并删除 plist(数据与日志保留)
```

改模板后重跑 `install_launchd.sh` 重载;改 `scripts/*.sh` 不用重载(运行时才读)。后台想用飞猪盯价,记得 `cli_bin` 填绝对路径(launchd PATH 很窄)。

---

## Apple Silicon(纯 arm64)

由 [`uv`](https://docs.astral.sh/uv/) 管理,Python 用 uv 自带的独立 arm64 CPython(`pyproject.toml` 里 `python-preference = "managed"`)。

`fast-flights` 间接带入的 protobuf `.so` 是 universal2(含 x86_64 切片),被加载时 macOS(Tahoe 26+)会弹 "Intel 组件" 警告。`./scripts/arm64ify_venv.sh` 用 `lipo` 把它削成纯 arm64(幂等)。

> ⚠️ 每次 `uv sync` / 重装依赖后该 `.so` 会被还原,需再跑一次 `arm64ify_venv.sh`。定时任务无需担心:`run_tier1.sh` 跑前会自动调用它自愈。

---

## 故障排查

| 症状 | 处理 |
|---|---|
| **Google 突然抓不到价 / 报错** | 多为 Google 改协议:`uv lock --upgrade-package fast-flights && uv sync && ./scripts/arm64ify_venv.sh`。 |
| **一直"无结果/售罄"** | 网络/代理问题。从中国大陆直连 Google 常需代理,设 `network.proxy` 或 `FM_PROXY`。 |
| **飞猪没数据** | 确认 `flyai-cli` 已装(`flyai --help`)且 `tier2.flyai.enable=true`;后台不跑时把 `cli_bin` 填绝对路径。 |
| **launchd 不跑** | `launchctl print …` 看退出码 + `logs/launchd.err.log`;`lark-cli`/`flyai` 装在别处时用绝对 `cli_bin`。 |
| **又弹 Intel 组件警告** | 刚 `uv sync` 还原了 protobuf `.so`,跑 `./scripts/arm64ify_venv.sh`。 |

---

## 合规

- `tier2_open.py` 只打开搜索页给人看,不抓价。
- `fliggy.py` 抓的是飞猪**官方** [`flyai-cli`](https://github.com/alibaba-flyai/flyai-skill)(飞猪 MCP 网关合法客户端)返回的结构化数据,不直爬页面、不破签名/验证码,**不踩** 2025《反不正当竞争法》第 13 条。
- 任何渠道拿到的价都只是参考;**下单前请在飞猪/对应 OTA 页面再核对含税总价与退改签条款**。

---

## 目录结构

```
flightmon/
├─ monitor_tier1.py        # 盯价主程序:Google + 飞猪,落库 + 告警(launchd 入口)
├─ compare.py              # 比价 + 报告(同班优先;终端表 + HTML + Markdown)
├─ fliggy.py               # 飞猪真实可订价适配器(经官方 flyai-cli,同口径归一化)
├─ tier2_open.py           # 一键打开各 OTA 搜索页(人眼核对)
├─ fmconfig.py / fmdb.py / fmnotify.py   # 共享:配置 / sqlite(source 区分源)/ 通知
├─ config.example.toml     # 配置模板 —— cp 成 config.toml 后改
├─ scripts/                # run_tier1.sh(launchd 入口)/ arm64ify_venv.sh / {un,}install_launchd.sh
├─ com.flightmon.agent.plist.template     # launchd 定时模板
├─ pyproject.toml / uv.lock / .python-version
├─ config.toml             # 本地配置(.gitignore;含敏感值)
├─ prices.db               # sqlite 历史价(.gitignore;两源共用)
├─ reports/ · logs/        # 比价报告 / 日志(内容 .gitignore,保留空目录)
└─ .venv/                  # uv 管理的虚拟环境(arm64-only,.gitignore)
```

## License

[MIT](LICENSE) © 2026 etcetera

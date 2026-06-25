# flightmon — 往返机票自动盯价

往返机票自动盯价的小工具。两层设计:**Tier 1** 用 Google Flights 免费盯价并在合适时机告警;
**Tier 2** 在你决定下单时一键打开各 OTA(携程/飞猪/Trip)让你人眼核对真实可订价。

- **盯价口径**:对配置里每个去程候选日各配同一回程日,航司白名单(可排除廉航)+ 直飞 +
  去程起飞落在时间窗内,跨多个目的地机场取最低**往返**价。
- **运行方式**:macOS `launchd` 每天两次(08:40 / 20:40)自动跑,合盖错过会唤醒补跑。
- **配置**:全部集中在 `config.toml`(从 `config.example.toml` 复制),航线/日期/航司/阈值/通知都在里面改。

> 仓库里的默认值(如 PVG⇄东京两场)只是占位示例;`config.toml` 被 `.gitignore` 忽略,你的个人行程与飞书 `open_id` 不会进仓库。

---

## 快速开始

```bash
cd flightmon
uv python install 3.14         # 装 uv 托管的独立 CPython(首次/换机)
uv sync                        # 按 uv.lock 建 .venv 并装依赖
./scripts/arm64ify_venv.sh             # 削掉个别 wheel 带的 x86_64 切片(见下文)

cp config.example.toml config.toml   # 复制配置,改成你的航线/日期/通知
uv run python monitor_tier1.py        # 手动跑一轮
```

---

## 工作原理(两层)

### Tier 1 — 自动盯价(`monitor_tier1.py`)
数据源是 Google Flights,经 [`fast-flights`](https://pypi.org/project/fast-flights/) 库读取,价格 == 真人在 google.com/flights 看到的价。

- 免费、无需注册/密钥,原生支持按航司过滤(`airlines=["NH"]` = ANA)、币种、直飞过滤。
- 脚本没有直接用 `fast-flights` 的 `get_flights`(它的 `parse_js` 在 Google 偶发"无价格"条目上会 `IndexError` 整批崩),而是复用其 `fetch_flights_html` 取 HTML 后**逐条 try/except 自行解析**,跳过坏条目,对字段漂移更皮实。
- 每次抓取把每个 `(路线, 去程日, 回程日, 口径)` 的最低价写入 `prices.db`,并据历史判断是否告警。

### Tier 2 — 人眼核对(`tier2_open.py`)
携程 / 飞猪 / Trip.com 都有强反爬(滑块、签名、设备指纹),无人值守稳定直爬不现实,破签名/破验证码还踩
2025《反不正当竞争法》第 13 条红线。所以 Tier 2 **不抓价**,只在你已登录的浏览器里一键打开 `config.toml` 里
`[tier2.urls]` 配的几个搜索页,你 5 秒内人眼核对含税总价与退改签条款再下单。零反爬风险、永不失效。

```bash
uv run python tier2_open.py                       # 用 config 默认去/回程
uv run python tier2_open.py 2026-09-07            # 指定去程,回程用 config 默认
uv run python tier2_open.py 2026-09-05 2026-09-09 # 指定去程 + 回程
```

去/回程日期默认取 `config.toml` 的 `route.outbound_dates[0]` 与 `route.return_date`,命令行参数可覆盖。

---

## 配置(`config.toml`)

所有可调项都在 `config.toml` 里。先 `cp config.example.toml config.toml`,再按需改。
程序优先读 `config.toml`,没有则回退 `config.example.toml`(所以裸克隆也能直接跑个演示)。

| 段 / 键 | 含义 |
|---|---|
| `route.origin` | 出发地机场 IATA 码 |
| `route.dests` | 目的地候选机场列表,跨它们取最低价 |
| `route.dest_label` | 可选:落库时多机场聚合成的标签;省略则用机场码拼接(如 `HND-NRT`) |
| `route.outbound_dates` | 去程候选日期(`YYYY-MM-DD`) |
| `route.return_date` | 回程日期;留空 `""` 则只盯单程去程 |
| `route.return_prefer` | 回程偏好备注(仅出现在告警文案,不参与过滤) |
| `route.currency` | 报价币种(如 `CNY`) |
| `filters.fullservice` | 航司白名单(IATA 两字码),对往返两段都生效;留空 `[]` 不按航司过滤 |
| `filters.nonstop_only` | 是否仅直飞 |
| `filters.morning_dep_from` / `morning_dep_to` | 去程起飞时间窗(当地时,小时,含端点);设 `0`/`23` 即不限 |
| `alerts.target_price` | 命中即强提醒的目标价;设 `0` 关闭目标价提醒 |
| `alerts.drop_pct` | 相对上次价跌 ≥ 此比例触发降价提醒(`0.05` = 5%) |
| `alerts.request_gap_sec` | 两次 Google 请求之间的间隔秒数 |
| `notify.lark.enable` | 是否经 `lark-cli` 让 bot 私聊你 |
| `notify.lark.user_id` | 飞书收件人 `open_id`(**敏感**,只放 `config.toml`,勿提交) |
| `notify.lark.as` / `cli_bin` | 身份(`bot`/`user`)/ `lark-cli` 路径 |
| `notify.macos.enable` | 是否发 macOS 桌面通知 |
| `network.proxy` | 抓 Google 用的代理;留空回退环境变量 `HTTPS_PROXY` |
| `[tier2.urls]` | Tier 2 一键打开的 OTA 搜索页模板,`{dep}`/`{ret}` 会被替换成去/回程日期 |

### 环境变量(可选,覆盖 `config.toml` 中对应项;主要给 launchd 用)
| 变量 | 含义 |
|---|---|
| `FM_LARK_ENABLE` | `1` 用 lark-cli 让 bot 私聊你;`0` 关飞书 |
| `FM_LARK_USER_ID` | 飞书收件人 `open_id` |
| `FM_LARK_AS` | `bot` \| `user` |
| `FM_LARK_CLI_BIN` | `lark-cli` 路径 |
| `FM_MACOS_NOTIFY` | `1` 发 macOS 桌面通知;`0` 关 |
| `FM_PROXY` / `HTTPS_PROXY` | 抓 Google 用的代理;都没有则直连 |

---

## 告警触发条件

`monitor_tier1.py` 每轮对每个去程日落库后,按以下任一条件经 `notify()` 告警(飞书 + macOS 桌面通知,任一渠道失败都不致命):

| 条件 | 说明 |
|---|---|
| **命中目标价** | `price <= alerts.target_price`(为 0 时关闭)— 最强提醒,附 Tier 2 下单指引 |
| **降价** | 相对上次价跌 `>= alerts.drop_pct` |
| **首次出现可订** | 该口径数据库里第一次拿到价 |
| **历史新低** | 低于该口径历史最低价 |

---

## 目录结构

```
flightmon/
├─ monitor_tier1.py               # Tier 1 主程序(盯价 + 落库 + 告警)
├─ tier2_open.py                  # Tier 2 一键打开 OTA 搜索页(人眼核对)
├─ fmconfig.py                    # 共享配置加载(读 config.toml,回退 config.example.toml)
├─ config.example.toml            # 配置模板 —— cp 成 config.toml 后改
├─ scripts/                       # 运维 shell 脚本
│  ├─ run_tier1.sh                # launchd 入口:等网络 → 削 Intel 切片 → 跑一轮
│  ├─ arm64ify_venv.sh            # 幂等:把 .venv 里的 x86_64 切片削成 arm64(见下文)
│  ├─ install_launchd.sh          # 渲染 plist 模板并加载 launchd
│  └─ uninstall_launchd.sh        # 卸载 launchd 任务并删除 plist(取消定时注册)
├─ com.flightmon.agent.plist.template  # launchd 定时配置模板(每天 08:40 / 20:40)
├─ pyproject.toml                 # 依赖 + uv 配置(python-preference = managed)
├─ uv.lock                        # 锁定的依赖版本
├─ .python-version                # uv pin 的 Python 版本
├─ config.toml                    # 你的本地配置(.gitignore;含敏感值)
├─ prices.db                      # sqlite 历史价(.gitignore;运行时生成)
├─ logs/                          # 日志目录(内容 .gitignore,空目录保留)
│  ├─ monitor.log                 # 程序自身日志(每轮 start/done、每条价、ALERT)
│  └─ launchd.out.log / .err.log  # launchd 捕获的 stdout / stderr
└─ .venv/                         # uv 管理的虚拟环境(arm64-only,.gitignore)
```

---

## 环境与安装(uv + Apple Silicon)

### Python 工具链
- 由 [`uv`](https://docs.astral.sh/uv/) 管理。
- **Python = uv 自带的独立 CPython**(arm64-only),不是 Homebrew/系统 Python。
  - `.python-version` pin 版本。
  - `pyproject.toml` 里 `[tool.uv] python-preference = "managed"`,保证 `uv sync` 永远用 uv 自己的 arm64 解释器,不回退到 Homebrew。
- 配置读取用标准库 `tomllib`(Python 3.11+),无第三方依赖。

### 安装 / 重建
```bash
cd flightmon
uv python install 3.14     # 装 uv 托管的独立 CPython(首次/换机)
uv sync                    # 按 uv.lock 建 .venv 并装依赖
./scripts/arm64ify_venv.sh         # 削掉个别 wheel 带的 x86_64 切片(见下)
cp config.example.toml config.toml   # 配置
```

### 为什么 venv 要保持纯 arm64
macOS(Tahoe 26+)在进程加载含 Intel(x86_64)代码的二进制时会弹
**"This version of 'Python' includes a component that will not work with a future release of macOS"**。

本项目里 uv 的 CPython、`primp`、`selectolax` 都已是 arm64;**唯一**带 x86_64 切片的是
protobuf 的 `google/_upb/_message.abi3.so`(universal2,由 `fast-flights` 间接带入),运行时被 protobuf
`dlopen` 加载就触发该警告。(实测 `PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION=python` **无效**——那个 `.so` 仍会被加载用于能力探测。)

解决办法 = 用 `lipo` 把它削成纯 arm64,让整个 venv 没有任何 x86_64 代码:

```bash
./scripts/arm64ify_venv.sh   # 幂等;已是 arm64 时是 no-op
```

> ⚠️ **每次 `uv sync` / 重装依赖后,universal2 的 protobuf `.so` 会被还原**,需要再跑一次 `./scripts/arm64ify_venv.sh`。
> 定时任务无需担心:`scripts/run_tier1.sh` 在跑监控前会自动调用它自愈,且日常用 `uv run --no-sync` 不会还原。

---

## 运行

### 手动
```bash
cd flightmon
uv run python monitor_tier1.py          # 跑一轮(联网做依赖解析)
uv run --no-sync python monitor_tier1.py --once   # launchd 用法:不联网解析,直接用 .venv
```

### 后台定时(launchd)

plist 用模板 + 安装脚本,避免把本机绝对路径写死进仓库:

**安装 / 加载**(换机或首次):
```bash
./scripts/install_launchd.sh
# 脚本会把 com.flightmon.agent.plist.template 里的 __FLIGHTMON_DIR__ 替换成本仓库绝对路径,
# 写进 ~/Library/LaunchAgents/com.flightmon.agent.plist 并 bootstrap 加载。
```

时间表:每天 **08:40** 与 **20:40**;Mac 睡眠错过后唤醒会补跑(`StartCalendarInterval` 特性,cron 不会)。`RunAtLoad = false`(登录/加载时不立即跑)。

**查看状态:**
```bash
launchctl print gui/$(id -u)/com.flightmon.agent     # 详细(程序、环境、时间表、上次退出码)
launchctl list | grep flightmon                       # 一行:PID  上次退出码  Label
```

**手动触发一次**(验证整条链路):
```bash
launchctl kickstart -k gui/$(id -u)/com.flightmon.agent
tail -f logs/monitor.log
```

**改了模板后重载**:再跑一次 `./scripts/install_launchd.sh` 即可(脚本会先 bootout 再 bootstrap)。
改 `scripts/run_tier1.sh` / `scripts/arm64ify_venv.sh` **不用**重载(运行时才读)。

**停用 / 卸载**(取消定时注册:卸载任务 + 删除 plist,数据与日志保留):
```bash
./scripts/uninstall_launchd.sh
# 等价于手动: launchctl bootout gui/$(id -u)/com.flightmon.agent && rm ~/Library/LaunchAgents/com.flightmon.agent.plist
```

---

## 数据与日志

### `prices.db`(sqlite)
一行 = 一次抓取的某 `(路线, 去程日, 回程日, 口径)` 最低价:

| 列 | 含义 |
|---|---|
| `ts` | ISO 抓取时间 |
| `origin` / `dest` | 出发地 / 目的地聚合标签(多机场聚合,如 `HND-NRT`) |
| `dep_date` / `ret_date` | 去程 / 回程日 |
| `scope` | `RT`(往返) |
| `price` | 报价币种下的整数价;`NULL` = 无结果/售罄 |
| `dep_time` | 去程首段当地起飞 `HH:MM` |
| `info` | 机型 / 航司,如 `ANA@HND Boeing 767` |

快速查看:
```bash
uv run python -c "import sqlite3;[print(r) for r in sqlite3.connect('prices.db').execute('select ts,dep_date,ret_date,price,dep_time,info from prices order by ts desc limit 20')]"
```

### 日志
- `logs/monitor.log` — 程序自身日志(每轮 start/done、每条价、ALERT)。
- `logs/launchd.out.log` / `logs/launchd.err.log` — launchd 捕获的 stdout/stderr;`err` 正常应为空。

---

## 通知渠道
- **飞书**:用 `lark-cli` 让 bot 私聊你(无需自建 webhook)。收件人 `open_id` 填 `config.toml` 的 `notify.lark.user_id`(或环境变量 `FM_LARK_USER_ID`);为空则跳过飞书。`notify.lark.enable=false` 关闭。
- **macOS 桌面通知**:`osascript display notification`(声音 Glass)。`notify.macos.enable=false` 关闭。
- 两者都失败也不致命,告警始终先落 `logs/monitor.log`。

> `lark-cli` 是可选的外部依赖;不需要飞书就把 `notify.lark.enable` 设 `false`,只用 macOS 桌面通知 + 日志即可。

---

## 维护与故障排查

| 症状 | 处理 |
|---|---|
| **Tier 1 突然抓不到价 / 报错** | Google 改协议所致,多数 `uv lock --upgrade-package fast-flights && uv sync && ./scripts/arm64ify_venv.sh` 即修。 |
| **一直"无结果/售罄"** | 多为网络/代理问题。`scripts/run_tier1.sh` 最多等 60s 网络;从中国大陆直连 Google 常需代理,设 `network.proxy` 或 `FM_PROXY`。 |
| **launchd 不跑** | `launchctl print gui/$(id -u)/com.flightmon.agent` 看 `state`/上次退出码;看 `logs/launchd.err.log`。注意 launchd 默认 PATH 很窄,`scripts/run_tier1.sh` 已显式补 `~/.local/bin`(uv)和 Homebrew;`lark-cli` 装在别处时在 `config.toml` 用 `notify.lark.cli_bin` 给绝对路径。 |
| **又弹 Intel 组件警告** | 多半是刚跑过 `uv sync` 还原了 protobuf 的 universal2 `.so`。跑 `./scripts/arm64ify_venv.sh` 即清;定时任务会自愈。 |
| **依赖升级 / 换机** | `uv python install 3.14 && uv sync && ./scripts/arm64ify_venv.sh`。 |

---

## 合规说明
Tier 2 只"打开搜索页给人看",不抓价、不破签名、不破验证码——这是刻意的设计,既稳又不踩
2025《反不正当竞争法》第 13 条。真要抓各家价的脆弱思路见 `tier2_open.py` 文件末尾注释(仅供参考,别无人值守跑)。

---

## License

[MIT](LICENSE) © 2026 etcetera

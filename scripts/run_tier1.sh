#!/bin/zsh
# launchd 入口。
# - PATH: launchd 默认 PATH 很窄, 补上常见用户/包管理器 bin(uv 在 ~/.local/bin, flyai-cli 在 ~/.vite-plus/bin, 还有 Homebrew)。
#         lark-cli / flyai-cli 若装在别处, 自行加到下面的 PATH, 或在 config.toml 用 cli_bin 给绝对路径。
# - 等网络: 合盖唤醒后 launchd 会"补跑"一次, 但 wifi 可能慢几秒 -> 最多等 60s 再抓
# - caffeinate -i: 防止跑一半 Mac 又睡回去
# - uv run --no-sync: 用已建好的 .venv 直接跑, 运行时不联网做依赖解析(快且离线友好)
export PATH="$HOME/.local/bin:$HOME/.vite-plus/bin:/usr/local/bin:/opt/homebrew/bin:$PATH"
# 自定位:HERE = scripts 目录, ROOT = 仓库根(scripts 的上一级)。cd 到根目录跑 monitor。
# (支持仓库克隆到任意位置, 不写死 ~/flightmon)
HERE="${0:A:h}"
ROOT="${HERE:h}"
cd "$ROOT" || exit 1

# 等网络就绪(默认路由 + 能连通 443);最多 ~60s,超时也继续(脚本自身有逐条容错)
for i in $(seq 1 30); do
  if /sbin/route -n get default >/dev/null 2>&1 \
     && /usr/bin/nc -z -G 3 www.google.com 443 >/dev/null 2>&1; then
    break
  fi
  sleep 2
done

# 保持 .venv 纯 Apple Silicon: 个别 wheel(如 protobuf 的 google/_upb)发的是
# universal2, 含 x86_64 切片, 会触发 macOS "Intel 组件" 警告。这里幂等地削成 arm64。
"$HERE/arm64ify_venv.sh" >/dev/null 2>&1 || true

exec /usr/bin/caffeinate -i uv run --no-sync python monitor_tier1.py --once

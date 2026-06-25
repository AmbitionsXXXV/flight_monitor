#!/bin/zsh
# 从 com.flightmon.agent.plist.template 渲染出带本机绝对路径的 plist,装进
# ~/Library/LaunchAgents 并加载。换机或首次部署运行一次即可;改了模板后再跑一次重载。
set -eu

HERE="${0:A:h}"        # scripts/
ROOT="${HERE:h}"       # 仓库根目录
TEMPLATE="$ROOT/com.flightmon.agent.plist.template"
LABEL="com.flightmon.agent"
DEST="$HOME/Library/LaunchAgents/$LABEL.plist"

[ -f "$TEMPLATE" ] || { echo "找不到模板: $TEMPLATE" >&2; exit 1; }

mkdir -p "$HOME/Library/LaunchAgents"
mkdir -p "$ROOT/logs"   # launchd 的 StandardOut/ErrorPath 父目录须先存在
# 把占位符替换成本仓库根目录绝对路径($ROOT)。同时在仓库根留一份渲染结果(被 .gitignore 忽略)。
sed "s#__FLIGHTMON_DIR__#$ROOT#g" "$TEMPLATE" | tee "$ROOT/$LABEL.plist" > "$DEST"

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$DEST"

echo "已安装并加载: $DEST"
echo "查看状态:   launchctl print gui/$(id -u)/$LABEL"
echo "手动触发一次: launchctl kickstart -k gui/$(id -u)/$LABEL"

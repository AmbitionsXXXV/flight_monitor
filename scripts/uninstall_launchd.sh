#!/bin/zsh
# 取消 flightmon 的 macOS launchd 定时注册:卸载任务并删除 plist。
# install_launchd.sh 的反操作。不会动 prices.db / 日志 / .venv,只是让它不再定时跑。
set -u

HERE="${0:A:h}"        # scripts/
ROOT="${HERE:h}"       # 仓库根目录
LABEL="com.flightmon.agent"
DEST="$HOME/Library/LaunchAgents/$LABEL.plist"

# 1) 从 launchd 卸载(未加载也不报错)
if launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null; then
  echo "已从 launchd 卸载: $LABEL"
else
  echo "launchd 中未加载(或已卸载): $LABEL"
fi

# 2) 删除 LaunchAgents 里的 plist(否则下次登录会再被加载)
if [ -f "$DEST" ]; then
  rm -f "$DEST" && echo "已删除 $DEST"
else
  echo "未找到 $DEST(无需删除)"
fi

# 3) 删除仓库根由 install 脚本渲染出的本地副本(已被 .gitignore)
if [ -f "$ROOT/$LABEL.plist" ]; then
  rm -f "$ROOT/$LABEL.plist" && echo "已删除本地渲染副本 $ROOT/$LABEL.plist"
fi

echo "完成:监控已取消定时,不会再自动运行(prices.db 与日志保留)。"
echo "重新启用:  ./scripts/install_launchd.sh"

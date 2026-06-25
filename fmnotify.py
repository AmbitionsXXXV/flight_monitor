"""共享通知层 —— 飞书(lark-cli bot 私聊)+ macOS 桌面通知。

Tier 1 盯价告警与 Tier 2 比价报告复用同一套渠道。任一渠道失败都不致命:
调用方应自行先把内容落日志, 这里只负责"尽力推送"。

依赖外部可选命令 `lark-cli`(飞书)与 `osascript`(macOS),无第三方 Python 依赖。
"""

from __future__ import annotations

import json
import logging
import os
import subprocess

log = logging.getLogger("flightmon.notify")


class Notifier:
    """按配置推送到飞书 + macOS。各渠道独立开关, 互不影响。"""

    def __init__(
        self,
        *,
        lark_enable: bool = False,
        lark_user_id: str = "",
        lark_as: str = "bot",
        lark_cli_bin: str = "lark-cli",
        macos_enable: bool = False,
    ) -> None:
        self.lark_enable = lark_enable
        self.lark_user_id = lark_user_id
        self.lark_as = lark_as
        self.lark_cli_bin = lark_cli_bin
        self.macos_enable = macos_enable

    def lark(self, title: str, body: str) -> None:
        if not self.lark_enable:
            return
        if not self.lark_user_id:
            log.warning("飞书已启用但 user_id 为空(也未设 FM_LARK_USER_ID), 跳过飞书推送")
            return
        try:
            r = subprocess.run(
                [
                    self.lark_cli_bin, "im", "+messages-send",
                    "--as", self.lark_as,
                    "--user-id", self.lark_user_id,
                    "--text", f"{title}\n{body}",
                    "--format", "json",
                ],
                check=False,  # 自行判 returncode, 不抛异常
                timeout=30,
                capture_output=True,
                text=True,
            )
            if r.returncode != 0 or '"ok": true' not in (r.stdout or ""):
                log.error(
                    "lark-cli notify failed (rc=%s): %s",
                    r.returncode,
                    (r.stderr or r.stdout or "").strip()[:300],
                )
        except Exception as e:  # noqa: BLE001
            log.error("lark-cli notify failed: %s", e)

    def macos(self, title: str, body: str) -> None:
        if not self.macos_enable:
            return
        try:
            line = body.replace("\n", "  ")  # 通知一行显示
            script = (
                f"display notification {json.dumps(line)} "
                f'with title {json.dumps(title)} sound name "Glass"'
            )
            subprocess.run(["osascript", "-e", script], check=False, timeout=10, capture_output=True)
        except Exception as e:  # noqa: BLE001
            log.error("macos notify failed: %s", e)

    def notify(self, title: str, body: str) -> None:
        """发告警: 始终落日志, 并尽力推送飞书 + macOS。任一渠道失败都不致命。"""
        log.warning("ALERT | %s | %s", title, body.replace("\n", " / "))
        self.lark(title, body)
        self.macos(title, body)


def _envflag(name: str, default: bool) -> bool:
    return os.environ.get(name, "1" if default else "0") == "1"


def from_config(cfg: dict, *, env: bool = True) -> Notifier:
    """从解析后的 config dict 构建 Notifier。env=True 时 FM_* 环境变量优先(给 launchd 用)。"""
    lk = cfg.get("notify", {}).get("lark", {})
    mc = cfg.get("notify", {}).get("macos", {})
    if env:
        lark_enable = _envflag("FM_LARK_ENABLE", lk.get("enable", True))
        lark_user_id = os.environ.get("FM_LARK_USER_ID", lk.get("user_id", ""))
        lark_as = os.environ.get("FM_LARK_AS", lk.get("as", "bot"))
        lark_cli_bin = os.environ.get("FM_LARK_CLI_BIN", lk.get("cli_bin", "lark-cli"))
        macos_enable = _envflag("FM_MACOS_NOTIFY", mc.get("enable", True))
    else:
        lark_enable = bool(lk.get("enable", True))
        lark_user_id = lk.get("user_id", "")
        lark_as = lk.get("as", "bot")
        lark_cli_bin = lk.get("cli_bin", "lark-cli")
        macos_enable = bool(mc.get("enable", True))
    return Notifier(
        lark_enable=lark_enable,
        lark_user_id=lark_user_id,
        lark_as=lark_as,
        lark_cli_bin=lark_cli_bin,
        macos_enable=macos_enable,
    )

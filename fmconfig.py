"""共享配置加载。

优先读同目录的 config.toml(被 .gitignore 忽略,放个人/敏感值);
缺失则回退 config.example.toml(仓库里的占位模板,保证克隆后开箱即可跑个演示)。

依赖标准库 tomllib(Python 3.11+),无第三方依赖。
"""

from __future__ import annotations

import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load() -> dict:
    """返回解析后的配置 dict;两个文件都不存在时返回 {}(各调用方自带默认值)。"""
    for name in ("config.toml", "config.example.toml"):
        p = HERE / name
        if p.exists():
            with p.open("rb") as f:
                return tomllib.load(f)
    return {}

"""仓库外配置：TOML 配置文件、显式指定与内置兜底。

配置文件不进仓库。查找顺序：

1. 显式指定：CLI --config 优先，其次 BOFGEN_CONFIG 环境变量；
   指定的路径不存在时直接报错，不静默兜底
2. 平台默认路径：Linux 为 XDG_CONFIG_HOME（缺省 ~/.config）下的
   bofgen/config.toml；Windows 为 %APPDATA%（缺省 ~/AppData/Roaming）
   下的 bofgen/config.toml
3. 默认路径也不存在时不加载文件，全部走使用方兜底

使用方按“环境变量 > 配置文件 > 内置兜底”取值。
配置文件中的路径支持 ~ 展开；外部命令的值可为完整路径或 PATH 中的
命令名，解析见 resolve_executable。
"""

from __future__ import annotations

import os
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

APP_DIR = "bofgen"
CONFIG_FILE_NAME = "config.toml"
CONFIG_ENV_VAR = "BOFGEN_CONFIG"


class ConfigError(FileNotFoundError):
    """配置文件缺失（仅显式指定时）或内容非法。"""


@dataclass(frozen=True)
class Tools:
    """外部命令配置值；None 表示走使用方的默认命令名。"""

    seven_zip: str | None = None
    flac: str | None = None
    agent_browser: str | None = None


@dataclass(frozen=True)
class Config:
    """配置文件中的覆盖值；字段为 None 表示未配置。"""

    path: Path | None
    staging: Path | None
    event_dir: Path | None
    packages_dir: Path | None
    tools: Tools


def default_config_path() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("APPDATA")
        root = Path(base) if base else Path.home() / "AppData" / "Roaming"
    else:
        base = os.environ.get("XDG_CONFIG_HOME")
        root = Path(base) if base else Path.home() / ".config"
    return root / APP_DIR / CONFIG_FILE_NAME


def _explicit_path() -> Path | None:
    value = os.environ.get(CONFIG_ENV_VAR)
    if not value:
        return None
    return Path(value).expanduser()


def _read_config(path: Path) -> dict[str, object]:
    if not path.is_file():
        msg = f"配置文件不存在：{path}"
        raise ConfigError(msg)
    try:
        with path.open("rb") as handle:
            return tomllib.load(handle)
    except tomllib.TOMLDecodeError as exc:
        msg = f"配置文件解析失败：{path}（{exc}）"
        raise ConfigError(msg) from exc


def _tool_value(section: dict[str, object], key: str, path: Path) -> str | None:
    value = section.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        msg = f"配置 tools.{key} 应为字符串：{path}"
        raise ConfigError(msg)
    return value.strip() or None


def load_config(explicit: str | None = None) -> Config:
    """加载配置。explicit 来自 CLI --config，优先于 BOFGEN_CONFIG。"""
    path = Path(explicit).expanduser() if explicit else _explicit_path()
    if path is None:
        candidate = default_config_path()
        if not candidate.is_file():
            return Config(path=None, staging=None, event_dir=None, packages_dir=None, tools=Tools())
        path = candidate
    data = _read_config(path)
    paths_section = data.get("paths")
    paths_section = paths_section if isinstance(paths_section, dict) else {}
    tools_section = data.get("tools")
    tools_section = tools_section if isinstance(tools_section, dict) else {}

    def dir_value(key: str) -> Path | None:
        value = paths_section.get(key)
        return Path(value).expanduser() if isinstance(value, str) and value.strip() else None

    return Config(
        path=path,
        staging=dir_value("staging"),
        event_dir=dir_value("event_dir"),
        packages_dir=dir_value("packages_dir"),
        tools=Tools(
            seven_zip=_tool_value(tools_section, "seven_zip", path),
            flac=_tool_value(tools_section, "flac", path),
            agent_browser=_tool_value(tools_section, "agent_browser", path),
        ),
    )


def resolve_executable(value: str | None, default: str) -> str:
    """把命令配置值解析成可执行引用：绝对路径（含 ~ 展开）直接使用，否则按命令名走 PATH。"""
    if value is None:
        return default
    candidate = Path(value).expanduser()
    return str(candidate) if candidate.is_absolute() else value

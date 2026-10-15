"""目录与路径配置。

目录来源优先级：BOFGEN_* 环境变量 > 仓库外配置文件（查找见 config）
> ~/BMSCharts 兜底。外部命令配置值随 Paths.tools 传递，由使用方解析。

默认布局：

- 暂存：`~/BMSCharts/Cache/BOF22Packs/`
- 作品目录：`~/BMSCharts/Events/BOF22/`
- 大包输出：`~/BMSCharts/Events/BOF22-Packages/`

`bms-resource-scripts` 作为项目依赖安装（本地为可编辑的 path 依赖），
不再通过路径注入加载。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from .config import Config, Tools, load_config

STAGING_ENV_VAR = "BOFGEN_STAGING"
EVENT_DIR_ENV_VAR = "BOFGEN_EVENT_DIR"
PACKAGES_DIR_ENV_VAR = "BOFGEN_PACKAGES_DIR"


@dataclass(frozen=True)
class Paths:
    event: str
    snapshot_id: str
    staging: Path
    event_dir: Path
    packages_dir: Path
    tools: Tools

    @property
    def raw_dir(self) -> Path:
        return self.staging / "raw"

    @property
    def manual_dir(self) -> Path:
        return self.staging / "manual"

    @property
    def cache_dir(self) -> Path:
        return self.staging / "cache"

    @property
    def done_dir(self) -> Path:
        return self.staging / "done"

    @property
    def failed_dir(self) -> Path:
        return self.staging / "failed"

    @property
    def log_dir(self) -> Path:
        return self.staging / "logs"

    @property
    def frozen_toml(self) -> Path:
        return self.staging / f"snapshot-{self.snapshot_id}.toml"

    @property
    def frozen_details(self) -> Path:
        return self.staging / f"snapshot-{self.snapshot_id}.details.toml"

    @property
    def freeze_json(self) -> Path:
        return self.staging / "freeze.json"

    @property
    def selection_csv(self) -> Path:
        return self.staging / "selection.csv"

    @property
    def selection_overrides(self) -> Path:
        return self.staging / "selection-overrides.json"

    @property
    def ambiguous_md(self) -> Path:
        return self.staging / "ambiguous.md"

    @property
    def downloads_json(self) -> Path:
        return self.staging / "downloads.json"

    @property
    def process_json(self) -> Path:
        return self.staging / "process.json"

    @property
    def failed_md(self) -> Path:
        return self.staging / "failed.md"

    def ensure(self) -> None:
        for path in (
            self.staging,
            self.raw_dir,
            self.manual_dir,
            self.cache_dir,
            self.done_dir,
            self.failed_dir,
            self.log_dir,
            self.event_dir,
            self.packages_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)


def _pick_dir(env: str | None, from_config: Path | None, default: Path) -> Path:
    """环境变量 > 配置文件 > 兜底；~ 统一展开。"""
    if env:
        return Path(env).expanduser()
    if from_config is not None:
        return from_config
    return default


def resolve_paths(event: str = "BOF22", snapshot_id: str = "152", config_path: str | None = None) -> Paths:
    config: Config = load_config(config_path)
    home = Path.home()
    return Paths(
        event=event,
        snapshot_id=snapshot_id,
        staging=_pick_dir(os.environ.get(STAGING_ENV_VAR), config.staging, home / "BMSCharts" / "Cache" / "BOF22Packs"),
        event_dir=_pick_dir(os.environ.get(EVENT_DIR_ENV_VAR), config.event_dir, home / "BMSCharts" / "Events" / event),
        packages_dir=_pick_dir(
            os.environ.get(PACKAGES_DIR_ENV_VAR),
            config.packages_dir,
            home / "BMSCharts" / "Events" / f"{event}-Packages",
        ),
        tools=config.tools,
    )

"""目录与路径配置。

默认布局（可用环境变量覆盖）：

- 暂存：`~/BMSCharts/Cache/BOF22Packs/`
- 作品目录：`~/BMSCharts/Events/BOF22/`
- 大包输出：`~/BMSCharts/Events/BOF22-Packages/`
- 复用脚本：`~/Codes/bms-resource-scripts/`
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Paths:
    event: str
    snapshot_id: str
    staging: Path
    event_dir: Path
    packages_dir: Path
    scripts_dir: Path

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


def resolve_paths(event: str = "BOF22", snapshot_id: str = "152") -> Paths:
    home = Path.home()
    staging = Path(os.environ.get("BOFGEN_STAGING", home / "BMSCharts" / "Cache" / "BOF22Packs"))
    event_dir = Path(os.environ.get("BOFGEN_EVENT_DIR", home / "BMSCharts" / "Events" / event))
    packages_dir = Path(os.environ.get("BOFGEN_PACKAGES_DIR", home / "BMSCharts" / "Events" / f"{event}-Packages"))
    scripts_dir = Path(os.environ.get("BMS_RESOURCE_SCRIPTS", home / "Codes" / "bms-resource-scripts"))
    return Paths(
        event=event,
        snapshot_id=snapshot_id,
        staging=staging,
        event_dir=event_dir,
        packages_dir=packages_dir,
        scripts_dir=scripts_dir,
    )

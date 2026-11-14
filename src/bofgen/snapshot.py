"""快照：加载、冻结与作品模型。

`events/<id>.toml` 是 manbow-event-data 的生成物，字段含义：

- `[[entries]]`.`no`：作品编号（字符串）
- `name`：作者名（当作艺术家）
- `team`、`title`、`size`、`addr`（标签与链接交替的字符串数组）
- `update`：最后更新时间（用于后续 UPDATE 包判定）

FINAL STRIKER 作品在揭示前是占位行：`title == "--------"` 且 `addr` 中没有
http 链接。识别以"是否存在 http 链接"为准。
"""

from __future__ import annotations

import hashlib
import json
import tomllib
from dataclasses import dataclass, field
from datetime import date as date_cls
from pathlib import Path

from .paths import Paths
from .state import write_bytes_atomic, write_json_atomic

FS_PLACEHOLDER_TITLE = "--------"


@dataclass
class Work:
    no: int
    title: str
    artist: str
    team: str
    size_text: str
    update: str
    regist: str
    addr: list[str] = field(default_factory=list)

    @property
    def urls(self) -> list[str]:
        return [item for item in self.addr if item.startswith("http")]

    @property
    def is_revealed(self) -> bool:
        return len(self.urls) > 0 and self.title.strip() != FS_PLACEHOLDER_TITLE

    @property
    def size_kb(self) -> float | None:
        text = self.size_text.strip().removesuffix("KB").strip()
        try:
            return float(text)
        except ValueError:
            return None


@dataclass
class Snapshot:
    date: str
    source_path: Path
    works: list[Work]

    @property
    def revealed(self) -> list[Work]:
        return [work for work in self.works if work.is_revealed]

    @property
    def fs_works(self) -> list[Work]:
        return [work for work in self.works if not work.is_revealed]

    @property
    def max_no(self) -> int:
        return max(work.no for work in self.works)

    @property
    def min_no(self) -> int:
        return min(work.no for work in self.works)


def load_snapshot(path: Path, date: str | None = None) -> Snapshot:
    with path.open("rb") as handle:
        data = tomllib.load(handle)
    works: list[Work] = [
        Work(
            no=int(entry["no"]),
            title=entry.get("title", ""),
            artist=entry.get("name", ""),
            team=entry.get("team", ""),
            size_text=entry.get("size", ""),
            update=entry.get("update", ""),
            regist=entry.get("regist", ""),
            addr=list(entry.get("addr", [])),
        )
        for entry in data.get("entries", [])
    ]
    works.sort(key=lambda work: work.no)
    return Snapshot(date=date or date_cls.today().strftime("%Y%m%d"), source_path=path, works=works)


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def freeze(source_toml: Path, source_details: Path | None, paths: Paths, date: str | None = None) -> Snapshot:
    """把刷新后的快照复制进暂存目录并记录元信息。

    已有的冻结快照先按其冻结日期备份成 ``snapshot-<id>-<date>.toml``，
    保留历史基准（type 3 UPDATE 的检出依赖旧快照）。
    """
    snapshot = load_snapshot(source_toml, date=date)
    paths.ensure()
    _backup_previous_freeze(paths, snapshot.date)
    write_bytes_atomic(paths.frozen_toml, source_toml.read_bytes())
    if source_details is not None and source_details.is_file():
        write_bytes_atomic(paths.frozen_details, source_details.read_bytes())
    frozen = load_snapshot(paths.frozen_toml, date=snapshot.date)
    info = {
        "event": paths.event,
        "snapshot_id": paths.snapshot_id,
        "date": snapshot.date,
        "source": str(source_toml),
        "sha256": file_sha256(paths.frozen_toml),
        "entries": len(snapshot.works),
        "revealed": len(snapshot.revealed),
        "fs_pending": len(snapshot.fs_works),
        "fs_numbers": [work.no for work in snapshot.fs_works],
        "max_no": snapshot.max_no,
        "frozen_at": date_cls.today().isoformat(),
    }
    write_json_atomic(paths.freeze_json, info)
    _ = frozen
    return snapshot


def _backup_previous_freeze(paths: Paths, current_date: str) -> None:
    """把上一轮冻结快照按其日期备份，基准快照不丢失。

    同日重冻不备份：当天中间态不是任何批次的交付基准，落成 ``snapshot-<id>-<date>.toml``
    会让后续 ``update-plan`` 以它作基准，漏检尚未交付、当日已存在的修订。
    """
    if not paths.frozen_toml.exists():
        return
    previous_date = ""
    if paths.freeze_json.is_file():
        previous = json.loads(paths.freeze_json.read_text(encoding="utf-8"))
        previous_date = str(previous.get("date", ""))
    if not previous_date:
        return
    if previous_date == current_date:
        return
    backup = paths.staging / f"snapshot-{paths.snapshot_id}-{previous_date}.toml"
    if not backup.exists():
        paths.frozen_toml.replace(backup)

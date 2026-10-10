"""作品校验：打包前的逐作品检查。"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .bootstrap import ensure_scripts_importable
from .paths import Paths

NAMED_DIR_RE = re.compile(r"^\d+\. .+ \[.+\]$")


def _load_constants(paths: Paths) -> tuple[tuple[str, ...], tuple[str, ...], Callable[[Path], object]]:
    ensure_scripts_importable(paths.scripts_dir)
    from bms import CHART_FILE_EXTS, MEDIA_FILE_EXTS, get_dir_bms_info

    return CHART_FILE_EXTS, MEDIA_FILE_EXTS, get_dir_bms_info


@dataclass
class WorkCheck:
    no: int
    dir_path: Path | None = None
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def find_work_dir(event_dir: Path, no: int) -> Path | None:
    prefix = f"{no}."
    for path in event_dir.iterdir():
        if path.is_dir() and path.name.startswith(prefix):
            return path
    numeric = event_dir / str(no)
    if numeric.is_dir():
        return numeric
    return None


def find_raw_files(raw_dir: Path, no: int) -> list[Path]:
    return sorted(path for path in raw_dir.glob(f"{no} *") if path.is_file())


def verify_work(paths: Paths, no: int) -> WorkCheck:
    chart_exts, media_exts, get_dir_bms_info = _load_constants(paths)
    check = WorkCheck(no=no)
    dir_path = find_work_dir(paths.event_dir, no)
    if dir_path is None:
        check.errors.append("作品目录不存在")
        return check
    check.dir_path = dir_path
    if not NAMED_DIR_RE.match(dir_path.name):
        check.errors.append(f"目录命名不符合 <no>. <title> [<artist>]：{dir_path.name}")
    files = [path for path in dir_path.iterdir() if path.is_file()]
    chart_files = [path for path in files if path.name.lower().endswith(chart_exts)]
    if not chart_files:
        check.errors.append("没有 BMS/BMSON 谱面文件")
    info = get_dir_bms_info(dir_path)
    if info is None:
        check.errors.append("BMS/BMSON 文件无法解析")
    for path in files:
        if path.stat().st_size == 0 and path.name.lower().endswith(media_exts):
            check.warnings.append(f"0 字节媒体文件：{path.name}")
        if path.suffix.lower() == ".wav":
            check.errors.append(f"HQ 转换未完成，仍有 WAV：{path.name}")
    if len(chart_files) > 4:
        check.warnings.append(f"谱面文件较多（{len(chart_files)} 个），请抽查")
    return check

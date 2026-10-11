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


def _wav_format(path: Path) -> str:
    """识别 WAV 编码：float（flac 不支持）、pcm 或其它。遍历 RIFF chunk。"""
    try:
        with path.open("rb") as handle:
            header = handle.read(12)
            if len(header) < 12 or header[:4] != b"RIFF" or header[8:12] != b"WAVE":
                return "unknown"
            for _ in range(64):
                chunk_header = handle.read(8)
                if len(chunk_header) < 8:
                    return "unknown"
                chunk_id = chunk_header[:4]
                chunk_size = int.from_bytes(chunk_header[4:8], "little")
                if chunk_id == b"fmt ":
                    fmt = handle.read(min(chunk_size, 16))
                    if len(fmt) < 16:
                        return "unknown"
                    fmt_tag = int.from_bytes(fmt[0:2], "little")
                    bits = int.from_bytes(fmt[14:16], "little")
                    if fmt_tag == 3:
                        return f"float{bits}"
                    if fmt_tag == 1:
                        return f"pcm{bits}"
                    if fmt_tag == 0xFFFE:
                        return f"extensible{bits}"
                    return f"tag{fmt_tag}"
                handle.seek(chunk_size + (chunk_size % 2), 1)
    except OSError:
        return "unreadable"
    return "unknown"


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
    files = [path for path in dir_path.rglob("*") if path.is_file()]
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
            wav_format = _wav_format(path)
            if wav_format.startswith("float"):
                check.warnings.append(f"保留浮点 WAV（flac 编码器不支持）：{path.name}")
            else:
                check.warnings.append(f"未转换的 WAV（{wav_format}）：{path.name}")
    if len(chart_files) > 4:
        check.warnings.append(f"谱面文件较多（{len(chart_files)} 个），请抽查")
    return check

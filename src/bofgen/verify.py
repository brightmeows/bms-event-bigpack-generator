"""作品校验：打包前的逐作品检查。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from bms import CHART_FILE_EXTS, MEDIA_FILE_EXTS, BMSInfo, get_dir_bms_info

from .paths import Paths

NAMED_DIR_RE = re.compile(r"^\d+\. .+ \[.+\]$")

# WAV 头解析常量
RIFF_HEADER_SIZE = 12
RIFF_CHUNK_HEADER_SIZE = 8
WAV_FMT_MIN_SIZE = 16
MAX_RIFF_CHUNKS = 64
WAV_FORMAT_PCM = 1
WAV_FORMAT_FLOAT = 3
WAV_FORMAT_EXTENSIBLE = 0xFFFE
WAV_FORMAT_NAMES = {
    WAV_FORMAT_PCM: "pcm",
    WAV_FORMAT_FLOAT: "float",
    WAV_FORMAT_EXTENSIBLE: "extensible",
}
# 谱面文件数超过该值时提示抽查
CHART_FILE_WARN_COUNT = 4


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


def _parse_wav_fmt(path: Path) -> tuple[int | None, int]:
    """解析 RIFF 头，返回 (format tag, 位宽)；结构异常时返回 (None, 0)。"""
    with path.open("rb") as handle:
        header = handle.read(RIFF_HEADER_SIZE)
        if len(header) < RIFF_HEADER_SIZE or header[:4] != b"RIFF" or header[8:12] != b"WAVE":
            return None, 0
        for _ in range(MAX_RIFF_CHUNKS):
            chunk_header = handle.read(RIFF_CHUNK_HEADER_SIZE)
            if len(chunk_header) < RIFF_CHUNK_HEADER_SIZE:
                return None, 0
            chunk_id = chunk_header[:4]
            chunk_size = int.from_bytes(chunk_header[4:8], "little")
            if chunk_id == b"fmt ":
                fmt = handle.read(min(chunk_size, WAV_FMT_MIN_SIZE))
                if len(fmt) < WAV_FMT_MIN_SIZE:
                    return None, 0
                return int.from_bytes(fmt[0:2], "little"), int.from_bytes(fmt[14:16], "little")
            handle.seek(chunk_size + (chunk_size % 2), 1)
    return None, 0


def _wav_format(path: Path) -> str:
    """识别 WAV 编码：float（flac 不支持）、pcm 或其它。"""
    try:
        fmt_tag, bits = _parse_wav_fmt(path)
    except OSError:
        return "unreadable"
    if fmt_tag is None:
        return "unknown"
    name = WAV_FORMAT_NAMES.get(fmt_tag)
    return f"{name}{bits}" if name else f"tag{fmt_tag}"


def _find_bms_info(dir_path: Path, chart_files: list[Path]) -> BMSInfo | None:
    """先读作品根，再逐个尝试谱面所在子目录。"""
    info = get_dir_bms_info(dir_path)
    if info is not None:
        return info
    for chart_dir in sorted({path.parent for path in chart_files}):
        info = get_dir_bms_info(chart_dir)
        if info is not None:
            return info
    return None


def verify_dir(no: int, dir_path: Path) -> WorkCheck:
    """校验指定作品目录；目录名、谱面与 WAV 状态一次查完。"""
    check = WorkCheck(no=no)
    check.dir_path = dir_path
    if not NAMED_DIR_RE.match(dir_path.name):
        check.errors.append(f"目录命名不符合 <no>. <title> [<artist>]：{dir_path.name}")
    files = [path for path in dir_path.rglob("*") if path.is_file()]
    chart_files = [path for path in files if path.name.lower().endswith(CHART_FILE_EXTS)]
    if not chart_files:
        check.errors.append("没有 BMS/BMSON 谱面文件")
    info = _find_bms_info(dir_path, chart_files)
    if info is None:
        check.errors.append("BMS/BMSON 文件无法解析")
    for path in files:
        if path.stat().st_size == 0 and path.name.lower().endswith(MEDIA_FILE_EXTS):
            check.warnings.append(f"0 字节媒体文件：{path.name}")
        if path.suffix.lower() == ".wav":
            wav_format = _wav_format(path)
            if wav_format.startswith("float"):
                check.warnings.append(f"保留浮点 WAV（flac 编码器不支持）：{path.name}")
            else:
                check.warnings.append(f"未转换的 WAV（{wav_format}）：{path.name}")
    if len(chart_files) > CHART_FILE_WARN_COUNT:
        check.warnings.append(f"谱面文件较多（{len(chart_files)} 个），请抽查")
    return check


def verify_work(paths: Paths, no: int) -> WorkCheck:
    dir_path = find_work_dir(paths.event_dir, no)
    if dir_path is None:
        check = WorkCheck(no=no)
        check.errors.append("作品目录不存在")
        return check
    return verify_dir(no, dir_path)

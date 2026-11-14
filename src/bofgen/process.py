"""处理：把原始包解压、命名并 HQ 化到作品目录。

复用 bms-resource-scripts 的函数：解压（fs.rawpack）、目录命名
（options.bms_folder）、音频 HQ 化与冗余媒体清理（media.audio、
options.bms_folder_bigpack）。处理成功的作品会删除其原始包；失败保留。
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import zlib
from dataclasses import dataclass, field
from pathlib import Path

from fs.move import move_elements_across_dir
from fs.rawpack import move_out_files_in_folder_in_cache_dir, unzip_file_to_cache_dir
from media.audio import AUDIO_PRESET_FLAC, transfer_audio_by_format_in_dir
from options.bms_folder import append_name_by_bms
from options.bms_folder_bigpack import REMOVE_MEDIA_RULE_ORAJA, remove_unneed_media_files

from .paths import Paths
from .snapshot import Snapshot, Work
from .verify import WorkCheck, find_raw_files, find_work_dir, verify_work

LOGGER = logging.getLogger("bofgen.process")

ARCHIVE_SUFFIXES = (".zip", ".7z", ".rar")
CHART_SUFFIXES = (".bms", ".bme", ".bml", ".pms", ".bmson")
ARCHIVE_MAGIC = (b"PK\x03\x04", b"7z\xbc\xaf\x27\x1c", b"Rar!")


@dataclass
class ProcessResult:
    no: int
    status: str  # processed | skipped | pending | failed
    dir_name: str = ""
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status in {"processed", "skipped"}


def _extract_nested(cache_dir: Path, max_rounds: int = 3) -> None:
    """展开文件夹压缩包里嵌套的作品压缩包（如 Dropbox 文件夹整包下载）。

    仅当目录里除压缩包外没有其它文件、也没有谱面文件时才继续展开，
    避免把作品自带的可选附件包也解开。
    """
    for _ in range(max_rounds):
        entries = list(cache_dir.iterdir())
        archives = [path for path in entries if path.is_file() and path.suffix.lower() in ARCHIVE_SUFFIXES]
        if not archives:
            return
        has_chart = any(path.is_file() and path.name.lower().endswith(CHART_SUFFIXES) for path in cache_dir.rglob("*"))
        has_other = any(path.is_file() and path.suffix.lower() not in ARCHIVE_SUFFIXES for path in entries)
        if has_chart or has_other:
            return
        for archive in archives:
            unzip_file_to_cache_dir(archive, cache_dir)
            _ensure_writable_dirs(cache_dir)
        for archive in archives:
            if archive.exists():
                archive.unlink()
        move_out_files_in_folder_in_cache_dir(cache_dir)


def _ensure_writable_dirs(root: Path) -> None:
    """归档（常见于 RAR）会把只读权限位带进解压结果，补上当前用户写权限。"""
    for path in (root, *root.rglob("*")):
        if not path.stat().st_mode & 0o200:
            path.chmod(path.stat().st_mode | 0o200)


def _is_archive(path: Path) -> bool:
    """按文件头判断是否为压缩包；下载层纠错不认的裸文件后缀可能仍是 .zip。"""
    with path.open("rb") as handle:
        head = handle.read(8)
    return head.startswith(ARCHIVE_MAGIC)


def _is_chart_text(path: Path) -> bool:
    """裸文本里的 BMS 谱面：同时出现 #TITLE 与 #BPM/#WAV 才认。"""
    with path.open("rb") as handle:
        head = handle.read(8192)
    text = head.decode("utf-8", errors="ignore").lower()
    return "#title" in text and ("#bpm" in text or "#wav" in text)


def _naked_extension(path: Path, is_chart: bool) -> str:
    if is_chart:
        return ".bms"
    with path.open("rb") as handle:
        head = handle.read(12)
    candidates = (
        (head[:4] == b"RIFF" and head[8:12] == b"AVI ", ".avi"),
        (head[:4] == b"RIFF" and head[8:12] == b"WAVE", ".wav"),
        (head[:4] == b"OggS", ".ogg"),
        (head[:4] == b"fLaC", ".flac"),
        (head[4:8] == b"ftyp", ".mp4"),
        (head[:3] == b"\xff\xd8\xff", ".jpg"),
        (head[:8] == b"\x89PNG\r\n\x1a\n", ".png"),
    )
    return next((extension for matched, extension in candidates if matched), path.suffix or ".bin")


def _naked_name(path: Path, is_chart: bool) -> str:
    """去掉下载层加的 ``<no> `` 前缀与占位扩展名，得到作品内文件名。"""
    stem = re.sub(r"^\d+\s+", "", path.name)
    stem = re.sub(r"\.(zip|7z|rar)$", "", stem, flags=re.IGNORECASE)
    stem = stem.replace("\\", "_").replace("/", "_")
    return f"{stem}{_naked_extension(path, is_chart)}"


def _crc32(path: Path) -> int:
    digest = 0
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest = zlib.crc32(chunk, digest)
    return digest


def _same_content(left: Path, right: Path) -> bool:
    return left.stat().st_size == right.stat().st_size and _crc32(left) == _crc32(right)


def _chart_parent(cache_dir: Path) -> Path:
    """裸谱面优先并入主包谱面所在目录；有多个谱面目录时退回解包根。"""
    parents = {path.parent for path in cache_dir.rglob("*") if path.is_file() and path.suffix.lower() in CHART_SUFFIXES}
    return next(iter(parents)) if len(parents) == 1 else cache_dir


def _unpack_naked(cache_dir: Path, raw: Path) -> None:
    """把非压缩包补充件（裸视频、单独谱面）放进解包结果。"""
    is_chart = _is_chart_text(raw)
    if not is_chart:
        existing = [path for path in cache_dir.rglob("*") if path.is_file() and _same_content(raw, path)]
        if existing:
            LOGGER.info("No.%s 裸文件 %s 与包内 %s 内容相同，跳过", raw.name.split(" ", 1)[0], raw.name, existing[0])
            return
    target_dir = _chart_parent(cache_dir)
    dest = target_dir / _naked_name(raw, is_chart)
    counter = 2
    while dest.exists() and not _same_content(raw, dest):
        dest = target_dir / f"{dest.stem}_{counter}{dest.suffix}"
        counter += 1
    if dest.exists():
        return
    shutil.copy2(raw, dest)


def _unpack_raws(paths: Paths, work: Work, raws: list[Path], target: Path | None = None) -> Path:
    cache_dir = paths.cache_dir / f"work-{work.no}"
    if cache_dir.exists():
        # 上轮失败的残留可能含只读目录，先补权再清
        _ensure_writable_dirs(cache_dir)
        shutil.rmtree(cache_dir)
    cache_dir.mkdir(parents=True)
    archives = [raw for raw in raws if _is_archive(raw)]
    naked = [raw for raw in raws if raw not in archives]
    for raw in archives:
        unzip_file_to_cache_dir(raw, cache_dir)
        _ensure_writable_dirs(cache_dir)
        move_out_files_in_folder_in_cache_dir(cache_dir)
        _extract_nested(cache_dir)
    for raw in naked:
        _unpack_naked(cache_dir, raw)
    _ensure_writable_dirs(cache_dir)
    if target is None:
        target = paths.event_dir / str(work.no)
    target.mkdir(parents=True, exist_ok=True)
    move_elements_across_dir(cache_dir, target)
    if cache_dir.exists() and not any(cache_dir.iterdir()):
        cache_dir.rmdir()
    return target


def _walk_dirs(root: Path) -> list[Path]:
    dirs = [root]
    dirs.extend(child for child in sorted(root.rglob("*")) if child.is_dir())
    return dirs


def _ensure_flac_on_path(paths: Paths) -> None:
    """上游 HQ 转换经 PATH 查找 flac；配置为绝对路径时把所在目录前置进 PATH。"""
    configured = paths.tools.flac
    if configured is None:
        return
    candidate = Path(configured).expanduser()
    if candidate.is_absolute():
        os.environ["PATH"] = f"{candidate.parent}{os.pathsep}{os.environ.get('PATH', '')}"


def _transfer_audio_recursive(work_dir: Path) -> None:
    """递归转换作品目录（含子目录）中的所有 WAV。"""
    for dir_path in _walk_dirs(work_dir):
        has_wav = any(path.is_file() and path.suffix.lower() == ".wav" for path in dir_path.iterdir())
        if has_wav:
            transfer_audio_by_format_in_dir(
                dir_path, ["wav"], [AUDIO_PRESET_FLAC], remove_origin_file_when_success=True
            )


def process_work(
    paths: Paths, work: Work, force_reconvert: bool = False, force_reunpack: bool = False
) -> ProcessResult:
    result = ProcessResult(no=work.no, status="pending")
    raws = find_raw_files(paths.raw_dir, work.no) + find_raw_files(paths.manual_dir, work.no)
    existing = find_work_dir(paths.event_dir, work.no)
    if force_reunpack and not raws:
        # 强制重解必须有原始包；否则旧目录校验通过会被当成 skipped，修订静默漏交付
        result.status = "failed"
        result.dir_name = existing.name if existing is not None else ""
        result.errors.append("请求强制重解，但没有原始包；先重新下载")
        return result
    if force_reunpack and existing is not None and raws:
        # type 3 修订重解：现有目录整个替换成新包内容（先在 update-plan 阶段留基准清单）
        shutil.rmtree(existing, ignore_errors=True)
        existing = None
    if existing is not None and existing.name.strip().isdigit():
        if raws:
            shutil.rmtree(existing, ignore_errors=True)
            existing = None
        else:
            result.status = "failed"
            result.errors.append("存在未命名的残留目录且没有原始包，需人工检查")
            return result
    if existing is not None and not existing.name.strip().isdigit() and not force_reconvert:
        check = verify_work(paths, work.no)
        if check.ok:
            result.status = "skipped"
            result.dir_name = existing.name
            result.warnings.extend(check.warnings)
            _cleanup_raws(paths, work.no, raws)
            return result
        if not raws:
            result.status = "failed"
            result.dir_name = existing.name
            result.errors.extend(check.errors)
            return result
    if not raws and (existing is None or not any(existing.iterdir())):
        return result  # pending：尚未下载
    try:
        if raws:
            target = existing if existing is not None and not existing.name.strip().isdigit() else None
            _unpack_raws(paths, work, raws, target=target)
        append_name_by_bms(paths.event_dir)
        work_dir = _require_work_dir(paths, work.no)
        _transfer_audio_recursive(work_dir)
        result.status = "processed"
    except Exception as exc:  # noqa: BLE001 - 逐作品隔离，失败不阻塞其余作品
        result.status = "failed"
        result.errors.append(f"{type(exc).__name__}: {exc}")
        return result

    check = verify_work(paths, work.no)
    result.dir_name = check.dir_path.name if check.dir_path else ""
    result.warnings.extend(check.warnings)
    result.errors.extend(check.errors)
    if check.ok:
        _cleanup_raws(paths, work.no, raws)
    else:
        result.status = "failed"
    return result


def _require_work_dir(paths: Paths, no: int) -> Path:
    work_dir = find_work_dir(paths.event_dir, no)
    if work_dir is None:
        msg = "解压与命名后仍未找到作品目录"
        raise RuntimeError(msg)
    return work_dir


def _cleanup_raws(paths: Paths, no: int, raws: list[Path]) -> None:
    for raw in raws:
        try:
            raw.unlink()
        except OSError as exc:
            LOGGER.warning("No.%s 删除原始包失败：%s（%s）", no, raw, exc)
    state_dir = paths.cache_dir / f"work-{no}"
    if state_dir.exists():
        shutil.rmtree(state_dir, ignore_errors=True)


def process_all(
    paths: Paths,
    snapshot: Snapshot,
    remove_media: bool = True,
    prior_state: dict[str, object] | None = None,
    force_reconvert: bool = False,
    force_reunpack: bool = False,
) -> dict[int, ProcessResult]:
    results: dict[int, ProcessResult] = {}
    prior = prior_state or {}
    _ensure_flac_on_path(paths)
    for work in snapshot.revealed:
        previous = prior.get(str(work.no))
        dir_path = find_work_dir(paths.event_dir, work.no)
        if (
            not force_reconvert
            and not force_reunpack
            and isinstance(previous, dict)
            and previous.get("status") in {"processed", "skipped"}
            and dir_path is not None
        ):
            results[work.no] = ProcessResult(
                no=work.no,
                status=str(previous.get("status")),
                # 以磁盘上的实际目录名为准，避免外部改名后状态里留着旧名
                dir_name=dir_path.name,
                warnings=list(previous.get("warnings", [])),
            )
            continue
        result = process_work(paths, work, force_reconvert=force_reconvert, force_reunpack=force_reunpack)
        results[work.no] = result
        if result.status == "processed":
            LOGGER.info("No.%s 处理完成：%s", work.no, result.dir_name or work.title)
        elif result.status == "failed":
            LOGGER.warning("No.%s 处理失败：%s", work.no, "；".join(result.errors))
    if remove_media:
        LOGGER.info("清理冗余媒体文件")
        remove_unneed_media_files(paths.event_dir, rule=REMOVE_MEDIA_RULE_ORAJA)
    return results


def save_process_state(paths: Paths, results: dict[int, ProcessResult]) -> None:
    state = load_process_state(paths)
    works = state.get("works")
    if not isinstance(works, dict):
        works = {}

    for no, result in results.items():
        works[str(no)] = {
            "status": result.status,
            "dir": result.dir_name,
            "warnings": result.warnings,
            "errors": result.errors,
        }
    state["works"] = works
    paths.process_json.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def load_process_state(paths: Paths) -> dict[str, object]:
    if paths.process_json.is_file():
        return dict(json.loads(paths.process_json.read_text(encoding="utf-8")))
    return {}


def write_failed_report(
    paths: Paths, results: dict[int, ProcessResult], checks: dict[int, WorkCheck] | None = None
) -> list[int]:
    failing = sorted(
        no
        for no, result in results.items()
        if result.status == "failed" or (checks is not None and not checks.get(no, WorkCheck(no)).ok)
    )
    lines = ["# 处理与校验失败清单", ""]
    if not failing:
        lines.append("无。")
    for no in failing:
        result = results.get(no)
        lines.append(f"## No.{no}")
        if result is not None:
            lines.extend(f"- {error}" for error in result.errors)
            if result.status != "failed":
                lines.append(f"- 状态：{result.status}")
        check = checks.get(no) if checks else None
        if check is not None:
            lines.extend(f"- 校验错误：{error}" for error in check.errors)
        lines.append("")
    (paths.staging / "processing-failed.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return failing

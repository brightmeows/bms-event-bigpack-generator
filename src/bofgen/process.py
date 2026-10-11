"""处理：把原始包解压、命名并 HQ 化到作品目录。

复用 bms-resource-scripts 的函数：解压（fs.rawpack）、目录命名
（options.bms_folder）、音频 HQ 化与冗余媒体清理（media.audio、
options.bms_folder_bigpack）。处理成功的作品会删除其原始包；失败保留。
"""

from __future__ import annotations

import json
import logging
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from .paths import Paths
from .snapshot import Snapshot, Work
from .verify import WorkCheck, find_raw_files, find_work_dir, verify_work

LOGGER = logging.getLogger("bofgen.process")

ARCHIVE_SUFFIXES = (".zip", ".7z", ".rar")
CHART_SUFFIXES = (".bms", ".bme", ".bml", ".pms", ".bmson")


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


def _import_scripts(paths: Paths) -> dict[str, object]:
    from .bootstrap import ensure_scripts_importable

    ensure_scripts_importable(paths.scripts_dir)
    from fs.move import move_elements_across_dir
    from fs.rawpack import move_out_files_in_folder_in_cache_dir, unzip_file_to_cache_dir
    from media.audio import AUDIO_PRESET_FLAC, transfer_audio_by_format_in_dir
    from options.bms_folder import append_name_by_bms
    from options.bms_folder_bigpack import REMOVE_MEDIA_RULE_ORAJA, remove_unneed_media_files

    return {
        "move_elements_across_dir": move_elements_across_dir,
        "move_out_files_in_folder_in_cache_dir": move_out_files_in_folder_in_cache_dir,
        "unzip_file_to_cache_dir": unzip_file_to_cache_dir,
        "transfer_audio": transfer_audio_by_format_in_dir,
        "AUDIO_PRESET_FLAC": AUDIO_PRESET_FLAC,
        "append_name_by_bms": append_name_by_bms,
        "remove_unneed_media_files": remove_unneed_media_files,
        "REMOVE_MEDIA_RULE_ORAJA": REMOVE_MEDIA_RULE_ORAJA,
    }


def _extract_nested(unzip: object, flatten: object, cache_dir: Path, max_rounds: int = 3) -> None:
    """展开文件夹压缩包里嵌套的作品压缩包（如 Dropbox 文件夹整包下载）。

    仅当目录里除压缩包外没有其它文件、也没有谱面文件时才继续展开，
    避免把作品自带的可选附件包也解开。
    """
    assert callable(unzip) and callable(flatten)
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
            unzip(archive, cache_dir)
        for archive in archives:
            if archive.exists():
                archive.unlink()
        flatten(cache_dir)


def _unpack_raws(
    paths: Paths, work: Work, raws: list[Path], scripts: dict[str, object], target: Path | None = None
) -> Path:
    cache_dir = paths.cache_dir / f"work-{work.no}"
    if cache_dir.exists():
        shutil.rmtree(cache_dir)
    cache_dir.mkdir(parents=True)
    unzip = scripts["unzip_file_to_cache_dir"]
    flatten = scripts["move_out_files_in_folder_in_cache_dir"]
    assert callable(unzip) and callable(flatten)
    for raw in raws:
        unzip(raw, cache_dir)
        flatten(cache_dir)
        _extract_nested(unzip, flatten, cache_dir)
    if target is None:
        target = paths.event_dir / str(work.no)
    target.mkdir(parents=True, exist_ok=True)
    move = scripts["move_elements_across_dir"]
    assert callable(move)
    move(cache_dir, target)
    if cache_dir.exists() and not any(cache_dir.iterdir()):
        cache_dir.rmdir()
    return target


def _walk_dirs(root: Path) -> list[Path]:
    dirs = [root]
    for child in sorted(root.rglob("*")):
        if child.is_dir():
            dirs.append(child)
    return dirs


def _transfer_audio_recursive(transfer: object, preset: object, work_dir: Path) -> None:
    """递归转换作品目录（含子目录）中的所有 WAV。"""
    assert callable(transfer)
    for dir_path in _walk_dirs(work_dir):
        has_wav = any(path.is_file() and path.suffix.lower() == ".wav" for path in dir_path.iterdir())
        if has_wav:
            transfer(dir_path, ["wav"], [preset], remove_origin_file_when_success=True)


def process_work(paths: Paths, work: Work, scripts: dict[str, object], force_reconvert: bool = False) -> ProcessResult:
    result = ProcessResult(no=work.no, status="pending")
    raws = find_raw_files(paths.raw_dir, work.no) + find_raw_files(paths.manual_dir, work.no)
    existing = find_work_dir(paths.event_dir, work.no)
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
    if not raws:
        if existing is None or not any(existing.iterdir()):
            return result  # pending：尚未下载
    try:
        if raws:
            target = existing if existing is not None and not existing.name.strip().isdigit() else None
            _unpack_raws(paths, work, raws, scripts, target=target)
        append_name_by_bms = scripts["append_name_by_bms"]
        assert callable(append_name_by_bms)
        append_name_by_bms(paths.event_dir)
        work_dir = find_work_dir(paths.event_dir, work.no)
        if work_dir is None:
            raise RuntimeError("解压与命名后仍未找到作品目录")
        transfer = scripts["transfer_audio"]
        preset = scripts["AUDIO_PRESET_FLAC"]
        _transfer_audio_recursive(transfer, preset, work_dir)
        result.status = "processed"
    except Exception as exc:  # noqa: BLE001 - 逐作品隔离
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


def _cleanup_raws(paths: Paths, no: int, raws: list[Path]) -> None:
    for raw in raws:
        try:
            raw.unlink()
        except OSError as exc:
            LOGGER.warning("No.%s 删除原始包失败：%s（%s）", no, raw, exc)
    for state_dir in (paths.cache_dir / f"work-{no}",):
        if state_dir.exists():
            shutil.rmtree(state_dir, ignore_errors=True)


def process_all(
    paths: Paths,
    snapshot: Snapshot,
    remove_media: bool = True,
    prior_state: dict[str, object] | None = None,
    force_reconvert: bool = False,
) -> dict[int, ProcessResult]:
    scripts = _import_scripts(paths)
    results: dict[int, ProcessResult] = {}
    prior = prior_state or {}
    for work in snapshot.revealed:
        previous = prior.get(str(work.no))
        if (
            not force_reconvert
            and isinstance(previous, dict)
            and previous.get("status") in {"processed", "skipped"}
            and find_work_dir(paths.event_dir, work.no) is not None
        ):
            results[work.no] = ProcessResult(
                no=work.no,
                status=str(previous.get("status")),
                dir_name=str(previous.get("dir", "")),
                warnings=list(previous.get("warnings", [])),
            )
            continue
        result = process_work(paths, work, scripts, force_reconvert=force_reconvert)
        results[work.no] = result
        if result.status == "processed":
            LOGGER.info("No.%s 处理完成：%s", work.no, result.dir_name or work.title)
        elif result.status == "failed":
            LOGGER.warning("No.%s 处理失败：%s", work.no, "；".join(result.errors))
    if remove_media:
        remove = scripts["remove_unneed_media_files"]
        rule = scripts["REMOVE_MEDIA_RULE_ORAJA"]
        assert callable(remove)
        LOGGER.info("清理冗余媒体文件")
        remove(paths.event_dir, rule=rule)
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

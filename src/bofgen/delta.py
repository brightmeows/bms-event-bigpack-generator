"""delta：按“当前作品目录减去已交付清单”对账，产出三类更新包。

口径（requirement-append 第十二节）：差量基准是全部已交付内容的文件级
清单（本机增量层与 migrated 网盘层，汇总于暂存 ``archive-manifest.json``），
按（作品编号，相对路径）与当前目录逐文件 CRC32 比对；目录有而基准无的
进更新包——未交付编号整目录进 type 1/type 2，已交付编号的差量进 type 3。
出包后自动重列新包清单与预期对账，不匹配即报错。

与 ``update-plan`` 正交：后者做快照字段对比、检出修订并引导重解；本命令
只负责把“已经变了的目录”正确交付，不依赖 ``update-baseline``。

FS 归类：FINAL STRIKER 在揭示前的冻结快照里是 ``--------`` 占位行，从最早
一份历史快照提取 FS 编号集合，并与已交付归档的编号交叉验证；提取失败时
用 ``--fs-nos`` 人工兜底。
"""

from __future__ import annotations

import csv
import json
import logging
import re
import shutil
import zlib
from pathlib import Path
from typing import TypedDict

from .config import resolve_executable
from .pack import (
    DEFAULT_SEVEN_ZIP,
    GIB,
    WorkEntry,
    archive_manifest_of,
    archive_metadata,
    archive_name,
    archive_ranges,
    assert_archives_present,
    assert_targets_not_historical,
    create_archive,
    emit_archives,
    frozen_date,
    latest_delivered_files,
    load_archive_manifest,
    save_archive_manifest,
    split_works,
    verify_archive,
    work_metadata,
)
from .pack import (
    pack as run_pack,
)
from .paths import Paths
from .select import SelectionTable
from .snapshot import Snapshot, load_snapshot
from .state import write_text_atomic
from .verify import find_work_dir

LOGGER = logging.getLogger("bofgen.delta")

UPDATE_BUILD_DIRNAME = "delta-build"
DELTA_REPORT_FILENAME = "delta-report.json"
NO_RE = re.compile(r"^(\d+)\.")


class FileMeta(TypedDict):
    """作品目录单文件的差量字段（CRC32 十六进制与字节数）。"""

    crc: str
    size: int


def _work_no(dir_name: str) -> int | None:
    m = NO_RE.match(dir_name)
    return int(m.group(1)) if m else None


def build_baseline(
    manifest: dict[str, dict[str, dict[str, object]]],
) -> dict[int, dict[str, set[str]]]:
    """把各归档清单汇成差量基准：编号 -> 相对路径 -> 出现过的 CRC 集合。

    同一相对路径的多个交付版本都算已交付（目录停在任一版本均不算差量）。
    """
    baseline: dict[int, dict[str, set[str]]] = {}
    for files in manifest.values():
        for path, meta in files.items():
            top, sep, rel = path.partition("/")
            no = _work_no(top) if sep else None
            if no is None or not rel:
                continue
            baseline.setdefault(no, {}).setdefault(rel, set()).add(str(meta["crc"]))
    return baseline


def scan_event_dir(paths: Paths) -> dict[int, dict[str, FileMeta]]:
    """扫描作品目录：编号 -> {相对路径: {crc, size}}。"""
    result: dict[int, dict[str, FileMeta]] = {}
    for entry in sorted(paths.event_dir.iterdir()):
        if not entry.is_dir():
            continue
        no = _work_no(entry.name)
        if no is None or entry.name.strip().isdigit():
            continue
        files: dict[str, FileMeta] = {}
        for path in sorted(entry.rglob("*")):
            if not path.is_file():
                continue
            crc = 0
            size = 0
            with path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    crc = zlib.crc32(chunk, crc)
                    size += len(chunk)
            files[path.relative_to(entry).as_posix()] = {"crc": f"{crc:08X}", "size": size}
        result[no] = files
    return result


def missing_required_dirs(
    snapshot: Snapshot,
    table: SelectionTable,
    baseline: dict[int, dict[str, set[str]]],
    dir_files: dict[int, dict[str, FileMeta]],
) -> list[int]:
    """已揭示、未 skip、尚未交付，却没有作品目录的编号。"""
    required = {work.no for work in snapshot.revealed} - set(table.skipped) - set(baseline)
    return sorted(no for no in required if no not in dir_files)


def extract_fs_nos(paths: Paths, snapshot_id: str) -> tuple[set[int], str]:
    """从最早一份历史冻结快照的占位行提取 FS 编号；返回 (集合, 来源文件名)。"""
    candidates = sorted(paths.staging.glob(f"snapshot-{snapshot_id}-*.toml"))
    if not candidates:
        return set(), ""
    source = candidates[0]
    works = load_snapshot(source).works
    return {work.no for work in works if not work.is_revealed}, source.name


def manifest_nos_by_type(paths: Paths) -> tuple[set[int], set[int]]:
    """manifest 归档名里的 (GENERAL 编号, FINAL-STRIKER 编号)。"""
    general: set[int] = set()
    fs: set[int] = set()
    manifest = paths.packages_dir / "manifest.csv"
    if not manifest.is_file():
        return general, fs
    with manifest.open("r", encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            name = row.get("archive", "")
            no = row.get("no", "").strip()
            if not no.isdigit():
                continue
            if "NEW-GENERAL" in name:
                general.add(int(no))
            elif "FINAL-STRIKER" in name:
                fs.add(int(no))
    return general, fs


def _resolve_fs_nos(paths: Paths, fs_nos: set[int] | None) -> set[int]:
    """FS 集合 = 占位提取 ∪ 已交付 FS 包反推。

    FINAL STRIKER 是评价期追加揭示的，没有单一历史快照含全部占位；
    已交付 FS 包的编号从 manifest 归档名反推，完全可靠。剩余风险是
    “追加揭示且从未占位过的新 FS”，会在报告中以 new_fs 列表暴露供人工复核。
    """
    general_delivered, fs_delivered = manifest_nos_by_type(paths)
    if fs_nos is None:
        extracted, source = extract_fs_nos(paths, paths.snapshot_id)
        fs_nos = extracted | fs_delivered
        LOGGER.info(
            "FS 编号：占位提取 %s 个（%s）∪ 已交付反推 %s 个 = %s 个",
            len(extracted),
            source or "无历史快照",
            len(fs_delivered),
            len(fs_nos),
        )
    conflict = fs_nos & general_delivered
    if conflict:
        # 历史类型变更（如 20261020 实测 No.266 先归 GENERAL 后归 FS）：
        # 已交付编号不参与 new_nos 分类，冲突无害，按最新交付类型归 FS。
        LOGGER.warning(
            "编号 %s 曾以 GENERAL 交付、后归 FINAL STRIKER，按最新交付类型归 FS",
            sorted(conflict),
        )
    return fs_nos


def _archives_of(summary: dict[str, object]) -> list[str]:
    """从 pack/delta 摘要里取本次产出归档名列表。"""
    archives = summary.get("archives")
    return [str(name) for name in archives] if isinstance(archives, list) else []


def _verify_output(
    paths: Paths,
    archives: list[Path],
    expected: dict[int, dict[str, str]],
    seven_zip: str,
) -> None:
    """出包后硬校验：重列新归档清单与预期差量双向对账，不匹配即抛错。"""
    actual: dict[int, dict[str, str]] = {}
    for archive in archives:
        for path, meta in archive_manifest_of(archive, seven_zip).items():
            top, sep, rel = path.partition("/")
            no = _work_no(top) if sep else None
            if no is None or not rel:
                continue
            actual.setdefault(no, {})[rel] = str(meta["crc"])
    missing = extra = mismatch = 0
    for no, files in expected.items():
        for rel, crc in files.items():
            got = actual.get(no, {}).get(rel)
            if got is None:
                missing += 1
                LOGGER.error("缺少：%s / %s", no, rel)
            elif got != crc:
                mismatch += 1
                LOGGER.error("CRC 不符：%s / %s（期望 %s，实际 %s）", no, rel, crc, got)
    for no, files in actual.items():
        for rel in files:
            if rel not in expected.get(no, {}):
                extra += 1
                LOGGER.error("多余：%s / %s", no, rel)
    if missing or extra or mismatch:
        msg = f"出包对账未通过（缺 {missing}、多 {extra}、错 {mismatch}）"
        raise RuntimeError(msg)


def delta(
    paths: Paths,
    snapshot: Snapshot,
    table: SelectionTable,
    limit: int = 4 * GIB,
    dry_run: bool = False,
    fs_nos: set[int] | None = None,
) -> dict[str, object]:
    """对账并产出三类更新包；返回摘要（同时落盘 ``delta-report.json``）。"""
    historical = assert_archives_present(paths)

    manifest = load_archive_manifest(paths)
    seven_zip = resolve_executable(paths.tools.seven_zip, DEFAULT_SEVEN_ZIP)
    backfilled = 0
    for archive in sorted(paths.packages_dir.glob("*.7z")):
        if archive.name not in manifest:
            manifest[archive.name] = archive_manifest_of(archive, seven_zip)
            backfilled += 1
    if backfilled:
        save_archive_manifest(paths, manifest)
        LOGGER.info("清单回填：%s 个归档现算入状态", backfilled)
    baseline = build_baseline(manifest)

    dir_files = scan_event_dir(paths)
    fs_resolved = _resolve_fs_nos(paths, fs_nos)

    snapshot_nos = {work.no for work in snapshot.revealed}
    registered_nos = {work.no for work in snapshot.works}
    for no in sorted(set(dir_files) - snapshot_nos):
        if no in registered_nos:
            LOGGER.warning("No.%s 未揭示（公开终了或 FS 占位），目录保留，不参与本轮出包", no)
    unknown = sorted(set(dir_files) - registered_nos)
    if unknown:
        msg = f"目录里有快照未登记的作品，请先刷新快照并冻结：{unknown}"
        raise RuntimeError(msg)

    missing = missing_required_dirs(snapshot, table, baseline, dir_files)
    new_nos = sorted(set(dir_files) - set(baseline))
    new_general = [no for no in new_nos if no not in fs_resolved]
    new_fs = [no for no in new_nos if no in fs_resolved]
    update: dict[int, list[str]] = {}
    for no in sorted(set(dir_files) & set(baseline)):
        changed = [rel for rel, meta in dir_files[no].items() if meta["crc"] not in baseline[no].get(rel, set())]
        if changed:
            update[no] = changed
    disappeared = sorted(set(baseline) - set(dir_files))

    # 内容级复核：全部文件 CRC 均已在基准的作品是纯结构漂移（重解结构变化
    # 但内容相同，多为作者重传或加镜像），不进 UPDATE 包——UPDATE 不表达
    # 删除，交付换路径副本只会让应用侧新旧双份。
    structure_only: list[int] = []
    for no in list(update):
        known = set().union(*baseline[no].values()) if baseline.get(no) else set()
        # 基准里带反斜杠的路径是解压时未还原目录的缺陷；修复后必须交付新路径，
        # 不能按纯结构漂移剔除，否则应用侧仍是坏文件名。
        legacy_backslash = any("\\" in rel for rel in baseline.get(no, {}))
        if not legacy_backslash and all(meta["crc"] in known for meta in dir_files[no].values()):
            structure_only.append(no)
            del update[no]
    if structure_only:
        LOGGER.info("纯结构漂移作品不进 UPDATE 包：%s", structure_only)

    update_sizes: list[int] = [dir_files[no][rel]["size"] for no, rels in update.items() for rel in rels]
    update_bytes = sum(update_sizes)
    summary: dict[str, object] = {
        "baseline_archives": len(manifest),
        "baseline_works": len(baseline),
        "baseline_files": sum(len(files) for files in baseline.values()),
        "dir_works": len(dir_files),
        "dir_files": sum(len(files) for files in dir_files.values()),
        "new_general": new_general,
        "new_fs": new_fs,
        "update": update,
        "update_bytes": update_bytes,
        "structure_only_nos": structure_only,
        "disappeared_nos": disappeared,
        "missing": missing,
    }
    LOGGER.info(
        "对账：基准 %s 个作品 / 目录 %s 个作品；新 GENERAL %s、新 FS %s、差量 %s 个作品（%.2f GiB）",
        len(baseline),
        len(dir_files),
        len(new_general),
        len(new_fs),
        len(update),
        update_bytes / GIB,
    )
    if disappeared:
        LOGGER.info("基准有而目录没有（不表达删除，历史层保留）：%s", disappeared)

    if missing:
        LOGGER.error("未交付作品缺少作品目录，拒绝出包：%s", missing)
        LOGGER.error("先补齐下载与处理，或把确认排除的作品写入 selection-overrides.json 的 skip")
        summary["blocked"] = True
        write_text_atomic(
            paths.staging / DELTA_REPORT_FILENAME,
            json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        )
        return summary

    if dry_run:
        summary["dry_run"] = True
        write_text_atomic(
            paths.staging / DELTA_REPORT_FILENAME,
            json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        )
        return summary

    works_by_no = {work.no: work for work in snapshot.works}
    selection_by_no = {item.work.no: item for item in table.selections}

    produced: list[Path] = []
    if new_general:
        result = run_pack(paths, snapshot, table, limit=limit, pack_type=1, only_nos=set(new_general))
        if result.get("not_ready") or result.get("failing"):
            msg = f"新 GENERAL 作品未就绪或校验失败：{result.get('not_ready')} / {result.get('failing')}"
            raise RuntimeError(msg)
        produced += [paths.packages_dir / name for name in _archives_of(result)]
    if new_fs:
        result = run_pack(paths, snapshot, table, limit=limit, pack_type=2, only_nos=set(new_fs))
        if result.get("not_ready") or result.get("failing"):
            msg = f"新 FS 作品未就绪或校验失败：{result.get('not_ready')} / {result.get('failing')}"
            raise RuntimeError(msg)
        produced += [paths.packages_dir / name for name in _archives_of(result)]

    update_archives: list[Path] = []
    if update:
        entries: list[WorkEntry] = []
        for no, rels in update.items():
            work = works_by_no.get(no)
            dir_path = find_work_dir(paths.event_dir, no)
            if work is None or dir_path is None:
                msg = f"差量作品缺快照或目录：No.{no}"
                raise RuntimeError(msg)
            entries.append(
                WorkEntry(
                    work=work,
                    dir_name=dir_path.name,
                    dir_path=dir_path,
                    size=sum(dir_files[no][rel]["size"] for rel in rels),
                    selection=selection_by_no.get(no),
                    warnings=[f"UPDATE：变更 {len(rels)} 个文件"],
                )
            )
        build_root = paths.staging / UPDATE_BUILD_DIRNAME
        shutil.rmtree(build_root, ignore_errors=True)
        build_root.mkdir(parents=True)
        for entry in entries:
            target_root = build_root / entry.dir_name
            target_root.mkdir(parents=True)
            for rel in update[entry.work.no]:
                destination = target_root / rel
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(entry.dir_path / rel, destination)
        groups = split_works(entries, limit=limit)
        date = frozen_date(paths, snapshot)
        ranges = archive_ranges(groups, snapshot.min_no, None)
        update_archives = [paths.packages_dir / archive_name(paths.event, date, 3, start, end) for start, end in ranges]
        assert_targets_not_historical(update_archives, historical)
        metadata_by_archive: dict[str, dict[str, object]] = {}
        for (start, end), group, archive in zip(ranges, groups, update_archives, strict=True):
            works: list[dict[str, object]] = []
            for entry in group:
                no = entry.work.no
                old_dir, delivered = latest_delivered_files(manifest, no)
                deleted = sorted(delivered - set(dir_files[no]))
                renamed_from = old_dir if old_dir and old_dir != entry.dir_name else ""
                works.append(work_metadata(entry, update[no], deleted, renamed_from))
            metadata_by_archive[archive.name] = archive_metadata(archive, 3, start, end, works)
        for group, archive in zip(groups, update_archives, strict=True):
            create_archive(paths, archive, group, root=build_root, metadata=metadata_by_archive[archive.name])
            verify_archive(paths, archive, group)
        emit_archives(paths, groups, update_archives)
        shutil.rmtree(build_root, ignore_errors=True)
        produced += update_archives

    expected: dict[int, dict[str, str]] = {}
    for no in new_general + new_fs:
        expected[no] = {rel: str(meta["crc"]) for rel, meta in dir_files[no].items()}
    for no, rels in update.items():
        expected[no] = {rel: str(dir_files[no][rel]["crc"]) for rel in rels}
    _verify_output(paths, produced, expected, seven_zip)

    summary["archives"] = [archive.name for archive in produced]
    summary["post_check"] = "ok"
    write_text_atomic(
        paths.staging / DELTA_REPORT_FILENAME,
        json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
    )
    return summary

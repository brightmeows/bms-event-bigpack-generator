"""打包：按 4GiB 切分并生成 7z 归档、清单与 SHA-256。"""

from __future__ import annotations

import csv
import hashlib
import json
import logging
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .config import resolve_executable
from .paths import Paths
from .select import Selection, SelectionTable
from .snapshot import Snapshot, Work
from .verify import WorkCheck, find_raw_files, find_work_dir, verify_work

LOGGER = logging.getLogger("bofgen.pack")

GIB = 1024**3
DEFAULT_LIMIT = 4 * GIB
DEFAULT_SEVEN_ZIP = "7z"
TYPE_ORDER = 1
TYPE_NAME = "NEW-GENERAL"


@dataclass
class WorkEntry:
    work: Work
    dir_name: str
    dir_path: Path
    size: int
    selection: Selection | None = None
    warnings: list[str] = field(default_factory=list)


def dir_size(path: Path) -> int:
    total = 0
    for item in path.rglob("*"):
        if item.is_file():
            try:
                total += item.stat().st_size
            except OSError:
                continue
    return total


def collect_works(
    paths: Paths, snapshot: Snapshot, table: SelectionTable
) -> tuple[list[WorkEntry], list[int], dict[int, WorkCheck]]:
    """收集待打包作品；返回 (条目, 未就绪编号, 校验结果)。"""
    by_no = {item.work.no: item for item in table.selections}
    entries: list[WorkEntry] = []
    not_ready: list[int] = []
    checks: dict[int, WorkCheck] = {}
    for work in snapshot.revealed:
        raw = find_raw_files(paths.raw_dir, work.no) + find_raw_files(paths.manual_dir, work.no)
        dir_path = find_work_dir(paths.event_dir, work.no)
        check = verify_work(paths, work.no)
        checks[work.no] = check
        if dir_path is None or dir_path.name.strip().isdigit():
            if raw or dir_path is None:
                not_ready.append(work.no)
            continue
        if not check.ok:
            continue  # 校验失败，由调用方汇总
        entries.append(
            WorkEntry(
                work=work,
                dir_name=dir_path.name,
                dir_path=dir_path,
                size=dir_size(dir_path),
                selection=by_no.get(work.no),
                warnings=list(check.warnings),
            )
        )
    return entries, not_ready, checks


def split_works(entries: list[WorkEntry], limit: int = DEFAULT_LIMIT) -> list[list[WorkEntry]]:
    groups: list[list[WorkEntry]] = []
    current: list[WorkEntry] = []
    current_size = 0
    for entry in sorted(entries, key=lambda item: item.work.no):
        if entry.size >= limit:
            if current:
                groups.append(current)
                current = []
                current_size = 0
            groups.append([entry])
            continue
        if current and current_size + entry.size >= limit:
            groups.append(current)
            current = []
            current_size = 0
        current.append(entry)
        current_size += entry.size
    if current:
        groups.append(current)
    return groups


def archive_name(event: str, date: str, group: list[WorkEntry]) -> str:
    start = min(entry.work.no for entry in group)
    end = max(entry.work.no for entry in group)
    return f"{event}-{date}-{TYPE_ORDER}-{TYPE_NAME}-{start:03d}-{end:03d}.7z"


def create_archive(paths: Paths, archive: Path, group: list[WorkEntry]) -> None:
    # 7z a 对已有归档是更新语义，重建时会留下旧条目（如改名前的目录），先删除
    archive.unlink(missing_ok=True)
    command = [
        resolve_executable(paths.tools.seven_zip, DEFAULT_SEVEN_ZIP),
        "a",
        "-t7z",
        "-mx=5",
        "-mmt=on",
        "-bso0",
        "-bsp0",
        str(archive),
        *[entry.dir_name for entry in group],
    ]
    LOGGER.info("创建归档 %s（%s 个作品）", archive.name, len(group))
    subprocess.run(command, cwd=paths.event_dir, check=True)


def verify_archive(paths: Paths, archive: Path, group: list[WorkEntry]) -> None:
    seven_zip = resolve_executable(paths.tools.seven_zip, DEFAULT_SEVEN_ZIP)
    result = subprocess.run([seven_zip, "l", "-slt", str(archive)], capture_output=True, text=True, check=True)
    tops: set[str] = set()
    for line in result.stdout.splitlines():
        if line.startswith("Path = "):
            relative = line[len("Path = ") :]
            if relative == str(archive):  # 归档自身也列在头部，跳过
                continue
            tops.add(relative.split("/")[0])
    expected = {entry.dir_name for entry in group}
    missing = expected - tops
    if missing:
        msg = f"归档顶层目录缺失：{sorted(missing)}"
        raise RuntimeError(msg)
    unexpected = tops - expected
    if unexpected:
        msg = f"归档顶层目录多余：{sorted(unexpected)}"
        raise RuntimeError(msg)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_manifest(paths: Paths, groups: list[list[WorkEntry]], archives: list[Path], date: str) -> None:
    manifest = paths.packages_dir / "manifest.csv"
    with manifest.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            ["archive", "no", "title", "artist", "team", "dir", "size_bytes", "declared_kb", "picks", "warnings"]
        )
        for group, archive in zip(groups, archives, strict=True):
            for entry in group:
                picks = " ;; ".join(candidate.url for candidate in (entry.selection.picks if entry.selection else []))
                writer.writerow(
                    [
                        archive.name,
                        entry.work.no,
                        entry.work.title,
                        entry.work.artist,
                        entry.work.team,
                        entry.dir_name,
                        entry.size,
                        "" if entry.work.size_kb is None else f"{entry.work.size_kb:.0f}",
                        picks,
                        " / ".join(entry.warnings),
                    ]
                )
    LOGGER.info("清单：%s", manifest)


def write_sha256sums(paths: Paths, archives: list[Path]) -> None:
    sums = paths.packages_dir / "SHA256SUMS"
    lines = [f"{sha256_file(archive)}  {archive.name}" for archive in archived_sorted(archives)]
    sums.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    LOGGER.info("SHA-256：%s", sums)


def archived_sorted(archives: list[Path]) -> list[Path]:
    return sorted(archives, key=lambda path: path.name)


def repack_targets(repack: list[str] | None, archives: list[Path]) -> set[str] | None:
    """把 --repack 参数规范成归档名集合；未指定时返回 None。"""
    if not repack:
        return None
    requested = [name.strip() for item in repack for name in item.split(",") if name.strip()]
    known = {archive.name for archive in archives}
    unknown = [name for name in requested if name not in known]
    if unknown:
        msg = f"未知归档名：{unknown}；本次切分的归档为 {sorted(known)}"
        raise ValueError(msg)
    return set(requested)


def pack(
    paths: Paths,
    snapshot: Snapshot,
    table: SelectionTable,
    limit: int = DEFAULT_LIMIT,
    dry_run: bool = False,
    reuse_archives: bool = False,
    repack: list[str] | None = None,
) -> dict[str, object]:
    entries, not_ready, checks = collect_works(paths, snapshot, table)
    failing = sorted(no for no, check in checks.items() if not check.ok and no not in not_ready)
    total_bytes = sum(entry.size for entry in entries)
    summary = {
        "entries": len(entries),
        "not_ready": not_ready,
        "failing": failing,
        "total_bytes": total_bytes,
    }
    if not_ready or failing:
        LOGGER.error(
            "存在未就绪或校验失败的作品，按约定不打包（未就绪 %s 个，校验失败 %s 个）",
            len(not_ready),
            len(failing),
        )
        (paths.staging / "pack-blocked.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        return summary
    groups = split_works(entries, limit=limit)
    archives = [paths.packages_dir / archive_name(paths.event, snapshot.date, group) for group in groups]
    targets = repack_targets(repack, archives)
    LOGGER.info("切分结果：%s 个包（压缩前合计 %.2f GiB）", len(groups), total_bytes / GIB)
    for group, archive in zip(groups, archives, strict=True):
        size = sum(entry.size for entry in group)
        over = "（单作品超限）" if len(group) == 1 and size >= limit else ""
        action = "重建" if targets is None or archive.name in targets else "沿用"
        LOGGER.info(
            "  %s：No.%s-%s，%s 个作品，%.2f GiB%s（%s）",
            archive.name,
            min(entry.work.no for entry in group),
            max(entry.work.no for entry in group),
            len(group),
            size / GIB,
            over,
            action,
        )
    if dry_run:
        return summary
    paths.packages_dir.mkdir(parents=True, exist_ok=True)
    for archive, group in zip(archives, groups, strict=True):
        if reuse_archives and archive.is_file():
            LOGGER.info("复用现有归档：%s", archive.name)
        elif targets is not None and archive.name not in targets:
            if not archive.is_file():
                msg = f"沿用归档不存在：{archive.name}"
                raise FileNotFoundError(msg)
            LOGGER.info("沿用现有归档：%s", archive.name)
        else:
            create_archive(paths, archive, group)
        verify_archive(paths, archive, group)
    write_manifest(paths, groups, archives, snapshot.date)
    write_sha256sums(paths, archives)
    summary["archives"] = [archive.name for archive in archives]
    if (paths.staging / "pack-blocked.json").is_file():
        (paths.staging / "pack-blocked.json").unlink()
    return summary

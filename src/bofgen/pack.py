"""打包：按 4GiB 切分并生成 7z 归档、清单与 SHA-256。"""

from __future__ import annotations

import csv
import hashlib
import json
import logging
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .paths import Paths
from .select import Selection, SelectionTable
from .snapshot import Snapshot, Work
from .verify import WorkCheck, find_raw_files, find_work_dir, verify_work

LOGGER = logging.getLogger("bofgen.pack")

GIB = 1024**3
DEFAULT_LIMIT = 4 * GIB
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


def archive_name(date: str, group: list[WorkEntry]) -> str:
    start = min(entry.work.no for entry in group)
    end = max(entry.work.no for entry in group)
    return f"BOF22-{date}-{TYPE_ORDER}-{TYPE_NAME}-{start:03d}-{end:03d}.7z"


def create_archive(paths: Paths, archive: Path, group: list[WorkEntry]) -> None:
    command = [
        "7z",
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


def verify_archive(archive: Path, group: list[WorkEntry]) -> None:
    result = subprocess.run(["7z", "l", "-slt", str(archive)], capture_output=True, text=True, check=True)
    tops: set[str] = set()
    for line in result.stdout.splitlines():
        if line.startswith("Path = "):
            relative = line[len("Path = ") :]
            tops.add(relative.split("/")[0])
    expected = {entry.dir_name for entry in group}
    missing = expected - tops
    if missing:
        raise RuntimeError(f"归档顶层目录缺失：{sorted(missing)}")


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
    lines = []
    for archive in archived_sorted(archives):
        lines.append(f"{sha256_file(archive)}  {archive.name}")
    sums.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    LOGGER.info("SHA-256：%s", sums)


def archived_sorted(archives: list[Path]) -> list[Path]:
    return sorted(archives, key=lambda path: path.name)


def pack(
    paths: Paths,
    snapshot: Snapshot,
    table: SelectionTable,
    limit: int = DEFAULT_LIMIT,
    dry_run: bool = False,
    reuse_archives: bool = False,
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
    archives = [paths.packages_dir / archive_name(snapshot.date, group) for group in groups]
    LOGGER.info("切分结果：%s 个包（压缩前合计 %.2f GiB）", len(groups), total_bytes / GIB)
    for group, archive in zip(groups, archives, strict=True):
        size = sum(entry.size for entry in group)
        over = "（单作品超限）" if len(group) == 1 and size >= limit else ""
        LOGGER.info(
            "  %s：No.%s-%s，%s 个作品，%.2f GiB%s",
            archive.name,
            min(entry.work.no for entry in group),
            max(entry.work.no for entry in group),
            len(group),
            size / GIB,
            over,
        )
    if dry_run:
        return summary
    paths.packages_dir.mkdir(parents=True, exist_ok=True)
    for archive, group in zip(archives, groups, strict=True):
        if reuse_archives and archive.is_file():
            LOGGER.info("复用现有归档：%s", archive.name)
        else:
            create_archive(paths, archive, group)
        verify_archive(archive, group)
    write_manifest(paths, groups, archives, snapshot.date)
    write_sha256sums(paths, archives)
    summary["archives"] = [archive.name for archive in archives]
    if (paths.staging / "pack-blocked.json").is_file():
        (paths.staging / "pack-blocked.json").unlink()
    return summary

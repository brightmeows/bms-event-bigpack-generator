"""打包：按 4GiB 切分并生成 7z 归档、清单与 SHA-256。"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .config import resolve_executable
from .paths import Paths
from .sabun import STELLA_BASE, load_plan, prune_delivered
from .select import Selection, SelectionTable
from .snapshot import Snapshot, Work
from .state import write_json_atomic, write_text_atomic
from .update import BASELINE_FILENAME, PLAN_FILENAME, UpdatePlan, changed_files, dir_manifest, load_baseline, packed_nos
from .verify import WorkCheck, find_raw_files, find_work_dir, verify_work

LOGGER = logging.getLogger("bofgen.pack")

GIB = 1024**3
DEFAULT_LIMIT = 4 * GIB
DEFAULT_SEVEN_ZIP = "7z"

# 打包类型：type_order -> 包名类型字段（requirement.md 类型体系）
TYPE_REGISTRY: dict[int, str] = {
    1: "NEW-GENERAL",
    2: "NEW-FINAL-STRIKER",
    3: "UPDATE",
    4: "APPEND-SABUN",
}
UPDATE_PACK_TYPE = 3
SABUN_PACK_TYPE = 4

UPDATE_BUILD_DIRNAME = "update-build"
SABUN_PACK_DIRNAME = "sabun-pack"
HISTORICAL_FILENAME = "historical-archives.json"
ARCHIVE_MANIFEST_FILENAME = "archive-manifest.json"
PACK_METADATA_FILENAME = "_PACK.json"
PACK_METADATA_VERSION = 1
EMPTY_CRC = "00000000"
ARCHIVE_NAME_RE = re.compile(
    r"^(?P<event>.+?)-(?P<date>\d{8})-(?P<order>\d)-(?P<type>[A-Z-]+)-(?P<start>\d{3})-(?P<end>\d{3})\.7z$"
)
WORK_DIR_RE = re.compile(r"^(?P<no>\d+)\.\s*(?P<title>.*?)\s*\[(?P<artist>.*)\]$")


@dataclass
class WorkEntry:
    work: Work
    dir_name: str
    dir_path: Path
    size: int
    selection: Selection | None = None
    warnings: list[str] = field(default_factory=list)
    picks: list[str] = field(default_factory=list)
    declared_kb: str | None = None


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
    paths: Paths,
    snapshot: Snapshot,
    table: SelectionTable,
    only_nos: set[int] | None = None,
    skip_nos: set[int] | None = None,
) -> tuple[list[WorkEntry], list[int], dict[int, WorkCheck]]:
    """收集待打包作品；只收集本轮集合内的作品，返回 (条目, 未就绪编号, 校验结果)。"""
    by_no = {item.work.no: item for item in table.selections}
    entries: list[WorkEntry] = []
    not_ready: list[int] = []
    checks: dict[int, WorkCheck] = {}
    for work in snapshot.revealed:
        if work.no in table.skipped:
            continue
        if only_nos is not None and work.no not in only_nos:
            continue
        if skip_nos is not None and work.no in skip_nos:
            continue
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


def archive_ranges(
    groups: list[list[WorkEntry]], global_min: int | None, global_max: int | None
) -> list[tuple[int, int]]:
    """包名起止编号：首包从 global_min 起（type 1 接续第一组末端，type 2 为 001，
    UPDATE 为 001）；后续包固定接续前包 endno+1（即使中间有洞）、中间包 endno 取
    包内实际最大；末包兜底 global_max。global_max 传 None 只用于无全局编号的边缘。
    """
    ranges: list[tuple[int, int]] = []
    prev_end: int | None = None
    for index, group in enumerate(groups):
        actual_min = min(entry.work.no for entry in group)
        actual_max = max(entry.work.no for entry in group)
        if prev_end is not None:
            start = prev_end + 1
        elif global_min is not None:
            start = global_min
        else:
            start = actual_min
        end = global_max if (index == len(groups) - 1 and global_max is not None) else actual_max
        ranges.append((start, end))
        prev_end = end
    return ranges


def archive_name(event: str, date: str, pack_type: int, start: int, end: int) -> str:
    return f"{event}-{date}-{pack_type}-{TYPE_REGISTRY[pack_type]}-{start:03d}-{end:03d}.7z"


def work_metadata(
    entry: WorkEntry,
    files: list[str],
    deleted: list[str] | None = None,
    renamed_from: str = "",
) -> dict[str, object]:
    return {
        "no": entry.work.no,
        "dir": entry.dir_name,
        "files": sorted(files),
        "deleted": sorted(deleted or []),
        "renamed_from": renamed_from,
    }


def archive_metadata(
    archive: Path,
    pack_type: int,
    start: int,
    end: int,
    works: list[dict[str, object]],
) -> dict[str, object]:
    match = ARCHIVE_NAME_RE.match(archive.name)
    return {
        "version": PACK_METADATA_VERSION,
        "archive": archive.name,
        "type": pack_type,
        "type_name": TYPE_REGISTRY.get(pack_type, ""),
        "date": match.group("date") if match else "",
        "range": [start, end],
        "works": sorted(works, key=lambda item: int(str(item["no"]))),
    }


def latest_delivered_files(manifest: dict[str, dict[str, dict[str, object]]], no: int) -> tuple[str, set[str]]:
    """作品在已交付归档里的目录名与文件集合。

    以最新 type 1/2 基础包为起点，并入同日期及之后的 UPDATE；
    SABUN 是第三方差分，不作为本体删除基准。
    """
    entries: list[tuple[str, int, str, set[str]]] = []
    prefix = f"{no}."
    for name, files in manifest.items():
        match = ARCHIVE_NAME_RE.match(name)
        if match is None or match.group("order") == str(SABUN_PACK_TYPE):
            continue
        top = ""
        rels: set[str] = set()
        for path in files:
            first, sep, rel = path.partition("/")
            if sep and first.startswith(prefix):
                top = first
                rels.add(rel)
        if top:
            entries.append((match.group("date"), int(match.group("order")), top, rels))
    if not entries:
        return "", set()
    bases = [entry for entry in entries if entry[1] in {1, 2}]
    base = max(bases or entries, key=lambda entry: (entry[0], entry[1]))
    delivered: set[str] = set()
    for date, order, _top, rels in entries:
        if (date, order) >= (base[0], base[1]):
            delivered.update(rels)
    return base[2], delivered


def read_pack_metadata(archive: Path, seven_zip: str) -> dict[str, object] | None:
    """从归档里读 `_PACK.json`；旧包没有时返回 None。"""
    result = subprocess.run(
        [seven_zip, "e", "-so", str(archive), PACK_METADATA_FILENAME],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return None
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def create_archive(
    paths: Paths,
    archive: Path,
    group: list[WorkEntry],
    root: Path | None = None,
    metadata: dict[str, object] | None = None,
) -> None:
    # 先写临时归档，校验通过再换入；重建失败不会留下半截或旧条目
    archive.parent.mkdir(parents=True, exist_ok=True)
    temporary = archive.with_name(f".{archive.name}.part")
    temporary.unlink(missing_ok=True)
    root_path = root if root is not None else paths.event_dir
    metadata_path = root_path / PACK_METADATA_FILENAME
    metadata_path.unlink(missing_ok=True)
    if metadata is not None:
        write_json_atomic(metadata_path, metadata)
    command = [
        resolve_executable(paths.tools.seven_zip, DEFAULT_SEVEN_ZIP),
        "a",
        "-t7z",
        "-mx=5",
        "-mmt=on",
        "-bso0",
        "-bsp0",
        str(temporary),
        *([PACK_METADATA_FILENAME] if metadata is not None else []),
        *[entry.dir_name for entry in group],
    ]
    LOGGER.info("创建归档 %s（%s 个作品）", archive.name, len(group))
    try:
        subprocess.run(command, cwd=root_path, check=True)
        verify_archive(paths, temporary, group, archive_label=str(temporary))
        temporary.replace(archive)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    finally:
        metadata_path.unlink(missing_ok=True)


def verify_archive(paths: Paths, archive: Path, group: list[WorkEntry], archive_label: str | None = None) -> None:
    seven_zip = resolve_executable(paths.tools.seven_zip, DEFAULT_SEVEN_ZIP)
    result = subprocess.run([seven_zip, "l", "-slt", str(archive)], capture_output=True, text=True, check=True)
    label = archive_label or str(archive)
    tops: set[str] = set()
    for line in result.stdout.splitlines():
        if line.startswith("Path = "):
            relative = line[len("Path = ") :]
            if relative == label:  # 归档自身也列在头部，跳过
                continue
            top = relative.split("/")[0]
            if top == PACK_METADATA_FILENAME:
                continue
            tops.add(top)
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


MANIFEST_COLUMNS = ["archive", "no", "title", "artist", "team", "dir", "size_bytes", "declared_kb", "picks", "warnings"]


def _read_manifest_rows(paths: Paths) -> list[dict[str, str]]:
    manifest = paths.packages_dir / "manifest.csv"
    if not manifest.is_file():
        return []
    with manifest.open("r", encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def mark_archives_migrated(paths: Paths, names: list[str]) -> list[tuple[str, str]]:
    """把归档标记为已迁出网盘（``migrated: true``），返回 (归档名, 处理说明)。

    哈希以 SHA256SUMS 为权威：本地文件存在时先核对一致才标记；
    本地缺失的归档必须已登记在历史清单（防把从未交付过的名字标成已迁移）。
    """
    sums = paths.packages_dir / "SHA256SUMS"
    digests: dict[str, str] = {}
    if sums.is_file():
        for line in sums.read_text(encoding="utf-8").splitlines():
            digest, _, name = line.strip().partition("  ")
            if digest and name:
                digests[name.strip()] = digest

    path = paths.packages_dir / HISTORICAL_FILENAME
    data = json.loads(path.read_text(encoding="utf-8"))
    archives = data.get("archives")
    if not isinstance(archives, list):
        msg = f"历史归档清单格式错误：{path} 的 archives 必须是列表"
        raise TypeError(msg)

    results: list[tuple[str, str]] = []
    changed = False
    for name in names:
        digest = digests.get(name)
        if digest is None:
            results.append((name, "拒绝：SHA256SUMS 未登记"))
            continue
        local = paths.packages_dir / name
        if local.is_file():
            actual = sha256_file(local)
            if actual != digest:
                results.append((name, "拒绝：本地文件哈希与 SHA256SUMS 不一致"))
                continue
        entry = next((item for item in archives if isinstance(item, dict) and item.get("name") == name), None)
        if entry is None:
            if not local.is_file():
                results.append((name, "拒绝：本地缺失且未登记，无法核实"))
                continue
            archives.append({"name": name, "sha256": digest, "migrated": True})
            results.append((name, "已登记并标记 migrated"))
        else:
            already = entry.get("migrated") is True
            entry["sha256"] = digest
            entry["migrated"] = True
            results.append((name, "已是 migrated" if already else "已标记 migrated"))
        changed = True
    if changed:
        data["archives"] = archives
        write_json_atomic(path, data)
    return results


def load_historical_archives(paths: Paths) -> dict[str, str]:
    """读取用户确认过的历史归档清单：归档名 -> SHA-256。

    打包前必须先向用户确认哪些归档属于历史归档，并写入输出目录的
    ``historical-archives.json``；缺失或格式无效时拒绝出包。
    条目可带 ``migrated: true`` 表示该归档已迁出本机（如网盘），
    不要求本机存在（见 :func:`load_migrated_archives`）。
    """
    path = paths.packages_dir / HISTORICAL_FILENAME
    if not path.is_file():
        msg = f"缺少历史归档清单 {path}：先列出归档并向用户确认，写入清单后再出包"
        raise FileNotFoundError(msg)
    data = json.loads(path.read_text(encoding="utf-8"))
    archives = data.get("archives")
    if not isinstance(archives, list):
        msg = f"历史归档清单格式错误：{path} 的 archives 必须是列表"
        raise TypeError(msg)
    result: dict[str, str] = {}
    for item in archives:
        if not isinstance(item, dict):
            msg = f"历史归档清单格式错误：{path} 的 archives 项必须是对象"
            raise TypeError(msg)
        name = str(item.get("name", "")).strip()
        digest = str(item.get("sha256", "")).strip()
        if not name or not digest:
            msg = f"历史归档清单格式错误：{path} 的归档名与 SHA-256 不能为空"
            raise ValueError(msg)
        if name in result:
            msg = f"历史归档清单重复：{name}"
            raise ValueError(msg)
        result[name] = digest
    return result


def load_migrated_archives(paths: Paths) -> set[str]:
    """已迁出本机的历史归档名（条目 ``migrated: true``）。

    迁出归档（如已上传网盘后本机删除）不参与存在性校验；
    名字仍进历史清单，防止新归档撞名覆盖。
    """
    path = paths.packages_dir / HISTORICAL_FILENAME
    if not path.is_file():
        return set()
    data = json.loads(path.read_text(encoding="utf-8"))
    archives = data.get("archives")
    if not isinstance(archives, list):
        return set()
    return {
        str(item.get("name", ""))
        for item in archives
        if isinstance(item, dict) and item.get("migrated") is True and str(item.get("name", "")).strip()
    }


def archive_names(paths: Paths) -> set[str]:
    """manifest 与 SHA256SUMS 里登记的全部归档名。"""
    names = {row.get("archive", "") for row in _read_manifest_rows(paths) if row.get("archive")}
    sums = paths.packages_dir / "SHA256SUMS"
    if sums.is_file():
        for line in sums.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            _, _, name = line.partition("  ")
            if name:
                names.add(name)
    return names


def missing_archive_files(paths: Paths) -> list[str]:
    """manifest/SHA 引用的归档是否都在输出目录。"""
    return sorted(name for name in archive_names(paths) if not (paths.packages_dir / name).is_file())


def _sha256sums(paths: Paths) -> dict[str, str]:
    sums = paths.packages_dir / "SHA256SUMS"
    if not sums.is_file():
        return {}
    result: dict[str, str] = {}
    for line in sums.read_text(encoding="utf-8").splitlines():
        digest, _, name = line.strip().partition("  ")
        if digest and name:
            result[name.strip()] = digest
    return result


def _frozen_date_from_state(paths: Paths) -> str:
    if not paths.freeze_json.is_file():
        return ""
    return str(json.loads(paths.freeze_json.read_text(encoding="utf-8")).get("date", ""))


def _minimal_manifest_rows(archive: Path, seven_zip: str) -> list[list[str | int]]:
    """归档在 manifest 里缺行时，从归档顶层目录重建最小记录。"""
    sizes: dict[str, int] = {}
    for path, meta in archive_manifest_of(archive, seven_zip).items():
        top, sep, _ = path.partition("/")
        if sep:
            size = meta.get("size", 0)
            if isinstance(size, int):
                sizes[top] = sizes.get(top, 0) + size
    rows: list[list[str | int]] = []
    for top, size in sorted(sizes.items()):
        match = WORK_DIR_RE.match(top)
        if match is None:
            LOGGER.warning("归档 %s 顶层目录不符合作品命名，跳过清单重建：%s", archive.name, top)
            continue
        rows.append(
            [
                archive.name,
                int(match.group("no")),
                match.group("title"),
                match.group("artist"),
                "",
                top,
                size,
                "",
                "",
                "由归档重建",
            ]
        )
    return rows


def repair_delivery_state(paths: Paths) -> list[str]:
    """补齐本地归档缺失的 SHA、manifest 与归档文件级清单。"""
    if not paths.packages_dir.is_dir():
        return []
    local = sorted(paths.packages_dir.glob("*.7z"))
    if not local:
        return []
    notes: list[str] = []
    seven_zip = resolve_executable(paths.tools.seven_zip, DEFAULT_SEVEN_ZIP)
    sums = _sha256sums(paths)
    missing_sums = [archive for archive in local if archive.name not in sums]
    if missing_sums:
        write_sha256sums(paths, missing_sums)
        notes.append(f"SHA256SUMS 补 {len(missing_sums)} 个")
    manifest_names = {row.get("archive", "") for row in _read_manifest_rows(paths)}
    missing_rows = [archive for archive in local if archive.name not in manifest_names]
    if missing_rows:
        rows: list[list[str | int]] = []
        for archive in missing_rows:
            rows.extend(_minimal_manifest_rows(archive, seven_zip))
        if rows:
            _merge_manifest_rows(paths, rows)
            notes.append(f"manifest 补 {len(rows)} 行")
    known = load_archive_manifest(paths)
    missing_manifests = [archive for archive in local if archive.name not in known]
    if missing_manifests:
        added = append_archive_manifest(paths, missing_manifests)
        if added:
            notes.append(f"archive-manifest 补 {added} 个")
    return notes


def register_historical_archives(paths: Paths) -> list[str]:
    """把早于本次冻结日、已在 SHA256SUMS 登记的归档补进历史清单。

    本轮产出仍可改名重打；只有上一批及更早的归档自动冻结。
    """
    path = paths.packages_dir / HISTORICAL_FILENAME
    load_historical_archives(paths)  # 缺文件或格式错误时保持原有拒绝行为
    data = json.loads(path.read_text(encoding="utf-8"))
    archives = data["archives"]
    frozen = _frozen_date_from_state(paths)
    if not frozen:
        return []
    registered = {str(item.get("name", "")) for item in archives if isinstance(item, dict)}
    added: list[str] = []
    for name, digest in _sha256sums(paths).items():
        match = ARCHIVE_NAME_RE.match(name)
        if match is None or match.group("date") >= frozen or name in registered:
            continue
        archives.append({"name": name, "sha256": digest})
        registered.add(name)
        added.append(name)
    if added:
        data["archives"] = archives
        write_json_atomic(path, data)
    return added


def type1_sequence_start(paths: Paths) -> int:
    """type 1 首包起点：接续已冻结第一组的末端；没有更早的 type 1 归档时从 001 起。

    取最早日期的 type 1 归档组作为第一组，返回其最大 endno + 1。当前 BOF22 第一组为
    20261011 的 001-196，因此当前层 type 1 从 197 起。"""
    ends_by_date: dict[str, int] = {}
    for name in archive_names(paths):
        match = ARCHIVE_NAME_RE.match(name)
        if match is None or match.group("order") != "1":
            continue
        date = match.group("date")
        ends_by_date[date] = max(ends_by_date.get(date, 0), int(match.group("end")))
    if not ends_by_date:
        return 1
    first_date = min(ends_by_date)
    return ends_by_date[first_date] + 1


def assert_archives_present(paths: Paths) -> dict[str, str]:
    """出包前硬校验：历史清单存在，且清单与 manifest/SHA 引用的归档都在。

    已迁出（``migrated``）的归档不要求本机存在。
    """
    load_historical_archives(paths)  # 先确认历史清单存在且格式有效，再修其它状态
    repaired = repair_delivery_state(paths)
    if repaired:
        LOGGER.info("交付状态自动补齐：%s", "；".join(repaired))
    registered = register_historical_archives(paths)
    if registered:
        LOGGER.info("历史归档自动补登：%s 个（早于本次冻结日）", len(registered))
    historical = load_historical_archives(paths)
    migrated = load_migrated_archives(paths)
    missing = missing_archive_files(paths)
    missing_historical = sorted(name for name in historical if not (paths.packages_dir / name).is_file())
    all_missing = sorted((set(missing) | set(missing_historical)) - migrated)
    if all_missing:
        msg = f"归档缺失，按历史归档保留口径拒绝出包：{all_missing}"
        LOGGER.error(msg)
        raise FileNotFoundError(msg)
    return historical


def assert_targets_not_historical(archives: list[Path], historical: dict[str, str]) -> None:
    """本次目标归档名不得命中历史清单；历史归档不覆盖。"""
    collisions = sorted({archive.name for archive in archives} & set(historical))
    if collisions:
        msg = f"目标归档命中历史清单，拒绝覆盖：{collisions}"
        LOGGER.error(msg)
        raise FileNotFoundError(msg)


def _merge_manifest_rows(paths: Paths, new_rows: list[list[str | int]]) -> None:
    """追加模式：保留其它归档的既有行，替换本次归档的行（冻结口径下旧包行永不变）。"""
    names = {row[0] for row in new_rows}
    kept = [row for row in _read_manifest_rows(paths) if row.get("archive") not in names]
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(MANIFEST_COLUMNS)
    for row in kept:
        writer.writerow([row.get(column, "") for column in MANIFEST_COLUMNS])
    writer.writerows(new_rows)
    write_text_atomic(paths.packages_dir / "manifest.csv", buffer.getvalue())


def manifest_row(archive: Path, entry: WorkEntry) -> list[str | int]:
    picks = (
        " ;; ".join(entry.picks)
        if entry.picks
        else " ;; ".join(candidate.url for candidate in (entry.selection.picks if entry.selection else []))
    )
    declared = (
        entry.declared_kb
        if entry.declared_kb is not None
        else ("" if entry.work.size_kb is None else f"{entry.work.size_kb:.0f}")
    )
    return [
        archive.name,
        entry.work.no,
        entry.work.title,
        entry.work.artist,
        entry.work.team,
        entry.dir_name,
        entry.size,
        declared,
        picks,
        " / ".join(entry.warnings),
    ]


def emit_archives(paths: Paths, groups: list[list[WorkEntry]], archives: list[Path]) -> None:
    """归档落盘后的统一收尾：清单、SHA 与归档文件级清单。"""
    new_rows: list[list[str | int]] = [
        manifest_row(archive, entry) for group, archive in zip(groups, archives, strict=True) for entry in group
    ]
    _merge_manifest_rows(paths, new_rows)
    LOGGER.info("清单：%s（追加 %s 行）", paths.packages_dir / "manifest.csv", len(new_rows))
    write_sha256sums(paths, archives)
    append_archive_manifest(paths, archives)


def write_sha256sums(paths: Paths, archives: list[Path]) -> None:
    sums = paths.packages_dir / "SHA256SUMS"
    names = {archive.name for archive in archives}
    kept: list[tuple[str, str]] = []
    if sums.is_file():
        for line in sums.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            _, _, name = line.partition("  ")
            if name not in names:
                kept.append((name, line))
    fresh = [(archive.name, f"{sha256_file(archive)}  {archive.name}") for archive in archived_sorted(archives)]
    lines = [line for _, line in sorted(kept + fresh)]
    write_text_atomic(sums, "\n".join(lines) + ("\n" if lines else ""))
    LOGGER.info("SHA-256：%s（追加 %s 个）", sums, len(fresh))


def archived_sorted(archives: list[Path]) -> list[Path]:
    return sorted(archives, key=lambda path: path.name)


def _parse_slt_entries(text: str, archive: str) -> dict[str, dict[str, object]]:
    """解析 ``7z l -slt`` 输出为文件级清单；目录与归档头部条目跳过。

    空文件在 7z 清单里 CRC 为空，记作 :data:`EMPTY_CRC` 以参与差量比对。
    """
    entries: dict[str, dict[str, object]] = {}
    cur: dict[str, str] = {}

    def flush() -> None:
        path = cur.get("Path", "")
        if not path or path == archive or Path(path).name == archive or cur.get("Attributes", "").startswith("D"):
            return
        crc = cur.get("CRC", "").strip().upper() or EMPTY_CRC
        entries[path] = {"crc": crc, "size": int(cur.get("Size", "0") or 0)}

    for line in text.splitlines():
        if not line.strip():
            flush()
            cur = {}
            continue
        key, sep, value = line.partition(" = ")
        if sep:
            cur[key.strip()] = value.strip()
    flush()
    return entries


def archive_manifest_of(archive: Path, seven_zip: str) -> dict[str, dict[str, object]]:
    """列单个归档的文件级清单：相对路径 -> {crc, size}（差量对账基准原料）。"""
    result = subprocess.run([seven_zip, "l", "-slt", str(archive)], capture_output=True, text=True, check=True)
    return _parse_slt_entries(result.stdout, archive.name)


def load_archive_manifest(paths: Paths) -> dict[str, dict[str, dict[str, object]]]:
    """读暂存的归档文件级清单状态（归档名 -> 相对路径 -> {crc, size}）。"""
    path = paths.staging / ARCHIVE_MANIFEST_FILENAME
    if not path.is_file():
        return {}
    return dict(json.loads(path.read_text(encoding="utf-8")))


def save_archive_manifest(paths: Paths, manifest: dict[str, dict[str, dict[str, object]]]) -> None:
    """写归档文件级清单状态；键排序保证重跑字节稳定。"""
    paths.staging.mkdir(parents=True, exist_ok=True)
    path = paths.staging / ARCHIVE_MANIFEST_FILENAME
    write_text_atomic(path, json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def append_archive_manifest(paths: Paths, archives: list[Path]) -> int:
    """把归档文件级清单并入暂存状态；已在清单或缺本体的跳过。返回新增数。"""
    manifest = load_archive_manifest(paths)
    seven_zip = resolve_executable(paths.tools.seven_zip, DEFAULT_SEVEN_ZIP)
    added = 0
    for archive in archives:
        if archive.name in manifest or not archive.is_file():
            continue
        manifest[archive.name] = archive_manifest_of(archive, seven_zip)
        added += 1
    if added:
        save_archive_manifest(paths, manifest)
    return added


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


def frozen_date(paths: Paths, snapshot: Snapshot) -> str:
    """归档日期取冻结快照日（口径：同组所有包一致），缺省回落实例化快照的日期。"""
    if paths.freeze_json.is_file():
        info = json.loads(paths.freeze_json.read_text(encoding="utf-8"))
        date = str(info.get("date", ""))
        if date:
            return date
    return snapshot.date


def pack_sabun(
    paths: Paths,
    snapshot: Snapshot,
    limit: int = DEFAULT_LIMIT,
    dry_run: bool = False,
) -> dict[str, object]:
    """type 4：把 Stella 差分按作品目录打包，归档根直挂作品目录。"""
    historical = assert_archives_present(paths)
    plan = load_plan(paths)
    build_root = Path(str(plan.get("build_root", "")))
    if not build_root.is_dir():
        msg = f"SABUN 构建目录不存在：{build_root}；先运行 bofgen sabun 生成"
        raise FileNotFoundError(msg)
    if dry_run:
        pack_root = build_root
        pruned = 0
    else:
        # 在副本上剪枝，出包失败也不破坏可重跑的 sabun-build
        pack_root = paths.staging / SABUN_PACK_DIRNAME
        shutil.rmtree(pack_root, ignore_errors=True)
        shutil.copytree(build_root, pack_root)
        pruned = prune_delivered(pack_root, load_archive_manifest(paths))
        if pruned:
            LOGGER.info("SABUN 增量剪枝：剔除与已交付归档一致的文件 %s 个", pruned)
    items = plan.get("entries", [])
    if not isinstance(items, list):
        msg = "SABUN 计划格式错误：entries 必须是列表"
        raise TypeError(msg)
    by_no: dict[int, list[dict[str, object]]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        for no in item.get("matched_nos", []):
            by_no.setdefault(int(str(no)), []).append(item)
    works = {work.no: work for work in snapshot.works}
    entries: list[WorkEntry] = []
    for no, matched in sorted(by_no.items()):
        work = works.get(no)
        dir_path = find_work_dir(paths.event_dir, no)
        if work is None or dir_path is None:
            continue
        target = pack_root / dir_path.name
        if not target.is_dir():
            continue
        picks = list(dict.fromkeys(f"{STELLA_BASE}/upload/{item['id']}" for item in matched))
        warnings = [f"SABUN：{len(matched)} 个差分"]
        for item in matched:
            raw_warnings = item.get("warnings", [])
            if isinstance(raw_warnings, list):
                warnings.extend(str(warning) for warning in raw_warnings)
        entries.append(
            WorkEntry(
                work=work,
                dir_name=dir_path.name,
                dir_path=target,
                size=dir_size(target),
                picks=picks,
                warnings=list(dict.fromkeys(warnings)),
                declared_kb="",
            )
        )
    if not entries:
        if not dry_run:
            shutil.rmtree(pack_root, ignore_errors=True)
        msg = "SABUN 计划里没有可打包的作品"
        raise RuntimeError(msg)
    groups = split_works(entries, limit=limit)
    date = frozen_date(paths, snapshot)
    ranges = archive_ranges(groups, 1, snapshot.max_no)
    archives = [
        paths.packages_dir / archive_name(paths.event, date, SABUN_PACK_TYPE, start, end) for start, end in ranges
    ]
    assert_targets_not_historical(archives, historical)
    total_bytes = sum(entry.size for entry in entries)
    summary: dict[str, object] = {
        "entries": len(entries),
        "total_bytes": total_bytes,
        "ranges": ranges,
    }
    LOGGER.info(
        "SABUN 切分：%s 个包，%s 个作品，压缩前 %.2f GiB",
        len(groups),
        len(entries),
        total_bytes / GIB,
    )
    if dry_run:
        return summary
    metadata_by_archive: dict[str, dict[str, object]] = {}
    for (start, end), group, archive in zip(ranges, groups, archives, strict=True):
        works = [
            work_metadata(
                entry,
                sorted(
                    path.relative_to(entry.dir_path).as_posix() for path in entry.dir_path.rglob("*") if path.is_file()
                ),
            )
            for entry in group
        ]
        metadata_by_archive[archive.name] = archive_metadata(archive, SABUN_PACK_TYPE, start, end, works)
    for archive, group in zip(archives, groups, strict=True):
        create_archive(paths, archive, group, root=pack_root, metadata=metadata_by_archive[archive.name])
        verify_archive(paths, archive, group)
    emit_archives(paths, groups, archives)
    shutil.rmtree(pack_root, ignore_errors=True)
    summary["archives"] = [archive.name for archive in archives]
    return summary


def pack(
    paths: Paths,
    snapshot: Snapshot,
    table: SelectionTable,
    limit: int = DEFAULT_LIMIT,
    dry_run: bool = False,
    reuse_archives: bool = False,
    repack: list[str] | None = None,
    pack_type: int = 1,
    only_nos: set[int] | None = None,
) -> dict[str, object]:
    if pack_type == UPDATE_PACK_TYPE:
        historical = assert_archives_present(paths)
        return pack_update(paths, snapshot, table, limit=limit, dry_run=dry_run, historical=historical)
    if pack_type == SABUN_PACK_TYPE:
        return pack_sabun(paths, snapshot, limit=limit, dry_run=dry_run)
    historical = assert_archives_present(paths)
    # 增量排除只服务自动增量轮；显式 --only（如合并重打）按用户集合全量打
    skip_nos = packed_nos(paths) if pack_type == 1 and only_nos is None else None
    if skip_nos:
        LOGGER.info("type %s 增量轮：排除已打包的 %s 个作品", pack_type, len(skip_nos))
    entries, not_ready, checks = collect_works(paths, snapshot, table, only_nos=only_nos, skip_nos=skip_nos)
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
        write_json_atomic(paths.staging / "pack-blocked.json", summary)
        return summary
    groups = split_works(entries, limit=limit)
    date = frozen_date(paths, snapshot)
    sequence_start = type1_sequence_start(paths) if pack_type == 1 else 1
    ranges = archive_ranges(groups, sequence_start, snapshot.max_no)
    archives = [paths.packages_dir / archive_name(paths.event, date, pack_type, start, end) for start, end in ranges]
    assert_targets_not_historical(archives, historical)
    targets = repack_targets(repack, archives)
    LOGGER.info("切分结果：%s 个包（压缩前合计 %.2f GiB）", len(groups), total_bytes / GIB)
    for (start, end), group, archive in zip(ranges, groups, archives, strict=True):
        size = sum(entry.size for entry in group)
        over = "（单作品超限）" if len(group) == 1 and size >= limit else ""
        action = "重建" if targets is None or archive.name in targets else "沿用"
        LOGGER.info(
            "  %s：No.%s-%s，%s 个作品，%.2f GiB%s（%s）",
            archive.name,
            start,
            end,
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
    emit_archives(paths, groups, archives)
    summary["archives"] = [archive.name for archive in archives]
    if (paths.staging / "pack-blocked.json").is_file():
        (paths.staging / "pack-blocked.json").unlink()
    return summary


def _collect_update_entries(
    paths: Paths,
    snapshot: Snapshot,
    table: SelectionTable,
    plan: UpdatePlan,
    baseline: dict[str, dict[str, object]],
) -> tuple[list[WorkEntry], list[int], list[int], dict[int, list[str]]]:
    """按基准清单算每个修订作品的变更文件与变更体积。"""
    by_no = {item.work.no: item for item in table.selections}
    works_by_no = {work.no: work for work in snapshot.works}
    entries: list[WorkEntry] = []
    missing: list[int] = []
    unchanged: list[int] = []
    changed_by_no: dict[int, list[str]] = {}
    for no in plan.nos:
        work = works_by_no.get(no)
        dir_path = find_work_dir(paths.event_dir, no)
        if work is None or dir_path is None:
            missing.append(no)
            continue
        baseline_entry = baseline.get(str(no), {})
        baseline_files = baseline_entry.get("files", {})
        if not isinstance(baseline_files, dict):
            baseline_files = {}
        changed = changed_files(baseline_files, dir_manifest(dir_path))
        if not changed:
            unchanged.append(no)
            continue
        size = sum((dir_path / relative).stat().st_size for relative in changed)
        changed_by_no[no] = changed
        entries.append(
            WorkEntry(
                work=work,
                dir_name=dir_path.name,
                dir_path=dir_path,
                size=size,
                selection=by_no.get(no),
                warnings=[f"UPDATE：变更 {len(changed)} 个文件"],
            )
        )
    return entries, missing, unchanged, changed_by_no


def pack_update(
    paths: Paths,
    snapshot: Snapshot,
    table: SelectionTable,
    limit: int = DEFAULT_LIMIT,
    dry_run: bool = False,
    historical: dict[str, str] | None = None,
) -> dict[str, object]:
    """type 3 UPDATE：按基准清单差量打包修订作品。

    只装处理前后发生变化的文件，目录结构沿用作品目录现状；
    门禁与清单、校验和均按追加口径，不触碰既有归档。
    """
    if historical is None:
        historical = assert_archives_present(paths)
    plan_path = paths.staging / PLAN_FILENAME
    baseline_path = paths.staging / BASELINE_FILENAME
    missing_state = [path.name for path in (plan_path, baseline_path) if not path.is_file()]
    if missing_state:
        LOGGER.error("UPDATE 中间态缺失（%s）：先运行 update-plan 检出修订作品", "、".join(missing_state))
        return {"planned": 0, "entries": 0, "missing": [], "unchanged": []}
    plan = UpdatePlan.load(paths)
    baseline = load_baseline(paths)
    entries, missing, unchanged, changed_by_no = _collect_update_entries(paths, snapshot, table, plan, baseline)
    summary: dict[str, object] = {
        "planned": len(plan.nos),
        "entries": len(entries),
        "missing": missing,
        "unchanged": unchanged,
    }
    if missing:
        LOGGER.error("修订作品缺目录，按约定不打包：%s", ", ".join(str(no) for no in missing))
        return summary
    if not entries:
        LOGGER.warning("修订作品均无文件变更，本次不产出 UPDATE 包")
        return summary
    build_root = paths.staging / UPDATE_BUILD_DIRNAME
    if not dry_run:
        shutil.rmtree(build_root, ignore_errors=True)
        build_root.mkdir(parents=True)
        for entry in entries:
            target_root = build_root / entry.dir_name
            target_root.mkdir(parents=True)
            for relative in changed_by_no[entry.work.no]:
                source = entry.dir_path / relative
                destination = target_root / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)
    groups = split_works(entries, limit=limit)
    date = frozen_date(paths, snapshot)
    ranges = archive_ranges(groups, snapshot.min_no, snapshot.max_no)
    archives = [paths.packages_dir / archive_name(paths.event, date, 3, start, end) for start, end in ranges]
    assert_targets_not_historical(archives, historical)
    LOGGER.info("UPDATE 切分：%s 个包（变更合计 %.2f GiB）", len(groups), sum(entry.size for entry in entries) / GIB)
    for archive, group in zip(archives, groups, strict=True):
        LOGGER.info(
            "  %s：No.%s-%s，%s 个作品，变更 %.2f GiB",
            archive.name,
            min(entry.work.no for entry in group),
            max(entry.work.no for entry in group),
            len(group),
            sum(entry.size for entry in group) / GIB,
        )
    metadata_by_archive: dict[str, dict[str, object]] = {}
    for (start, end), group, archive in zip(ranges, groups, archives, strict=True):
        works: list[dict[str, object]] = []
        for entry in group:
            no = entry.work.no
            baseline_entry = baseline.get(str(no), {})
            baseline_files_raw = baseline_entry.get("files", {})
            baseline_files = set(baseline_files_raw) if isinstance(baseline_files_raw, dict) else set()
            current_files = {
                path.relative_to(entry.dir_path).as_posix() for path in entry.dir_path.rglob("*") if path.is_file()
            }
            old_dir = str(baseline_entry.get("dir", ""))
            renamed_from = old_dir if old_dir and old_dir != entry.dir_name else ""
            works.append(
                work_metadata(entry, changed_by_no.get(no, []), sorted(baseline_files - current_files), renamed_from)
            )
        metadata_by_archive[archive.name] = archive_metadata(archive, UPDATE_PACK_TYPE, start, end, works)
    if dry_run:
        summary["archives"] = [archive.name for archive in archives]
        return summary
    paths.packages_dir.mkdir(parents=True, exist_ok=True)
    for group, archive in zip(groups, archives, strict=True):
        create_archive(paths, archive, group, root=build_root, metadata=metadata_by_archive[archive.name])
        verify_archive(paths, archive, group)
    emit_archives(paths, groups, archives)
    shutil.rmtree(build_root, ignore_errors=True)
    summary["archives"] = [archive.name for archive in archives]
    return summary

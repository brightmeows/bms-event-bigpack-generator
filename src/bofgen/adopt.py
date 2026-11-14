"""新机接续：校验接续件、重放快照、按归档顺序重建作品库。"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .config import resolve_executable
from .pack import (
    ARCHIVE_NAME_RE,
    DEFAULT_SEVEN_ZIP,
    HISTORICAL_FILENAME,
    PACK_METADATA_FILENAME,
    SABUN_PACK_TYPE,
    archive_manifest_of,
    load_migrated_archives,
    read_pack_metadata,
    repair_delivery_state,
    sha256_file,
)
from .paths import Paths
from .snapshot import file_sha256, freeze
from .state import write_bytes_atomic
from .update import SNAPSHOT_DATE_LEN, latest_baseline_snapshot, packed_nos, plan_updates, write_baseline
from .verify import verify_work

LOGGER = logging.getLogger("bofgen.adopt")

REQUIRED_STATE_FILES = ("manifest.csv", "SHA256SUMS", HISTORICAL_FILENAME)
NO_DIR_RE = re.compile(r"^(?P<no>\d+)\.")
DEFAULT_SOURCE_REPO = Path.home() / "Codes" / "manbow-event-data"


@dataclass
class ArchivePlan:
    path: Path
    name: str
    date: str
    order: int
    tops: dict[int, str]
    metadata: dict[str, object] | None


def archive_plan(paths: Paths) -> list[ArchivePlan]:
    """按应用顺序列出本地归档：基础包、UPDATE、SABUN。"""
    seven_zip = resolve_executable(paths.tools.seven_zip, DEFAULT_SEVEN_ZIP)
    entries: list[ArchivePlan] = []
    for path in sorted(paths.packages_dir.glob("*.7z")):
        match = ARCHIVE_NAME_RE.match(path.name)
        if match is None:
            LOGGER.warning("归档名不符合作品包格式，跳过：%s", path.name)
            continue
        tops: dict[int, str] = {}
        for relative in archive_manifest_of(path, seven_zip):
            top = relative.partition("/")[0]
            no_match = NO_DIR_RE.match(top)
            if no_match is not None:
                tops.setdefault(int(no_match.group("no")), top)
        entries.append(
            ArchivePlan(
                path=path,
                name=path.name,
                date=match.group("date"),
                order=int(match.group("order")),
                tops=tops,
                metadata=read_pack_metadata(path, seven_zip),
            )
        )
    entries.sort(key=lambda item: (item.order == SABUN_PACK_TYPE, item.date, item.order, item.name))
    return entries


def verify_archives(paths: Paths, plans: list[ArchivePlan], verify: bool = True) -> list[str]:
    """核对本地归档与 SHA256SUMS；返回问题清单。"""
    sums_path = paths.packages_dir / "SHA256SUMS"
    digests: dict[str, str] = {}
    if sums_path.is_file():
        for line in sums_path.read_text(encoding="utf-8").splitlines():
            digest, _, name = line.strip().partition("  ")
            if digest and name:
                digests[name] = digest
    migrated = load_migrated_archives(paths)
    problems: list[str] = []
    local_names = {plan.name for plan in plans}
    missing_migrated = sorted(migrated - local_names)
    problems.extend(f"已迁出网盘的归档未取回：{name}" for name in missing_migrated)
    for plan in plans:
        expected = digests.get(plan.name)
        if expected is None:
            problems.append(f"SHA256SUMS 未登记：{plan.name}")
            continue
        if verify:
            actual = sha256_file(plan.path)
            if actual != expected:
                problems.append(f"SHA-256 不一致：{plan.name}")
    return problems


def _git_bytes(repo: Path, args: list[str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        check=False,
    )


def _git_text(repo: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def find_snapshot_commit(
    repo: Path, snapshot_id: str, target_sha: str, target_date: str
) -> tuple[str, bytes, bytes | None]:
    """按 freeze.json 的 sha256 或冻结日期在 git 历史里定位快照内容。"""
    relative = f"events/{snapshot_id}.toml"
    details_relative = f"events/{snapshot_id}.details.toml"
    target_iso = (
        f"{target_date[:4]}-{target_date[4:6]}-{target_date[6:8]}"
        if len(target_date) == SNAPSHOT_DATE_LEN and target_date.isdigit()
        else target_date
    )
    log = _git_text(repo, ["log", "--all", "--format=%H", "--", relative])
    if log.returncode != 0:
        msg = f"读取 manbow-event-data 历史失败：{(log.stderr or '').strip()[:300]}"
        raise RuntimeError(msg)
    commits = [line.strip() for line in log.stdout.splitlines() if line.strip()]
    for commit in commits:
        content = _git_bytes(repo, ["show", f"{commit}:{relative}"])
        if content.returncode != 0:
            continue
        if target_sha:
            if hashlib.sha256(content.stdout).hexdigest() != target_sha:
                continue
        elif target_date:
            date_result = _git_text(repo, ["show", "-s", "--format=%cs", commit])
            if date_result.returncode != 0 or date_result.stdout.strip() > target_iso:
                continue
        details_result = _git_bytes(repo, ["show", f"{commit}:{details_relative}"])
        details = details_result.stdout if details_result.returncode == 0 else None
        return commit, content.stdout, details
    msg = f"在 {repo} 历史里找不到匹配快照（sha={target_sha or '无'}，date={target_date or '无'}）"
    raise FileNotFoundError(msg)


def replay_snapshot(
    paths: Paths,
    repo: Path,
    snapshot_id: str,
    target_sha: str,
    target_date: str,
) -> str:
    commit, content, details = find_snapshot_commit(repo, snapshot_id, target_sha, target_date)
    temp_dir = paths.staging / "adopt-snapshot"
    temp_dir.mkdir(parents=True, exist_ok=True)
    source = temp_dir / f"{snapshot_id}.toml"
    write_bytes_atomic(source, content)
    details_path = temp_dir / f"{snapshot_id}.details.toml"
    if details is not None:
        write_bytes_atomic(details_path, details)
    freeze(source, details_path if details is not None else None, paths, date=target_date or None)
    if target_sha and file_sha256(paths.frozen_toml) != target_sha:
        msg = "重放后的快照 sha256 与 freeze.json 不一致"
        raise RuntimeError(msg)
    return commit


def _work_no(name: str) -> int | None:
    match = NO_DIR_RE.match(name)
    return int(match.group("no")) if match else None


def apply_metadata(paths: Paths, metadata: dict[str, object]) -> None:
    """按 `_PACK.json` 删除旧文件并清理改名残留。"""
    works = metadata.get("works", [])
    if not isinstance(works, list):
        return
    for work in works:
        if not isinstance(work, dict):
            continue
        dir_name = str(work.get("dir", ""))
        if not dir_name:
            continue
        target = paths.event_dir / dir_name
        renamed_from = str(work.get("renamed_from", ""))
        if renamed_from and renamed_from != dir_name:
            old = paths.event_dir / renamed_from
            if old.is_dir() and target.is_dir():
                shutil.rmtree(old, ignore_errors=True)
        deleted = work.get("deleted", [])
        if isinstance(deleted, list):
            for relative in deleted:
                victim = target / str(relative)
                if victim.is_file():
                    victim.unlink()


def cleanup_renamed_dirs(paths: Paths, plans: list[ArchivePlan]) -> list[int]:
    """无 `_PACK.json` 的旧包：按最新归档的顶层目录清掉同编号的旧目录。"""
    latest: dict[int, str] = {}
    for plan in plans:
        latest.update(plan.tops)
    removed: list[int] = []
    for no, keep_name in sorted(latest.items()):
        keep = paths.event_dir / keep_name
        if not keep.is_dir():
            continue
        for path in list(paths.event_dir.iterdir()):
            if path.is_dir() and _work_no(path.name) == no and path.name != keep_name:
                shutil.rmtree(path, ignore_errors=True)
                removed.append(no)
    return removed


def extract_archive(paths: Paths, plan: ArchivePlan) -> None:
    seven_zip = resolve_executable(paths.tools.seven_zip, DEFAULT_SEVEN_ZIP)
    result = subprocess.run(
        [seven_zip, "x", "-y", f"-o{paths.event_dir}", str(plan.path), "-bso0", "-bsp0"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()[:300]
        msg = f"解包失败：{plan.name}（{detail}）"
        raise RuntimeError(msg)
    if plan.metadata is not None:
        apply_metadata(paths, plan.metadata)
    (paths.event_dir / PACK_METADATA_FILENAME).unlink(missing_ok=True)


def adopt(
    paths: Paths,
    source_repo: Path | None = None,
    target_sha: str = "",
    target_date: str = "",
    apply: bool = False,
    verify: bool = True,
    replay: bool = True,
) -> dict[str, object]:
    """校验并重建；apply 为 False 时只返回计划。"""
    missing_state = [name for name in REQUIRED_STATE_FILES if not (paths.packages_dir / name).is_file()]
    if missing_state:
        msg = f"接续件缺失（输出目录）：{missing_state}"
        raise FileNotFoundError(msg)
    plans = archive_plan(paths)
    if not plans:
        msg = f"输出目录没有可接续的归档：{paths.packages_dir}"
        raise FileNotFoundError(msg)
    problems = verify_archives(paths, plans, verify=verify)
    if problems:
        msg = "归档校验未通过：" + "；".join(problems)
        raise RuntimeError(msg)
    freeze_info: dict[str, object] = {}
    if paths.freeze_json.is_file():
        freeze_info = json.loads(paths.freeze_json.read_text(encoding="utf-8"))
    target_sha = target_sha or str(freeze_info.get("sha256", ""))
    target_date = target_date or str(freeze_info.get("date", ""))
    commit = ""
    if replay:
        if source_repo is None:
            source_repo = DEFAULT_SOURCE_REPO
        if not source_repo.is_dir():
            msg = f"找不到 manbow-event-data：{source_repo}；用 --source-repo 指定或 --no-snapshot 跳过"
            raise FileNotFoundError(msg)
        if not target_sha and not target_date:
            msg = "缺少 freeze.json 的快照锚点；用 --freeze-sha/--freeze-date 指定"
            raise ValueError(msg)
        if apply:
            commit = replay_snapshot(paths, source_repo, paths.snapshot_id, target_sha, target_date)
        else:
            commit, _content, _details = find_snapshot_commit(source_repo, paths.snapshot_id, target_sha, target_date)
    summary: dict[str, object] = {
        "archives": [plan.name for plan in plans],
        "works": len({no for plan in plans for no in plan.tops}),
        "with_metadata": sum(1 for plan in plans if plan.metadata is not None),
        "snapshot_commit": commit,
        "applied": apply,
        "existing_dirs": (
            sorted(path.name for path in paths.event_dir.iterdir() if path.is_dir()) if paths.event_dir.is_dir() else []
        ),
    }
    if not apply:
        LOGGER.info(
            "接续计划：%s 个归档，%s 个作品，%s 个带 _PACK.json",
            len(plans),
            summary["works"],
            summary["with_metadata"],
        )
        if summary["existing_dirs"]:
            LOGGER.warning("作品库已有目录：%s；--yes 会覆盖或清理同名作品", summary["existing_dirs"])
        for plan in plans:
            LOGGER.info("  %s（%s 个作品，%s）", plan.name, len(plan.tops), "有清单" if plan.metadata else "无清单")
        LOGGER.info("dry-run：未写入；确认后加 --yes 执行")
        return summary
    for plan in plans:
        extract_archive(paths, plan)
    removed = cleanup_renamed_dirs(paths, plans)
    if removed:
        LOGGER.info("清理改名残留：%s", sorted(set(removed)))
    summary["removed_nos"] = sorted(set(removed))
    repaired = repair_delivery_state(paths)
    if repaired:
        LOGGER.info("交付状态补齐：%s", "；".join(repaired))
    baseline = latest_baseline_snapshot(paths)
    revisions: list[int] = []
    if baseline is not None:
        update_plan = plan_updates(paths, baseline)
        write_baseline(paths, update_plan.nos)
        revisions = update_plan.nos
    summary["revisions"] = revisions
    failing = [no for no in sorted(packed_nos(paths)) if not verify_work(paths, no).ok]
    if failing:
        summary["failing"] = failing
        LOGGER.warning("重建后校验失败：%s", failing)
    return summary

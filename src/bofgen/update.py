"""type 3 UPDATE：修订检出、基准清单与差量。

口径（requirement-append 第七节）：已产出包冻结；UPDATE 只装“修订
已有作品”。检出基准为上一轮冻结快照（``snapshot-<id>-<date>.toml``），
对比最新冻结快照的 ``update`` 时间戳、标题与链接集合；重新处理前对
作品目录现状做 sha512 清单作为基准，处理后比对只保留变更文件。
"""

from __future__ import annotations

import csv
import hashlib
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from .paths import Paths
from .snapshot import load_snapshot
from .state import write_json_atomic
from .verify import find_work_dir

LOGGER = logging.getLogger("bofgen.update")

PLAN_FILENAME = "update-plan.json"
BASELINE_FILENAME = "update-baseline.json"
SNAPSHOT_DATE_LEN = 8


@dataclass
class UpdatePlan:
    """一轮 UPDATE 的修订集合与检出依据。"""

    baseline_date: str
    baseline_path: Path
    nos: list[int]
    reasons: dict[int, list[str]]

    def save(self, paths: Paths) -> Path:
        payload = {
            "baseline_date": self.baseline_date,
            "baseline_snapshot": str(self.baseline_path),
            "nos": self.nos,
            "reasons": {str(no): reasons for no, reasons in self.reasons.items()},
        }
        path = paths.staging / PLAN_FILENAME
        write_json_atomic(path, payload)
        return path

    @classmethod
    def load(cls, paths: Paths) -> UpdatePlan:
        path = paths.staging / PLAN_FILENAME
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls(
            baseline_date=str(data.get("baseline_date", "")),
            baseline_path=Path(str(data.get("baseline_snapshot", ""))),
            nos=[int(no) for no in data.get("nos", [])],
            reasons={int(no): reasons for no, reasons in data.get("reasons", {}).items()},
        )


def latest_baseline_snapshot(paths: Paths) -> Path | None:
    """找最近一次备份的历史冻结快照（检出基准）。"""
    prefix = f"snapshot-{paths.snapshot_id}-"
    candidates = sorted(paths.staging.glob(f"{prefix}*.toml"))
    return candidates[-1] if candidates else None


def delivered_baseline_snapshot(paths: Paths) -> Path | None:
    """取最近交付冻结日对应的 dated 快照作检出基准。

    未交付轮的冻结也会晋升 dated 快照，以"最新 dated"为基准会把未交付修订
    吸收进基准而漏检（2026-12-07 No.449 实锤）。交付冻结日从 manifest.csv
    归档名推导；对应快照缺失（早期批次）时回退最新 dated 并告警。
    """
    baseline = latest_baseline_snapshot(paths)
    delivered = _latest_delivered_freeze_date(paths)
    if not delivered or (baseline is not None and baseline_date(baseline) == delivered):
        return baseline
    candidate = paths.staging / f"snapshot-{paths.snapshot_id}-{delivered}.toml"
    if candidate.is_file():
        return candidate
    LOGGER.warning(
        "最近交付冻结日 %s 的基准快照缺失，回退 %s；注意核对修订检出结果",
        delivered,
        baseline.name if baseline else "（无）",
    )
    return baseline


def _latest_delivered_freeze_date(paths: Paths) -> str:
    """manifest.csv 归档名里的最大冻结日期；无记录返回空串。"""
    manifest = paths.packages_dir / "manifest.csv"
    if not manifest.is_file():
        return ""
    dates = [
        match
        for row in csv.DictReader(manifest.open(encoding="utf-8", newline=""))
        for match in re.findall(r"-(\d{8})-", row.get("archive", ""))
    ]
    return max(dates) if dates else ""


def baseline_date(path: Path) -> str:
    """从 ``snapshot-<id>-<YYYYMMDD>.toml`` 取基准日期；文件名不含日期时返回空串。"""
    suffix = path.stem.rsplit("-", 1)[-1]
    return suffix if len(suffix) == SNAPSHOT_DATE_LEN and suffix.isdigit() else ""


def plan_updates(paths: Paths, baseline_path: Path) -> UpdatePlan:
    """对比基准快照与最新冻结快照，产出修订编号集合。

    只检出已打包（manifest 已记录）的作品：未打包的新登记归新一轮
    type 1，基准中未揭示的占位是 FS 揭示，归 type 2。
    """
    baseline_snapshot = load_snapshot(baseline_path, date=baseline_date(baseline_path) or None)
    current = load_snapshot(paths.frozen_toml)
    baseline_by_no = {work.no: work for work in baseline_snapshot.works}
    packed = packed_nos(paths)
    reasons: dict[int, list[str]] = {}
    for work in current.revealed:
        old = baseline_by_no.get(work.no)
        if old is None or not old.is_revealed:
            continue  # 新登记作品归新一轮 type 1；基准中未揭示的占位是 FS 揭示，归 type 2
        if work.no not in packed:
            continue  # 从未打包的作品无“修订”可言
        why: list[str] = []
        # 内容信号：标题、链接与声明大小；update 时间戳单独刷新（登记描述
        # 修正）不改变包内容，不作为修订依据（2026-10-17 实测 199 个
        # touch-only 假阳性）。
        if old.title != work.title:
            why.append(f"标题变化：{old.title} -> {work.title}")
        if sorted(old.urls) != sorted(work.urls):
            why.append(f"链接集合变化（{len(old.urls)} -> {len(work.urls)}）")
        if old.size_text != work.size_text:
            why.append(f"声明大小变化：{old.size_text or '空'} -> {work.size_text or '空'}")
        if why:
            reasons[work.no] = why
    return UpdatePlan(
        baseline_date=baseline_snapshot.date, baseline_path=baseline_path, nos=sorted(reasons), reasons=reasons
    )


def packed_nos(paths: Paths) -> set[int]:
    """既有清单里已打包的作品编号（UPDATE 修订检出与 pack 增量排除共用）。"""
    manifest = paths.packages_dir / "manifest.csv"
    if not manifest.is_file():
        return set()
    with manifest.open("r", encoding="utf-8", newline="") as handle:
        return {int(row["no"]) for row in csv.DictReader(handle) if row.get("no", "").strip().isdigit()}


def dir_manifest(root: Path) -> dict[str, str]:
    """对目录做 sha512 清单：相对路径 -> 哈希。"""
    result: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            digest = hashlib.sha512()
            with path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
            result[path.relative_to(root).as_posix()] = digest.hexdigest()
    return result


def write_baseline(paths: Paths, nos: list[int]) -> dict[int, str]:
    """处理前记录修订作品的目录现状：编号 -> 目录名。返回写入 baseline 的清单。"""
    manifest: dict[str, object] = {}
    dir_names: dict[int, str] = {}
    for no in nos:
        dir_path = find_work_dir(paths.event_dir, no)
        if dir_path is None:
            manifest[str(no)] = {"dir": "", "files": {}}
            dir_names[no] = ""
            continue
        dir_names[no] = dir_path.name
        manifest[str(no)] = {"dir": dir_path.name, "files": dir_manifest(dir_path)}
    write_json_atomic(paths.staging / BASELINE_FILENAME, manifest)
    return dir_names


def load_baseline(paths: Paths) -> dict[str, dict[str, object]]:
    path = paths.staging / BASELINE_FILENAME
    return dict(json.loads(path.read_text(encoding="utf-8")))


def changed_files(baseline: dict[str, str], current: dict[str, str]) -> list[str]:
    """相对路径或内容变化的文件（含新增与改名）；返回排序后的相对路径列表。"""
    changed = [path for path, digest in current.items() if baseline.get(path) != digest]
    return sorted(changed)

"""命令行入口。"""

from __future__ import annotations

import argparse
import faulthandler
import json
import logging
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from .adopt import adopt as run_adopt
from .browser import DEFAULT_AGENT_BROWSER, download_name, fetch_via_browser, move_download, reset_session
from .config import ConfigError, resolve_executable
from .delta import delta as run_delta
from .download import (
    BROWSER_KINDS,
    ERROR_KINDS,
    RETRYABLE_ERROR_KINDS,
    WorkDownload,
    download_selections,
    failed_works_by_kind,
    load_state,
    save_state,
    summarize,
    write_reports,
    write_reports_from_state,
)
from .listing import list_gdrive_folder
from .pack import GIB, TYPE_REGISTRY, mark_archives_migrated
from .pack import pack as run_pack
from .paths import Paths, resolve_paths
from .process import (
    load_process_state,
    process_all,
    save_process_state,
    write_failed_report,
)
from .round import (
    PHASE_DOWNLOADED,
    PHASE_FROZEN,
    PHASE_PACKED,
    PHASE_PLANNED,
    PHASE_PROCESSED,
    load_round,
    mark_done,
    set_phase,
    sync_round,
)
from .sabun import build_tree, download_entries, fetch_entries, match_entries, save_plan
from .select import (
    Selection,
    SelectionTable,
    apply_overrides,
    build_table,
    parse_candidates,
    select_work,
    write_ambiguous_md,
    write_csv,
)
from .snapshot import Snapshot, freeze, load_snapshot
from .state import write_json_atomic
from .update import (
    BASELINE_FILENAME,
    PLAN_FILENAME,
    delivered_baseline_snapshot,
    packed_nos,
    plan_updates,
    write_baseline,
)
from .verify import find_raw_files, find_work_dir

LOGGER = logging.getLogger("bofgen")

# status 输出中最多列出的待下载编号个数
STATUS_SAMPLE_LIMIT = 40


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )


def _paths_from_args(args: argparse.Namespace) -> Paths:
    return resolve_paths(event=args.event, snapshot_id=args.snapshot_id, config_path=args.config)


def _has_named_dir(event_dir: Path, no: int) -> bool:
    """作品目录存在且已按 <no>. <title> [<artist>] 命名。"""
    dir_path = find_work_dir(event_dir, no)
    return dir_path is not None and not dir_path.name.strip().isdigit()


def _has_named_work_dir(paths: Paths, no: int) -> bool:
    return _has_named_dir(paths.event_dir, no)


def _blocking_ambiguous(table: SelectionTable, only: set[int] | None, event_dir: Path) -> list[Selection]:
    """--only 只查指定作品；全量下载忽略已有合法目录的作品。"""
    return [
        item
        for item in table.ambiguous
        if (only is not None and item.work.no in only) or (only is None and not _has_named_dir(event_dir, item.work.no))
    ]


def _freeze_identity(paths: Paths) -> tuple[str, str]:
    if not paths.freeze_json.is_file():
        return "", ""
    data = json.loads(paths.freeze_json.read_text(encoding="utf-8"))
    return str(data.get("sha256", "")), str(data.get("date", ""))


def _work_status(works: dict[str, object], no: int) -> str:
    info = works.get(str(no))
    return str(info.get("status", "")) if isinstance(info, dict) else ""


def _work_info(works: dict[str, object], no: int) -> dict[str, object]:
    info = works.get(str(no))
    return info if isinstance(info, dict) else {}


def cmd_snapshot(args: argparse.Namespace) -> int:
    paths = _paths_from_args(args)
    source = Path(args.source) if args.source else paths.staging / "fetched.toml"
    details = Path(args.details) if args.details else None
    if not source.is_file():
        LOGGER.error("找不到快照来源文件：%s", source)
        return 2
    snapshot = freeze(source, details, paths, date=args.date)
    LOGGER.info(
        "冻结完成：%s 条作品，%s 条可下载，%s 条 FS 占位，编号至 %s",
        len(snapshot.works),
        len(snapshot.revealed),
        len(snapshot.fs_works),
        snapshot.max_no,
    )
    LOGGER.info("快照文件：%s", paths.frozen_toml)
    return 0


def _load_table(paths: Paths) -> tuple[Snapshot, SelectionTable]:
    snapshot = load_snapshot(paths.frozen_toml)
    table = build_table(snapshot, list_folder=list_gdrive_folder)
    if paths.selection_overrides.is_file():
        overrides = json.loads(paths.selection_overrides.read_text(encoding="utf-8"))
        table = apply_overrides(table, overrides)
        LOGGER.info("已应用人工覆写：%s 项", len(overrides))
    return snapshot, table


def _skipped_nos(paths: Paths) -> set[int]:
    """覆写文件里标记 skip 的作品编号；未配置时为空。"""
    if not paths.selection_overrides.is_file():
        return set()
    overrides = json.loads(paths.selection_overrides.read_text(encoding="utf-8"))
    return {int(no) for no, value in overrides.items() if isinstance(value, dict) and value.get("skip")}


def cmd_select(args: argparse.Namespace) -> int:
    paths = _paths_from_args(args)
    _snapshot, table = _load_table(paths)
    write_csv(table, paths.selection_csv)
    write_ambiguous_md(table, paths.ambiguous_md, packed_nos=packed_nos(paths))
    LOGGER.info("取件决策表：%s", paths.selection_csv)
    LOGGER.info("作品数 %s，歧义 %s 项：%s", len(table.selections), len(table.ambiguous), paths.ambiguous_md)
    for item in table.ambiguous:
        LOGGER.info("  歧义 No.%s %s：%s", item.work.no, item.work.title, "；".join(item.reasons))
    return 0


def _load_overrides(path: Path) -> dict[str, object]:
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        msg = f"覆写文件格式错误：{path} 必须是对象"
        raise TypeError(msg)
    return data


def cmd_override(args: argparse.Namespace) -> int:
    paths = _paths_from_args(args)
    snapshot = load_snapshot(paths.frozen_toml)
    work = next((item for item in snapshot.works if item.no == args.no), None)
    if work is None:
        LOGGER.error("快照里没有 No.%s", args.no)
        return 2
    if not work.is_revealed:
        LOGGER.error("No.%s 尚未揭示，不能写覆写", args.no)
        return 2
    overrides = _load_overrides(paths.selection_overrides)
    if args.show:
        current = overrides.get(str(args.no), {})
        LOGGER.info("No.%s 当前覆写：%s", args.no, json.dumps(current, ensure_ascii=False))
        selection = select_work(work, list_folder=list_gdrive_folder)
        for candidate in parse_candidates(work):
            LOGGER.info("  候选：%s | %s | %s", candidate.label, candidate.url, candidate.kind)
        LOGGER.info("  自动选择：%s", "; ".join(candidate.url for candidate in selection.picks) or "（无）")
        return 0
    if args.clear:
        overrides.pop(str(args.no), None)
        write_json_atomic(paths.selection_overrides, overrides)
        LOGGER.info("No.%s 的覆写已清除", args.no)
        return 0
    reason = args.reason.strip()
    if not reason:
        LOGGER.error("覆写必须写 --reason")
        return 2
    if args.skip:
        entry: dict[str, object] = {"skip": True, "reason": reason}
    elif args.picks:
        selection = select_work(work, list_folder=list_gdrive_folder)
        valid = {candidate.url for candidate in parse_candidates(work)}
        valid.update(candidate.url for candidate in selection.picks + selection.fallbacks)
        unknown = [url for url in args.picks if url not in valid]
        if unknown:
            sample = ", ".join(sorted(valid)[:20])
            LOGGER.error("覆写 URL 不在当前候选中：%s；候选：%s", unknown, sample or "（无）")
            return 2
        entry = {"picks": list(args.picks), "reason": reason}
    else:
        LOGGER.error("必须指定 --picks、--skip、--clear 或 --show")
        return 2
    overrides[str(args.no)] = entry
    write_json_atomic(paths.selection_overrides, overrides)
    LOGGER.info("No.%s 覆写已写入：%s", args.no, json.dumps(entry, ensure_ascii=False))
    return 0


def _state_from_results(snapshot: Snapshot, results: dict[int, WorkDownload]) -> dict[str, object]:
    works: dict[str, object] = {}
    for no, record in results.items():
        works[str(no)] = {
            "status": record.status,
            "files": [
                {"url": outcome.url, "path": str(outcome.path), "size": outcome.size}
                for outcome in record.outcomes
                if outcome.ok
            ],
            "browser": record.browser_urls,
            "errors": record.errors,
            "error_kinds": record.error_kinds,
        }
    return {"date": snapshot.date, "works": works}


def _merged_download_state(paths: Paths, snapshot: Snapshot, results: dict[int, WorkDownload]) -> dict[str, object]:
    """合并既有下载状态：--only 只更新本次触达的作品，不丢其他作品的溯源。"""
    prior = load_state(paths)
    prior_works = prior.get("works")
    merged: dict[str, object] = dict(prior_works) if isinstance(prior_works, dict) else {}
    updated = _state_from_results(snapshot, results)["works"]
    if isinstance(updated, dict):
        merged.update(updated)
    return {"date": snapshot.date, "works": merged}


def cmd_download(args: argparse.Namespace) -> int:
    paths = _paths_from_args(args)
    snapshot, table = _load_table(paths)
    only = {int(token) for token in args.only.split(",")} if args.only else None
    # 歧义门禁只看本轮任务集合：--only 指定作品时只查这些作品；
    # 全量下载时已有合法目录的作品不需要再下载，遗留歧义不拦路。
    ambiguous = _blocking_ambiguous(table, only, paths.event_dir)
    if ambiguous:
        LOGGER.error("存在未裁定的歧义项，请先处理：%s", ", ".join(f"No.{item.work.no}" for item in ambiguous))
        return 3
    tasks = [
        (item.work, item.picks, item.fallbacks) for item in table.selections if only is None or item.work.no in only
    ]
    LOGGER.info(
        "开始下载 %s 个作品（总并发 %s，GDrive 并发 %s，其他单站并发 %s）",
        len(tasks),
        args.workers,
        args.gdrive,
        args.per_host,
    )
    # 看门狗：下载收尾曾出现 worker 线程空转内核态的僵死（无栈可抓），
    # 600 秒周期把全线程栈落 stderr，下次复现自带尸检。
    faulthandler.dump_traceback_later(600, repeat=True)
    try:
        results = download_selections(
            paths,
            tasks,
            workers=args.workers,
            per_host=args.per_host,
            gdrive_host=args.gdrive,
            force=args.force,
            on_progress=lambda current: save_state(paths, _merged_download_state(paths, snapshot, current)),
        )
        write_reports(paths, results, snapshot)
        save_state(paths, _merged_download_state(paths, snapshot, results))
    finally:
        faulthandler.cancel_dump_traceback_later()
    write_reports_from_state(paths, snapshot)
    LOGGER.info(summarize(results))
    LOGGER.info("失败清单：%s；手动清单：%s", paths.failed_md, paths.staging / "manual.md")
    failed = sorted(no for no, record in results.items() if record.status == "failed")
    if failed:
        LOGGER.error("下载失败 %s 个：%s", len(failed), ", ".join(f"No.{no}" for no in failed))
        return 1
    return 0


def cmd_retry_failed(args: argparse.Namespace) -> int:
    paths = _paths_from_args(args)
    failed = failed_works_by_kind(load_state(paths))
    if args.all:
        selected = failed
    else:
        wanted = (
            {kind.strip() for kind in args.kinds.split(",") if kind.strip()}
            if args.kinds
            else set(RETRYABLE_ERROR_KINDS)
        )
        unknown = sorted(wanted - ERROR_KINDS)
        if unknown:
            LOGGER.error("未知错误类型：%s；可用：%s", unknown, ", ".join(sorted(ERROR_KINDS)))
            return 2
        selected = {no: kinds for no, kinds in failed.items() if wanted.intersection(kinds)}
    if not selected:
        LOGGER.info("没有符合条件下载失败的作品")
        return 0
    LOGGER.info(
        "重跑下载失败作品 %s 个：%s",
        len(selected),
        ", ".join(f"No.{no}（{'/'.join(kinds)}）" for no, kinds in sorted(selected.items())),
    )
    if args.dry_run:
        return 0
    only = ",".join(str(no) for no in sorted(selected))
    return cmd_download(
        argparse.Namespace(
            config=args.config,
            event=args.event,
            snapshot_id=args.snapshot_id,
            verbose=args.verbose,
            command="retry-failed",
            func=None,
            only=only,
            workers=args.workers,
            gdrive=args.gdrive,
            per_host=args.per_host,
            force=args.force,
        )
    )


def _prior_works(paths: Paths) -> dict[str, object]:
    state = load_process_state(paths)
    works = state.get("works", {})
    return works if isinstance(works, dict) else {}


def cmd_process(args: argparse.Namespace) -> int:
    paths = _paths_from_args(args)
    snapshot = load_snapshot(paths.frozen_toml)
    skipped = _skipped_nos(paths)
    if skipped:
        snapshot.works = [work for work in snapshot.works if work.no not in skipped]
    only = {int(token) for token in args.only.split(",")} if args.only else None
    if only is not None:
        snapshot = Snapshot(date=snapshot.date, source_path=snapshot.source_path, works=snapshot.works)
        snapshot.works = [work for work in snapshot.works if work.no in only]
    results = process_all(
        paths,
        snapshot,
        remove_media=not args.no_cleanup,
        prior_state=_prior_works(paths),
        force_reconvert=args.reconvert,
        force_reunpack=args.force_reunpack,
    )
    failing = write_failed_report(paths, results)
    save_process_state(paths, results)
    processed = sum(1 for result in results.values() if result.status in {"processed", "skipped"})
    pending = sum(1 for result in results.values() if result.status == "pending")
    LOGGER.info("处理完成 %s，待处理 %s，失败 %s", processed, pending, len(failing))
    if failing:
        LOGGER.warning("失败作品：%s", ", ".join(f"No.{no}" for no in failing))
        LOGGER.warning("失败清单：%s", paths.staging / "processing-failed.md")
        return 1
    return 0


def cmd_migrate(args: argparse.Namespace) -> int:
    paths = _paths_from_args(args)
    names = [name.strip() for name in args.archives if name.strip()]
    results = mark_archives_migrated(paths, names)
    rejected = 0
    for name, note in results:
        LOGGER.info("migrate %s：%s", name, note)
        if note.startswith("拒绝"):
            rejected += 1
    if rejected:
        LOGGER.error("migrate 完成，%s 个拒绝，%s 个成功", rejected, len(results) - rejected)
        return 1
    LOGGER.info("migrate 完成：%s 个全部标记 migrated", len(results))
    return 0


def cmd_adopt(args: argparse.Namespace) -> int:
    paths = _paths_from_args(args)
    try:
        summary = run_adopt(
            paths,
            source_repo=Path(args.source_repo).expanduser() if args.source_repo else None,
            target_sha=args.freeze_sha or "",
            target_date=args.freeze_date or "",
            apply=args.yes,
            verify=not args.no_verify,
            replay=not args.no_snapshot,
        )
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        LOGGER.error("%s", exc)
        return 2
    archives = summary.get("archives")
    archive_count = len(archives) if isinstance(archives, list) else 0
    LOGGER.info(
        "接续%s：%s 个归档，%s 个作品",
        "完成" if args.yes else "计划",
        archive_count,
        summary["works"],
    )
    if summary.get("failing"):
        return 1
    return 0


def cmd_update(args: argparse.Namespace) -> int:
    """一轮更新一次到位：同步→冻结→裁定→修订检出→下载→重解→type 3→type 4。

    任一步失败即停并给出人工指引；各子命令幂等，修复后重跑本命令即续传。
    已处理完的修订作品由 update-round.json 记录，重跑不重复重下重解。
    """
    paths = _paths_from_args(args)
    # 基准必须在冻结前取：同日二次冻结会让"最新历史快照"变成今天这份，自己跟自己比对
    baseline_path = delivered_baseline_snapshot(paths)
    if baseline_path is None:
        LOGGER.warning("暂存目录没有历史冻结快照，跳过修订检出（首次运行）")
        # 首次运行不能读到上一轮残留的修订计划
        for name in (PLAN_FILENAME, BASELINE_FILENAME):
            (paths.staging / name).unlink(missing_ok=True)

    def ns(**overrides: object) -> argparse.Namespace:
        values: dict[str, object] = {
            "config": args.config,
            "event": args.event,
            "snapshot_id": args.snapshot_id,
            "verbose": args.verbose,
            "command": "update",
            "func": None,
        }
        values.update(overrides)
        return argparse.Namespace(**values)

    def run(step: str, guidance: str, handler: Callable[[], int]) -> bool:
        LOGGER.info("=== update · %s ===", step)
        try:
            code = handler()
        except Exception as exc:  # noqa: BLE001 - 编排层兜底：单步异常视同该步失败，交给人工指引
            LOGGER.error("%s 异常：%s", step, exc)
            code = 1
        if code != 0:
            LOGGER.error("停在 %s。修复后重跑 bofgen update 续传。指引：%s", step, guidance)
            return False
        return True

    def sync() -> int:
        if not args.source:
            LOGGER.warning("未提供 --source，跳过数据源同步")
            return 0
        repo = Path(args.source).parent
        result = subprocess.run(
            ["git", "-C", str(repo), "pull", "--ff-only"],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            LOGGER.error("数据源拉取失败：%s", (result.stderr or result.stdout).strip()[:300])
            return 2
        LOGGER.info("数据源已同步：%s", (result.stdout or "").strip()[:120])
        return 0

    if not run("数据源同步", "解决数据源仓库的 git 冲突或网络问题后重跑", sync):
        return 1

    steps = [
        (
            "冻结快照",
            "确认 --source/--details 指向 manbow-event-data 的 events/152.toml 与 152.details.toml",
            lambda: cmd_snapshot(ns(source=args.source, details=args.details, date=None)),
        ),
        (
            "取件决策",
            "查看暂存目录 ambiguous.md，裁定后写入 selection-overrides.json",
            lambda: cmd_select(ns()),
        ),
        (
            "修订检出",
            "确认暂存目录 update-plan.json 的修订编号符合预期",
            (lambda: cmd_update_plan(ns(baseline=str(baseline_path)))) if baseline_path else (lambda: 0),
        ),
    ]
    for step, guidance, handler in steps:
        if not run(step, guidance, handler):
            return 1

    plan_path = paths.staging / PLAN_FILENAME
    revisions: list[int] = []
    if plan_path.is_file():
        payload = json.loads(plan_path.read_text(encoding="utf-8"))
        revisions = [int(no) for no in payload.get("nos", [])]
    snapshot_sha, frozen_date = _freeze_identity(paths)
    round_state = sync_round(paths, snapshot_sha, frozen_date, revisions)
    if round_state.phase == PHASE_FROZEN:
        set_phase(paths, round_state, PHASE_PLANNED)
    done = set(round_state.done_revisions)
    pending = [no for no in revisions if no not in done or not _has_named_work_dir(paths, no)]
    LOGGER.info("修订作品 %s 个，其中待重解 %s 个", len(revisions), len(pending))

    pending_text = ",".join(str(no) for no in pending)

    def download_revisions() -> int:
        if not pending:
            return 0
        code = cmd_download(ns(only=pending_text, force=True, workers=4, gdrive=3, per_host=2))
        if code == 0:
            set_phase(paths, round_state, PHASE_DOWNLOADED)
        return code

    if not run(
        "下载修订作品",
        "看 failed.md 与 manual.md：失败重试、受限来源跑 bofgen browser 或手动放入 raw/ 后重跑",
        download_revisions,
    ):
        return 1

    def download_new() -> int:
        return cmd_download(ns(only=None, force=False, workers=4, gdrive=3, per_host=2))

    if not run("下载新作品", "同修订下载指引", download_new):
        return 1

    def browser_queue() -> int:
        _snapshot, table = _load_table(paths)
        pending_set = set(pending)
        queued = [
            item.work.no
            for item in table.selections
            if any(candidate.kind in BROWSER_KINDS for candidate in item.picks)
            and (not _has_named_work_dir(paths, item.work.no) or item.work.no in pending_set)
        ]
        if not queued:
            LOGGER.info("浏览器队列无未交付作品，跳过")
            return 0
        return cmd_browser(ns(only=",".join(str(no) for no in queued), session="bofgen-browser", save_state=True))

    if not run(
        "浏览器兜底下载",
        "受限来源配额耗尽时换代理出口；手动下载的文件按 raw/<no> <slug>.<ext> 放入后重跑",
        browser_queue,
    ):
        return 1

    def process_revisions() -> int:
        if not pending:
            return 0
        code = cmd_process(ns(only=pending_text, no_cleanup=False, reconvert=False, force_reunpack=True))
        state = load_process_state(paths)
        works_raw = state.get("works", {})
        works = works_raw if isinstance(works_raw, dict) else {}
        finished = [
            no
            for no in pending
            if _work_status(works, no) in {"processed", "skipped"} and _has_named_work_dir(paths, no)
        ]
        mark_done(paths, round_state, finished)
        if code != 0:
            return code
        unfinished = sorted(set(pending) - set(finished))
        if unfinished:
            LOGGER.error("修订重解未完成：%s", ", ".join(f"No.{no}" for no in unfinished))
            return 1
        set_phase(paths, round_state, PHASE_PROCESSED)
        return 0

    if not run(
        "重解修订作品",
        "本步耗时较长不要套短超时；HQ 转换失败见 processing-failed.md，浮点 WAV 保留属正常警告",
        process_revisions,
    ):
        return 1

    def process_new() -> int:
        return cmd_process(ns(only=None, no_cleanup=False, reconvert=False, force_reunpack=False))

    if not run("处理新作品", "看 processing-failed.md", process_new):
        return 1

    def delta_step() -> int:
        code = cmd_delta(ns(dry_run=False, fs_nos=None, max_gib=args.max_gib))
        if code == 0:
            set_phase(paths, round_state, PHASE_PACKED)
        return code

    if not run(
        "type 1/2/3 对账出包",
        "看 pack-blocked.json；缺 historical-archives.json 登记时先确认历史归档再补登记",
        delta_step,
    ):
        return 1

    def sabun_step() -> int:
        try:
            return cmd_sabun(
                ns(
                    since=args.since,
                    max_pages=60,
                    workers=4,
                    refresh=True,
                    dry_run=False,
                    no_pack=False,
                    max_gib=args.max_gib,
                )
            )
        except RuntimeError as exc:
            if "没有可打包的作品" in str(exc):
                LOGGER.info("Stella 侧无新增差分，跳过 type 4")
                return 0
            raise

    if not run(
        "type 4 Stella 差分",
        "看 sabun-manual.md；无新增差分属正常跳过",
        sabun_step,
    ):
        return 1

    LOGGER.info("update 全部完成")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    paths = _paths_from_args(args)
    snapshot = load_snapshot(paths.frozen_toml)
    downloads = load_state(paths)
    processed = load_process_state(paths)
    works_state_raw = downloads.get("works", {})
    works_state = works_state_raw if isinstance(works_state_raw, dict) else {}
    processed_raw = processed.get("works", {})
    processed_works = processed_raw if isinstance(processed_raw, dict) else {}
    pending_download: list[int] = []
    downloaded: list[int] = []
    skipped = _skipped_nos(paths)
    active = [work for work in snapshot.revealed if work.no not in skipped]
    for work in active:
        if (
            find_raw_files(paths.raw_dir, work.no)
            or find_raw_files(paths.manual_dir, work.no)
            or find_work_dir(paths.event_dir, work.no) is not None
        ):
            downloaded.append(work.no)
        else:
            pending_download.append(work.no)
    processed_ok = [
        int(no)
        for no, value in processed_works.items()
        if isinstance(value, dict) and value.get("status") in {"processed", "skipped"}
    ]
    failed = [
        int(no) for no, value in processed_works.items() if isinstance(value, dict) and value.get("status") == "failed"
    ]
    active_nos = {work.no for work in active}
    browser = sorted(work.no for work in active if _work_info(works_state, work.no).get("browser"))
    failed_download = sorted(work.no for work in active if _work_info(works_state, work.no).get("status") == "failed")
    failed_process = sorted(no for no in failed if no in active_nos)
    delivered = packed_nos(paths)
    round_state = load_round(paths)
    revisions = set(round_state.revisions) if round_state is not None else set()
    missing_dirs = sorted(no for no in active_nos if no not in delivered and not _has_named_work_dir(paths, no))
    blockers = {
        "download_failed": failed_download,
        "process_failed": failed_process,
        "missing_dirs": missing_dirs,
    }
    payload: dict[str, object] = {
        "schema_version": 1,
        "event": paths.event,
        "snapshot": {
            "date": snapshot.date,
            "max_no": snapshot.max_no,
            "revealed": len(snapshot.revealed),
        },
        "counts": {
            "works": len(active),
            "downloaded": len(downloaded),
            "pending_download": len(pending_download),
            "processed": len(processed_ok),
            "failed_download": len(failed_download),
            "failed_process": len(failed_process),
            "browser": len(browser),
            "delivered": len(delivered & active_nos),
        },
        "gates": {
            "packable": not any(blockers.values()),
            "blockers": blockers,
        },
        "round": (
            {
                "phase": round_state.phase,
                "frozen_date": round_state.frozen_date,
                "snapshot_sha256": round_state.snapshot_sha256,
                "revisions": round_state.revisions,
                "done_revisions": round_state.done_revisions,
            }
            if round_state is not None
            else None
        ),
        "works": {
            str(work.no): {
                "download": str(_work_info(works_state, work.no).get("status", "pending")),
                "browser": _work_info(works_state, work.no).get("browser", []),
                "process": _work_status(processed_works, work.no) or "pending",
                "delivered": work.no in delivered,
                "revision": work.no in revisions,
                "pending_download": work.no in pending_download,
                "errors": _work_info(works_state, work.no).get("errors", []),
                "error_kinds": _work_info(works_state, work.no).get("error_kinds", []),
                "process_errors": _work_info(processed_works, work.no).get("errors", []),
            }
            for work in active
        },
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    LOGGER.info(
        "作品 %s：已下载/已处理 %s，待下载 %s，已处理 %s，处理失败 %s，待浏览器 %s",
        len(active),
        len(downloaded),
        len(pending_download),
        len(processed_ok),
        len(failed),
        len(browser),
    )
    if pending_download:
        LOGGER.info(
            "待下载：%s",
            ", ".join(str(no) for no in pending_download[:STATUS_SAMPLE_LIMIT])
            + (" …" if len(pending_download) > STATUS_SAMPLE_LIMIT else ""),
        )
    if failed:
        LOGGER.info("处理失败：%s", ", ".join(str(no) for no in failed))
    if browser:
        LOGGER.info("待浏览器：%s", ", ".join(str(no) for no in browser))
    return 0


def cmd_update_plan(args: argparse.Namespace) -> int:
    paths = _paths_from_args(args)
    baseline_path = Path(args.baseline) if args.baseline else delivered_baseline_snapshot(paths)
    if baseline_path is None or not baseline_path.is_file():
        LOGGER.error("找不到历史冻结快照作基准：请用 --baseline 指定 snapshot-<id>-<日期>.toml")
        return 2
    plan = plan_updates(paths, baseline_path)
    if not plan.nos:
        # 空计划也要落盘：否则下游会继续读到上一轮的修订集合
        plan.save(paths)
        LOGGER.info("对比基准 %s：无修订作品，无需 UPDATE 包", baseline_path.name)
        return 0
    write_baseline(paths, plan.nos)
    plan.save(paths)
    LOGGER.info("基准快照：%s（冻结日 %s）", baseline_path.name, plan.baseline_date)
    for no in plan.nos:
        LOGGER.info("  No.%s：%s", no, "；".join(plan.reasons[no]))
    LOGGER.info("修订 %s 个；基准清单与计划已写入暂存目录，处理后用 pack --type 3 打包", len(plan.nos))
    return 0


def cmd_pack(args: argparse.Namespace) -> int:
    paths = _paths_from_args(args)
    snapshot, table = _load_table(paths)
    write_reports_from_state(paths, snapshot)
    only = {int(token) for token in args.only.split(",")} if args.only else None
    summary = run_pack(
        paths,
        snapshot,
        table,
        limit=int(args.max_gib * GIB),
        dry_run=args.dry_run,
        reuse_archives=args.reuse_archives,
        repack=args.repack,
        pack_type=args.type,
        only_nos=only,
    )
    if summary.get("archives"):
        archives = summary["archives"]
        if isinstance(archives, list):
            LOGGER.info("输出归档：%s", ", ".join(str(name) for name in archives))
    if summary.get("not_ready") or summary.get("failing") or summary.get("missing"):
        return 1
    return 0


def cmd_delta(args: argparse.Namespace) -> int:
    paths = _paths_from_args(args)
    snapshot, table = _load_table(paths)
    write_reports_from_state(paths, snapshot)
    fs_nos = {int(token) for token in args.fs_nos.split(",")} if args.fs_nos else None
    summary = run_delta(
        paths,
        snapshot,
        table,
        limit=int(args.max_gib * GIB),
        dry_run=args.dry_run,
        fs_nos=fs_nos,
    )
    if summary.get("archives"):
        archives = summary["archives"]
        if isinstance(archives, list):
            LOGGER.info("输出归档：%s", ", ".join(str(name) for name in archives))
    if summary.get("missing") or summary.get("blocked"):
        return 1
    return 0


def cmd_sabun(args: argparse.Namespace) -> int:
    paths = _paths_from_args(args)
    snapshot = load_snapshot(paths.frozen_toml)
    entries = fetch_entries(paths, since=args.since, max_pages=args.max_pages, refresh=args.refresh)
    entries = download_entries(paths, entries, workers=args.workers)
    entries = match_entries(paths, snapshot, entries)
    build_root = build_tree(paths, entries, dry_run=args.dry_run)
    save_plan(paths, entries, build_root)
    matched = sum(1 for entry in entries if entry.matched_nos)
    LOGGER.info("SABUN：%s 个条目，匹配 %s 个，计划已写入暂存目录", len(entries), matched)
    if args.dry_run or args.no_pack:
        return 0
    table = SelectionTable(date=snapshot.date, selections=[])
    summary = run_pack(paths, snapshot, table, limit=int(args.max_gib * GIB), pack_type=4)
    archives = summary.get("archives")
    if isinstance(archives, list):
        LOGGER.info("输出归档：%s", ", ".join(str(name) for name in archives))
    return 0


def cmd_browser(args: argparse.Namespace) -> int:
    paths = _paths_from_args(args)
    snapshot, table = _load_table(paths)
    only = {int(token) for token in args.only.split(",")} if args.only else None
    session = args.session
    executable = resolve_executable(paths.tools.agent_browser, DEFAULT_AGENT_BROWSER)
    download_dir = paths.cache_dir / "browser-dl"
    reset_session(session, download_dir, executable)
    browser_selections = [
        item
        for item in table.selections
        if (only is None or item.work.no in only) and any(candidate.kind in BROWSER_KINDS for candidate in item.picks)
    ]
    if not browser_selections:
        LOGGER.info("没有待浏览器处理的作品")
        return 0
    for item in browser_selections:
        no = item.work.no
        if find_raw_files(paths.raw_dir, no):
            continue
        for index, candidate in enumerate(item.picks):
            if candidate.kind not in BROWSER_KINDS:
                continue
            LOGGER.info("No.%s 浏览器下载：%s（%s）", no, candidate.label or candidate.url, candidate.kind)
            fetched = fetch_via_browser(candidate.url, download_dir, session, executable)
            if fetched is None:
                LOGGER.warning("No.%s 浏览器下载失败：%s", no, candidate.url)
                continue
            extension = fetched.suffix.lower() or ".zip"
            base = download_name(candidate.url, no, index, fetched.name)
            target = paths.raw_dir / f"{base}{extension}"
            move_download(fetched, target)
            LOGGER.info("No.%s 浏览器下载完成：%s", no, target.name)
    tasks = [(item.work, item.picks, item.fallbacks) for item in browser_selections]
    results = download_selections(paths, tasks, force=False)
    write_reports(paths, results, snapshot)
    if args.save_state:
        save_state(paths, _merged_download_state(paths, snapshot, results))
        write_reports_from_state(paths, snapshot)
    LOGGER.info(summarize(results))
    failed = sorted(no for no, record in results.items() if record.status == "failed")
    required = set(only) if only is not None else set()
    missing = sorted(
        item.work.no
        for item in browser_selections
        if not find_raw_files(paths.raw_dir, item.work.no)
        and not find_raw_files(paths.manual_dir, item.work.no)
        and (item.work.no in required or not _has_named_work_dir(paths, item.work.no))
    )
    if missing:
        LOGGER.error("浏览器下载后仍缺原始包：%s", ", ".join(f"No.{no}" for no in missing))
    if failed or missing:
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="bofgen", description="BMS 活动大包生成器")
    parser.add_argument("--config", help="配置文件路径；缺省依次查 BOFGEN_CONFIG 与平台配置目录")
    parser.add_argument("--event", default="BOF22")
    parser.add_argument("--snapshot-id", default="152")
    parser.add_argument("--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    snap = sub.add_parser("snapshot", help="冻结快照到暂存目录")
    snap.add_argument("--source", help="来源 152.toml 路径")
    snap.add_argument("--details", help="来源 152.details.toml 路径")
    snap.add_argument("--date", help="快照日期 YYYYMMDD，默认今天")
    snap.set_defaults(func=cmd_snapshot)

    select = sub.add_parser("select", help="生成取件决策表与歧义清单")
    select.set_defaults(func=cmd_select)

    override = sub.add_parser("override", help="写入或查看人工取件覆写")
    override.add_argument("no", type=int, help="作品编号")
    override_group = override.add_mutually_exclusive_group(required=True)
    override_group.add_argument("--picks", nargs="+", help="指定取件 URL，必须是当前候选")
    override_group.add_argument("--skip", action="store_true", help="整条排除该作品")
    override_group.add_argument("--clear", action="store_true", help="清除该作品的覆写")
    override_group.add_argument("--show", action="store_true", help="查看当前覆写与候选")
    override.add_argument("--reason", default="", help="覆写原因，picks 与 skip 必填")
    override.set_defaults(func=cmd_override)

    download = sub.add_parser("download", help="按取件决策下载原始包")
    download.add_argument("--only", help="只处理指定作品编号，逗号分隔")
    download.add_argument("--workers", type=int, default=4, help="总并发数")
    download.add_argument("--gdrive", type=int, default=3, help="GDrive 并发数")
    download.add_argument("--per-host", type=int, default=2, help="其他来源单站并发数")
    download.add_argument("--force", action="store_true", help="忽略已存在的原始包")
    download.set_defaults(func=cmd_download)

    retry = sub.add_parser("retry-failed", help="按错误类型重跑下载失败的作品")
    retry.add_argument(
        "--kinds",
        help=(
            "逗号分隔的错误类型，缺省 network,truncated；"
            "可用 quota/rate_limit/auth/html/truncated/network/not_found/disk/unknown"
        ),
    )
    retry.add_argument("--all", action="store_true", help="重跑全部下载失败作品，不按类型过滤")
    retry.add_argument("--dry-run", action="store_true", help="只列出将重跑的作品")
    retry.add_argument("--force", action="store_true", help="忽略已存在的原始包")
    retry.add_argument("--workers", type=int, default=4, help="总并发数")
    retry.add_argument("--gdrive", type=int, default=3, help="GDrive 并发数")
    retry.add_argument("--per-host", type=int, default=2, help="其他来源单站并发数")
    retry.set_defaults(func=cmd_retry_failed)

    process = sub.add_parser("process", help="解压、命名并 HQ 化原始包")
    process.add_argument("--only", help="只处理指定作品编号，逗号分隔")
    process.add_argument("--no-cleanup", action="store_true", help="跳过冗余媒体清理")
    process.add_argument("--reconvert", action="store_true", help="对已处理作品重新执行 HQ 转换")
    process.add_argument(
        "--force-reunpack", action="store_true", help="修订作品丢弃现有目录并重新解压（type 3 用，先跑 update-plan）"
    )
    process.set_defaults(func=cmd_process)

    status = sub.add_parser("status", help="查看当前进度")
    status.add_argument("--json", action="store_true", help="输出完整 JSON 状态")
    status.set_defaults(func=cmd_status)

    pack = sub.add_parser("pack", help="按 4GiB 切分并生成归档与清单")
    pack.add_argument(
        "--type",
        type=int,
        choices=sorted(TYPE_REGISTRY),
        default=1,
        help="打包类型：1 NEW-GENERAL（增量轮）/ 2 NEW-FINAL-STRIKER / 3 UPDATE / 4 APPEND-SABUN",
    )
    pack.add_argument("--only", help="只打包指定作品编号，逗号分隔（type 2 传 FS 编号集合）")
    pack.add_argument("--max-gib", type=float, default=4.0, help="单包压缩前大小上限（GiB）")
    pack.add_argument("--dry-run", action="store_true", help="只计算切分，不创建归档")
    pack.add_argument("--reuse-archives", action="store_true", help="复用已有归档，只重建清单与哈希")
    pack.add_argument(
        "--repack",
        action="append",
        default=[],
        metavar="归档名",
        help="只重建列出的归档（逗号分隔或重复传入），其余沿用现有文件并重新核对",
    )
    pack.set_defaults(func=cmd_pack)

    delta = sub.add_parser("delta", help="按当前目录与已交付清单对账，一次产出 type 1/2/3 更新包")
    delta.add_argument("--dry-run", action="store_true", help="只对账出报告，不打包")
    delta.add_argument("--fs-nos", help="人工指定 FINAL STRIKER 编号集合（缺省从揭示前冻结快照占位行提取）")
    delta.add_argument("--max-gib", type=float, default=4.0, help="单包压缩前大小上限（GiB）")
    delta.set_defaults(func=cmd_delta)

    sabun = sub.add_parser("sabun", help="抓取 Stella BOF22 差分并产出 type 4 SABUN 包")
    sabun.add_argument("--since", default="2026-10-01", help="全站扫描的发布日期下限 YYYY-MM-DD")
    sabun.add_argument("--max-pages", type=int, default=60, help="全站列表最多扫描页数")
    sabun.add_argument("--workers", type=int, default=4, help="差分下载并发数")
    sabun.add_argument("--refresh", action="store_true", help="忽略已有条目缓存，重新抓取 Stella 列表")
    sabun.add_argument("--dry-run", action="store_true", help="只抓取、匹配并整理计划，不打包")
    sabun.add_argument("--no-pack", action="store_true", help="抓取、匹配并整理，但不出包")
    sabun.add_argument("--max-gib", type=float, default=4.0, help="单包压缩前大小上限（GiB）")
    sabun.set_defaults(func=cmd_sabun)

    update = sub.add_parser("update-plan", help="检出 type 3 UPDATE 修订作品并写基准清单")
    update.add_argument("--baseline", help="基准快照路径；缺省取暂存目录里最新一份历史冻结快照")
    update.set_defaults(func=cmd_update_plan)

    migrate = sub.add_parser("migrate", help="把已上传网盘的归档标记为 migrated（可从本机删除）")
    migrate.add_argument("archives", nargs="+", help="归档名，如 BOF22-20261113-3-UPDATE-001-474.7z")
    migrate.set_defaults(func=cmd_migrate)

    adopt = sub.add_parser("adopt", help="新机接续：校验归档、重放快照并重建作品库（默认 dry-run）")
    adopt.add_argument("--source-repo", help="manbow-event-data 仓库路径，缺省 ~/Codes/manbow-event-data")
    adopt.add_argument("--freeze-sha", help="目标冻结快照的 sha256，缺省读 freeze.json")
    adopt.add_argument("--freeze-date", help="目标冻结日期 YYYYMMDD，缺省读 freeze.json")
    adopt.add_argument("--yes", action="store_true", help="执行重建；缺省只打印计划")
    adopt.add_argument("--no-verify", action="store_true", help="跳过归档 SHA-256 核对")
    adopt.add_argument("--no-snapshot", action="store_true", help="跳过快照重放（已冻结时用）")
    adopt.set_defaults(func=cmd_adopt)

    update = sub.add_parser("update", help="一轮更新一次到位：同步→冻结→裁定→下载→重解→type 3/4，失败即停可续传")
    update.add_argument("--source", help="来源 152.toml 路径（同 snapshot）")
    update.add_argument("--details", help="来源 152.details.toml 路径（同 snapshot）")
    update.add_argument("--since", default="2026-10-01", help="sabun 全站扫描的发布日期下限")
    update.add_argument("--max-gib", type=float, default=4.0, help="单包压缩前大小上限（GiB）")
    update.set_defaults(func=cmd_update)
    browser = sub.add_parser("browser", help="用 agent-browser 处理 OneDrive/MEGA/百度/蓝奏")
    browser.add_argument("--only", help="只处理指定作品编号，逗号分隔")
    browser.add_argument("--session", default="bofgen-browser", help="agent-browser 会话名")
    browser.add_argument("--save-state", action="store_true", help="同时写入下载状态")
    browser.set_defaults(func=cmd_browser)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _setup_logging(args.verbose)
    try:
        return int(args.func(args))
    except (ConfigError, FileNotFoundError, TypeError, ValueError) as exc:
        LOGGER.error("%s", exc)
        return 2


if __name__ == "__main__":
    sys.exit(main())

"""命令行入口。"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from .download import WorkDownload, download_selections, save_state, summarize, write_reports
from .listing import list_gdrive_folder
from .paths import Paths, resolve_paths
from .select import SelectionTable, apply_overrides, build_table, write_ambiguous_md, write_csv
from .snapshot import Snapshot, freeze, load_snapshot

LOGGER = logging.getLogger("bofgen")


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )


def _paths_from_args(args: argparse.Namespace) -> Paths:
    return resolve_paths(event=args.event, snapshot_id=args.snapshot_id)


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


def cmd_select(args: argparse.Namespace) -> int:
    paths = _paths_from_args(args)
    _snapshot, table = _load_table(paths)
    write_csv(table, paths.selection_csv)
    write_ambiguous_md(table, paths.ambiguous_md)
    LOGGER.info("取件决策表：%s", paths.selection_csv)
    LOGGER.info("作品数 %s，歧义 %s 项：%s", len(table.selections), len(table.ambiguous), paths.ambiguous_md)
    for item in table.ambiguous:
        LOGGER.info("  歧义 No.%s %s：%s", item.work.no, item.work.title, "；".join(item.reasons))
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
        }
    return {"date": snapshot.date, "works": works}


def cmd_download(args: argparse.Namespace) -> int:
    paths = _paths_from_args(args)
    snapshot, table = _load_table(paths)
    ambiguous = table.ambiguous
    if ambiguous:
        LOGGER.error("存在未裁定的歧义项，请先处理：%s", ", ".join(f"No.{item.work.no}" for item in ambiguous))
        return 3
    only = {int(token) for token in args.only.split(",")} if args.only else None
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
    results = download_selections(
        paths,
        tasks,
        workers=args.workers,
        per_host=args.per_host,
        gdrive_host=args.gdrive,
        force=args.force,
        on_progress=lambda current: save_state(paths, _state_from_results(snapshot, current)),
    )
    write_reports(paths, results, snapshot)
    save_state(paths, _state_from_results(snapshot, results))
    LOGGER.info(summarize(results))
    LOGGER.info("失败清单：%s；手动清单：%s", paths.failed_md, paths.staging / "manual.md")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="bofgen", description="BMS 活动大包生成器")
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

    download = sub.add_parser("download", help="按取件决策下载原始包")
    download.add_argument("--only", help="只处理指定作品编号，逗号分隔")
    download.add_argument("--workers", type=int, default=4, help="总并发数")
    download.add_argument("--gdrive", type=int, default=3, help="GDrive 并发数")
    download.add_argument("--per-host", type=int, default=2, help="其他来源单站并发数")
    download.add_argument("--force", action="store_true", help="忽略已存在的原始包")
    download.set_defaults(func=cmd_download)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _setup_logging(args.verbose)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())

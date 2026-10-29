"""Stella 差分：抓取 BO22 相关条目、下载、匹配作品并整理进 type 4 包。"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import tempfile
import time
import tomllib
import unicodedata
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path

import requests
from bms import parse_bms_file

from .paths import Paths
from .snapshot import Snapshot
from .verify import find_work_dir

LOGGER = logging.getLogger("bofgen.sabun")

STELLA_BASE = "https://stellabms.xyz"
ENTRIES_FILENAME = "sabun-entries.json"
PLAN_FILENAME = "sabun-plan.json"
MANUAL_FILENAME = "sabun-manual.md"
RAW_DIRNAME = "sabun-raw"
BUILD_DIRNAME = "sabun-build"
DEFAULT_SINCE = "2026-10-01"
DEFAULT_WORKERS = 4
DEFAULT_MAX_PAGES = 60
DEFAULT_TIMEOUT = 60
CHART_SUFFIXES = (".bms", ".bme", ".bml", ".pms", ".bmson")
MEDIA_SUFFIXES = (".wav", ".ogg", ".flac", ".mp3", ".png", ".jpg", ".jpeg", ".bmp", ".mp4", ".avi", ".wmv", ".mpg")
ARTIST_SIMILARITY = 0.6
SUSPECT_TITLE_SIMILARITY = 0.7
SUSPECT_ARTIST_SIMILARITY = 0.75
CARD_MIN_LINES = 3


@dataclass
class SabunEntry:
    id: str
    title: str
    artist: str
    uploader: str
    date: str
    page: int
    event: bool = False
    matched_nos: list[int] = field(default_factory=list)
    charts: list[str] = field(default_factory=list)
    media: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "title": self.title,
            "artist": self.artist,
            "uploader": self.uploader,
            "date": self.date,
            "page": self.page,
            "event": self.event,
            "matched_nos": self.matched_nos,
            "charts": self.charts,
            "media": self.media,
            "warnings": self.warnings,
        }


def _norm_title(value: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", value)).strip().lower()


def _title_variants(value: str) -> set[str]:
    """标题匹配候选：原名、去掉末尾括号差分名、去掉所有括号内容。"""
    title = value.strip()
    variants = {_norm_title(title)}
    variants.add(_norm_title(re.sub(r"\s*[\[\(（【][^\]\)）】]*[\]\)）】]\s*$", "", title)))
    variants.add(_norm_title(re.sub(r"[\[\(（【][^\]）】]*[\]\)）】]", "", title)))
    return variants


def _parse_card(text: str, page: int) -> SabunEntry | None:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return None
    match = re.match(r"^(\d+)\.\s*(.+)$", lines[0])
    if match is None:
        return None
    entry = SabunEntry(id=match.group(1), title=match.group(2).strip(), artist="", uploader="", date="", page=page)
    if len(lines) >= CARD_MIN_LINES and lines[1] == "/":
        entry.artist = lines[2]
    for line in lines:
        uploader = re.match(r"^Uploader:\s*(.+)$", line)
        if uploader:
            entry.uploader = uploader.group(1).strip()
        date = re.search(r"\((\d{4}/\d{2}/\d{2})", line)
        if date and not entry.date:
            entry.date = date.group(1).replace("/", "-")
    return entry


def _browser_eval(url: str, expression: str, retries: int = 3) -> list[str]:
    """用 agent-browser 打开列表页并提取卡片文本；Cloudflare 挑战时重试。"""
    last_error = ""
    for _attempt in range(retries):
        try:
            subprocess.run(["agent-browser", "open", url], check=True, capture_output=True, text=True)
            time.sleep(2)
            result = subprocess.run(["agent-browser", "eval", expression], check=True, capture_output=True, text=True)
            raw = result.stdout.strip()
            if raw and raw != '""':
                data = json.loads(raw)
                if isinstance(data, str):
                    data = json.loads(data)
                if isinstance(data, list):
                    return [str(item) for item in data]
            last_error = "页面没有返回卡片数据"
        except (subprocess.CalledProcessError, json.JSONDecodeError) as exc:
            last_error = str(exc)
        time.sleep(3)
    msg = f"抓取 Stella 页面失败（{url}）：{last_error}"
    raise RuntimeError(msg)


def _scrape_page(url: str, page: int) -> list[SabunEntry]:
    expression = (
        "JSON.stringify(Array.from(document.querySelectorAll('a[href^=\"/uploader/\"]'))"
        ".filter(a=>/^\\d+\\./.test(a.textContent.trim()))"
        ".map(a=>{let p=a;for(let i=0;i<5;i++)p=p.parentElement;return p.innerText}))"
    )
    cards = _browser_eval(url, expression)
    entries = [_parse_card(card, page) for card in cards]
    return [entry for entry in entries if entry is not None]


def fetch_entries(
    paths: Paths,
    since: str = DEFAULT_SINCE,
    max_pages: int = DEFAULT_MAX_PAGES,
    refresh: bool = False,
) -> list[SabunEntry]:
    """抓取 Event=BOF22 全量条目，再扫全站最近页补充未标 Event 的差分。"""
    target = paths.staging / ENTRIES_FILENAME
    if target.is_file() and not refresh:
        data = json.loads(target.read_text(encoding="utf-8"))
        return [SabunEntry(**item) for item in data]

    event_entries = _scrape_page(f"{STELLA_BASE}/uploader?event=BOF22", page=0)
    for entry in event_entries:
        entry.event = True
    by_id = {entry.id: entry for entry in event_entries}

    for page in range(1, max_pages + 1):
        entries = _scrape_page(f"{STELLA_BASE}/uploader?page={page}", page=page)
        if not entries:
            break
        recent = [entry for entry in entries if entry.date >= since]
        for entry in recent:
            by_id.setdefault(entry.id, entry)
        if not recent:
            break
    result = sorted(by_id.values(), key=lambda item: int(item.id))
    paths.staging.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps([entry.to_dict() for entry in result], ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    LOGGER.info("Stella 条目：%s 个（Event=BOF22 %s 个）", len(result), len(event_entries))
    return result


def download_entries(paths: Paths, entries: list[SabunEntry], workers: int = DEFAULT_WORKERS) -> list[SabunEntry]:
    raw_dir = paths.staging / RAW_DIRNAME
    raw_dir.mkdir(parents=True, exist_ok=True)

    def fetch(entry: SabunEntry) -> tuple[SabunEntry, str]:
        dest = raw_dir / f"{entry.id}.zip"
        if dest.is_file() and dest.stat().st_size > 0:
            return entry, ""
        try:
            response = requests.get(
                f"{STELLA_BASE}/upload/{entry.id}",
                timeout=DEFAULT_TIMEOUT,
                headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"},
            )
            response.raise_for_status()
            if not response.content.startswith(b"PK"):
                return entry, f"非 zip 响应（{response.headers.get('content-type', '')}）"
            temporary = dest.with_suffix(".part")
            temporary.write_bytes(response.content)
            temporary.replace(dest)
        except requests.RequestException as exc:
            return entry, str(exc)
        else:
            return entry, ""

    failed = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(fetch, entry) for entry in entries]
        for future in as_completed(futures):
            entry, error = future.result()
            if error:
                failed += 1
                entry.warnings.append(f"下载失败：{error}")
                LOGGER.warning("No.%s 差分下载失败：%s", entry.id, error)
    LOGGER.info("差分下载完成：%s 个，失败 %s", len(entries) - failed, failed)
    return entries


def _load_snapshot(paths: Paths) -> list[dict[str, object]]:
    with paths.frozen_toml.open("rb") as handle:
        return tomllib.load(handle)["entries"]


def _match_nos(snapshot: list[dict[str, object]], title: str, artist: str) -> tuple[list[int], list[int]]:
    """返回 (确定编号, 候选编号)；候选多于一个且艺术家不够接近时留人工。"""
    index: dict[str, list[dict[str, object]]] = {}
    for item in snapshot:
        for key in _title_variants(str(item["title"])):
            index.setdefault(key, []).append(item)
    candidates: dict[int, dict[str, object]] = {}
    for key in _title_variants(title):
        for item in index.get(key, []):
            candidates[int(str(item["no"]))] = item
    if not candidates:
        return [], []
    if len(candidates) == 1:
        return [next(iter(candidates))], []
    scored = sorted(
        (
            (SequenceMatcher(None, _norm_title(artist), _norm_title(str(item["name"]))).ratio(), no)
            for no, item in candidates.items()
        ),
        reverse=True,
    )
    if scored[0][0] >= ARTIST_SIMILARITY and (len(scored) == 1 or scored[0][0] > scored[1][0]):
        return [scored[0][1]], []
    return [], sorted(candidates)


def _is_suspect(snapshot: list[dict[str, object]], title: str, artist: str) -> bool:
    """标题或艺术家与 BOF22 作品足够接近时，才进人工清单。"""
    title_key = _norm_title(title)
    artist_key = _norm_title(artist)
    for item in snapshot:
        if SequenceMatcher(None, title_key, _norm_title(str(item["title"]))).ratio() >= SUSPECT_TITLE_SIMILARITY:
            return True
        if (
            artist_key
            and SequenceMatcher(None, artist_key, _norm_title(str(item["name"]))).ratio() >= SUSPECT_ARTIST_SIMILARITY
        ):
            return True
    return False


def match_entries(paths: Paths, snapshot: Snapshot, entries: list[SabunEntry]) -> list[SabunEntry]:
    data = _load_snapshot(paths)
    raw_dir = paths.staging / RAW_DIRNAME
    manual: list[str] = []
    (paths.staging / MANUAL_FILENAME).unlink(missing_ok=True)
    for entry in entries:
        zip_path = raw_dir / f"{entry.id}.zip"
        if not zip_path.is_file():
            entry.warnings.append("原始包缺失")
            continue
        confirmed: set[int] = set()
        ambiguous: set[int] = set()
        with zipfile.ZipFile(zip_path) as archive:
            entry.charts = [name for name in archive.namelist() if name.lower().endswith(CHART_SUFFIXES)]
            entry.media = [name for name in archive.namelist() if name.lower().endswith(MEDIA_SUFFIXES)]
            for name in entry.charts:
                with tempfile.NamedTemporaryFile(suffix=Path(name).suffix, delete=False) as handle:
                    handle.write(archive.read(name))
                    temporary = Path(handle.name)
                try:
                    info = parse_bms_file(temporary)
                except Exception:  # noqa: BLE001 - 单个谱面解析失败不阻塞整包
                    entry.warnings.append(f"谱面解析失败：{name}")
                    continue
                finally:
                    temporary.unlink(missing_ok=True)
                nos, candidates = _match_nos(data, info.title, info.artist)
                confirmed.update(nos)
                ambiguous.update(candidates)
        if confirmed:
            entry.matched_nos = sorted(confirmed)
        elif ambiguous:
            entry.matched_nos = sorted(ambiguous)
            entry.warnings.append(f"标题匹配歧义，候选 {sorted(ambiguous)}，已按候选收；人工复核")
        else:
            entry.warnings.append("未匹配到 BOF22 作品")
            if _is_suspect(data, entry.title, entry.artist):
                manual.append(f"- `{entry.id}` {entry.title} / {entry.artist}（上传者 {entry.uploader}，{entry.date}）")
    if manual:
        (paths.staging / MANUAL_FILENAME).write_text(
            "# SABUN 未匹配清单\n\n以下条目未能自动对应作品编号，需人工确认后写入 `sabun-overrides.json`。\n\n"
            + "\n".join(manual)
            + "\n",
            encoding="utf-8",
        )
    return entries


def _safe_name(value: str) -> str:
    return re.sub(r'[\\/:*?"<>|]', "_", value).strip() or "sabun"


def _unique_path(path: Path, taken: set[Path]) -> Path:
    candidate = path
    counter = 2
    while candidate in taken or candidate.exists():
        candidate = path.with_name(f"{path.stem}_{counter}{path.suffix}")
        counter += 1
    return candidate


@dataclass
class _BuildTarget:
    root: Path
    taken: set[Path] = field(default_factory=set)


def _copy_payload(
    archive: zipfile.ZipFile,
    names: list[str],
    target: _BuildTarget,
    entry: SabunEntry,
    dry_run: bool,
) -> None:
    """差分文件统一展平到作品根目录：谱面加前缀，媒体保留原名。"""
    for name in names:
        data = archive.read(name)
        relative = Path(name)
        if relative.suffix.lower() in CHART_SUFFIXES:
            destination = target.root / f"[Stella {entry.id}] {_safe_name(relative.name)}"
            destination = _unique_path(destination, target.taken)
            target.taken.add(destination)
        else:
            destination = target.root / relative.name
            if destination.exists():
                if destination.read_bytes() == data:
                    continue
                entry.warnings.append(f"覆盖同名文件：{relative.name}")
        if dry_run:
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)


def build_tree(paths: Paths, entries: list[SabunEntry], dry_run: bool = False) -> Path:
    """把差分整理成作品目录结构：纯谱面进根目录，自带资源保留子目录。"""
    build_root = paths.staging / BUILD_DIRNAME
    if build_root.exists() and not dry_run:
        shutil.rmtree(build_root, ignore_errors=True)
    if not dry_run:
        build_root.mkdir(parents=True, exist_ok=True)
    raw_dir = paths.staging / RAW_DIRNAME
    targets: dict[Path, _BuildTarget] = {}
    for entry in entries:
        zip_path = raw_dir / f"{entry.id}.zip"
        if not entry.matched_nos or not zip_path.is_file():
            continue
        with zipfile.ZipFile(zip_path) as archive:
            names = [name for name in archive.namelist() if not name.endswith("/")]
            for no in entry.matched_nos:
                work_dir = find_work_dir(paths.event_dir, no)
                if work_dir is None:
                    entry.warnings.append(f"No.{no} 作品目录不存在")
                    continue
                target_root = build_root / work_dir.name
                target = targets.setdefault(target_root, _BuildTarget(target_root))
                _copy_payload(archive, names, target, entry, dry_run)
    return build_root


def save_plan(paths: Paths, entries: list[SabunEntry], build_root: Path) -> None:
    data = {
        "build_root": str(build_root),
        "entries": [entry.to_dict() for entry in entries],
    }
    (paths.staging / PLAN_FILENAME).write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def load_plan(paths: Paths) -> dict[str, object]:
    path = paths.staging / PLAN_FILENAME
    if not path.is_file():
        msg = f"缺少 SABUN 计划 {path}：先运行 bofgen sabun 生成"
        raise FileNotFoundError(msg)
    return json.loads(path.read_text(encoding="utf-8"))

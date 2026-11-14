"""下载模块：按取件决策把原始包取到暂存目录。

支持自动下载的来源：Google Drive（gdown）、Dropbox、MediaFire、自建直连。
OneDrive、MEGA、百度、蓝奏等需要浏览器会话的来源进入手动队列，由
agent-browser 或人工处理。

落盘约定：文件放到 `raw/<no> <slug>.<ext>`；扩展名按文件魔数纠正，保证
`bms-resource-scripts` 的解压分发（按后缀）正确。下载中的临时文件放在
`cache/dl/` 下。
"""

from __future__ import annotations

import errno
import json
import logging
import re
import shutil
import subprocess
import threading
from collections.abc import Callable, Iterable
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlencode

import gdown
import requests

from .config import resolve_executable
from .paths import Paths
from .select import Candidate
from .snapshot import Snapshot, Work
from .state import write_json_atomic, write_text_atomic
from .verify import find_work_dir

LOGGER = logging.getLogger("bofgen.download")

BROWSER_KINDS = {"onedrive", "mega", "baidu", "lanzou"}

# 文件名 slug 的最小可读长度，过短时回退到 URL 文件名或 pack 序号
MIN_SLUG_LENGTH = 3
# 报告首部行数：标题与空行
REPORT_HEADER_LINES = 2
AUTO_KINDS = {"gdrive_file", "dropbox_file", "dropbox_folder", "mediafire", "direct"}
DEFAULT_SEVEN_ZIP = "7z"
ARCHIVE_LIST_TIMEOUT = 120
INVALID_RAW_DIRNAME = "invalid-raw"
HTTP_NOT_FOUND = 404
HTTP_TOO_MANY_REQUESTS = 429
HTTP_SERVER_ERROR = 500
HTTP_AUTH_STATUSES = {401, 403}
RETRYABLE_ERROR_KINDS = {"network", "truncated"}
ERROR_KINDS = {
    "quota",
    "rate_limit",
    "auth",
    "html",
    "truncated",
    "network",
    "not_found",
    "disk",
    "browser",
    "unknown",
}

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36"),
    "Accept-Language": "ja,en;q=0.8,zh-CN;q=0.6",
}

MEDIAFIRE_DIRECT_RE = re.compile(r"https://download[^\s\"'<>]+\.mediafire\.com/[^\s\"'<>]+")

MAGIC_EXTENSIONS: list[tuple[bytes, str]] = [
    (b"PK\x03\x04", ".zip"),
    (b"PK\x05\x06", ".zip"),
    (b"7z\xbc\xaf\x27\x1c", ".7z"),
    (b"Rar!\x1a\x07", ".rar"),
]

_thread_local = threading.local()
_download_lock = threading.Lock()


def _session() -> requests.Session:
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = requests.Session()
        session.headers.update(HEADERS)
        _thread_local.session = session
    return session


@dataclass
class DownloadOutcome:
    url: str
    path: Path | None = None
    size: int = 0
    error: str = ""
    substituted_for: str = ""
    kind: str = ""

    @property
    def ok(self) -> bool:
        return self.path is not None and self.size > 0


@dataclass
class WorkDownload:
    no: int
    outcomes: list[DownloadOutcome] = field(default_factory=list)
    browser_urls: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    error_kinds: list[str] = field(default_factory=list)

    @property
    def files(self) -> list[Path]:
        return [outcome.path for outcome in self.outcomes if outcome.ok and outcome.path is not None]

    @property
    def status(self) -> str:
        if self.browser_urls:
            return "browser"
        if self.errors:
            return "failed"
        return "done"


def slugify(text: str, fallback: str = "pack") -> str:
    cleaned = re.sub(r"[\\/:*?\"<>|\r\n\t]+", "_", text).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    cleaned = cleaned.strip(" ._-")
    return cleaned[:60] or fallback


def error_kind(exc: BaseException) -> str:
    """把下载异常归入稳定的错误类型，供 retry-failed 选择重试集合。"""
    text = f"{type(exc).__name__}: {exc}".lower()
    if isinstance(exc, requests.exceptions.HTTPError):
        response = getattr(exc, "response", None)
        status = response.status_code if response is not None else 0
        if status == HTTP_NOT_FOUND:
            return "not_found"
        if status == HTTP_TOO_MANY_REQUESTS:
            return "rate_limit"
        if status in HTTP_AUTH_STATUSES:
            return "auth"
        if status >= HTTP_SERVER_ERROR:
            return "network"
    if isinstance(
        exc,
        (requests.exceptions.Timeout, requests.exceptions.ConnectionError, requests.exceptions.ChunkedEncodingError),
    ):
        return "network"
    if isinstance(exc, OSError) and getattr(exc, "errno", None) == errno.ENOSPC:
        return "disk"
    if "html" in text:
        return "html"
    if "quota" in text or "配额" in text or "transfer quota" in text or "too many downloads" in text:
        return "quota"
    if "429" in text or "rate limit" in text or "too many requests" in text:
        return "rate_limit"
    if "401" in text or "403" in text or "unauthorized" in text or "forbidden" in text or "认证" in text:
        return "auth"
    if "404" in text or "not found" in text:
        return "not_found"
    if "缺少结束记录" in text or "列表校验失败" in text or "下载不完整" in text or "truncated" in text:
        return "truncated"
    if "timeout" in text or "timed out" in text or "connection" in text or "ssl" in text or "eof" in text:
        return "network"
    return "unknown"


def _slug_from_url(url: str) -> str:
    base = url.split("?", maxsplit=1)[0].rstrip("/").rsplit("/", 1)[-1]
    if base in ("", "view", "file", "uc", "folders"):
        return ""
    return slugify(base)


def _known_extension(candidate: Candidate) -> str:
    text = f"{candidate.label} {candidate.url}".lower()
    for extension in (".7z", ".rar", ".zip", ".mp4", ".bms", ".bmson", ".wav", ".flac", ".ogg"):
        if extension in text:
            return extension
    return ""


HTML_MAGIC = (b"<!DOCTYPE", b"<!doctype", b"<html", b"<HTML", b"<!DOCTYPE html")


def _is_html(path: Path) -> bool:
    with path.open("rb") as handle:
        head = handle.read(256).lstrip()
    return head.startswith(HTML_MAGIC)


def _has_zip_eocd(path: Path) -> bool:
    """zip 的 EOCD（PK\\x05\\x06）位于尾部 64KB 窗口内；缺失即下载流截断。"""
    size = path.stat().st_size
    window = min(size, 65557)
    with path.open("rb") as handle:
        handle.seek(size - window)
        return b"PK\x05\x06" in handle.read(window)


def _sniff_extension(path: Path) -> str | None:
    with path.open("rb") as handle:
        head = handle.read(8)
    for magic, extension in MAGIC_EXTENSIONS:
        if head.startswith(magic):
            return extension
    if head.startswith(b"BMSON") or head.lstrip()[:1] == b"{":
        return ".bmson"
    return None


def _dest_base(paths: Paths, work: Work, candidate: Candidate, index: int) -> Path:
    slug = slugify(candidate.label) if candidate.label.strip() else ""
    if len(slug) < MIN_SLUG_LENGTH or slug == "pack":
        slug = _slug_from_url(candidate.url) or slug or f"pack{index}"
    return paths.raw_dir / f"{work.no} {slug}"


def _finalize(paths: Paths, work: Work, candidate: Candidate, index: int, tmp_path: Path) -> Path:
    base = _dest_base(paths, work, candidate, index)
    guessed = _known_extension(candidate)
    sniffed = _sniff_extension(tmp_path)
    if sniffed is not None:
        extension = sniffed
    elif guessed:
        extension = guessed
    elif tmp_path.suffix and tmp_path.suffix not in {".part", ".bin"}:
        extension = tmp_path.suffix
    else:
        extension = ".zip"
    dest = base.with_suffix(extension)
    counter = 2
    while dest.exists() and dest.stat().st_size > 0 and dest != tmp_path:
        dest = base.with_name(base.name + f"_{counter}").with_suffix(extension)
        counter += 1
    tmp_path.replace(dest)
    return dest


GDRIVE_CONFIRM_RE: re.Pattern[str] = re.compile("https://drive\\.usercontent\\.google\\.com/download\\?[^\"'<>\\\\]+")
GDRIVE_FORM_RE: re.Pattern[str] = re.compile(r'<form[^>]+action="([^"]+)"[^>]*>(.*?)</form>', re.DOTALL | re.IGNORECASE)
GDRIVE_INPUT_RE: re.Pattern[str] = re.compile(r'<input[^>]+name="([^"]+)"[^>]*value="([^"]*)"', re.IGNORECASE)


def _extract_gdrive_form(html: str) -> str | None:
    """从“病毒扫描警告”页的表单构造确认下载链接。"""
    form = GDRIVE_FORM_RE.search(html)
    if form is None:
        return None
    action, body = form.group(1), form.group(2)
    params = dict(GDRIVE_INPUT_RE.findall(body))
    if not params:
        return None
    return action + "?" + urlencode(params)


def _extract_gdrive_confirm(html: str) -> str | None:
    matches: list[str] = list(GDRIVE_CONFIRM_RE.findall(html))
    candidates = [match.replace("&amp;", "&") for match in matches]
    for url in candidates:
        if "confirm=t" in url:
            return url
    return str(candidates[0]) if candidates else None


def _download_gdrive(candidate: Candidate, tmp_path: Path) -> None:
    # 不做断点续传：作者会原地更新同链接内容，续传旧 tmp 会拿到过期或混合字节
    result = gdown.download(candidate.url, output=str(tmp_path), quiet=True, resume=False)
    if result is None or not tmp_path.is_file():
        msg = "gdown 未产出文件"
        raise RuntimeError(msg)
    if _is_html(tmp_path):
        html = tmp_path.read_text(encoding="utf-8", errors="ignore")
        confirm = _extract_gdrive_confirm(html) or _extract_gdrive_form(html)
        if confirm is None:
            msg = "GDrive 返回 HTML 页面且未找到确认链接"
            raise RuntimeError(msg)
        LOGGER.info("GDrive 病毒扫描确认页，改用确认链接下载")
        tmp_path.unlink()
        _download_url(confirm, tmp_path)


def _normalize_dropbox(url: str) -> str:
    if "dl=" in url:
        return re.sub(r"dl=\d", "dl=1", url)
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}dl=1"


def _mediafire_direct_url(candidate: Candidate) -> str:
    response = _session().get(candidate.url, timeout=(15, 60), headers=HEADERS)
    response.raise_for_status()
    match = MEDIAFIRE_DIRECT_RE.search(response.text)
    if not match:
        msg = "未能从 MediaFire 页面解析出直链"
        raise RuntimeError(msg)
    return match.group(0)


def _resolve_http_url(candidate: Candidate) -> str:
    if candidate.kind in {"dropbox_file", "dropbox_folder"}:
        return _normalize_dropbox(candidate.url)
    if candidate.kind == "mediafire":
        return _mediafire_direct_url(candidate)
    return candidate.url


def _download_http(candidate: Candidate, tmp_path: Path) -> None:
    _download_url(_resolve_http_url(candidate), tmp_path)


def _download_url(url: str, tmp_path: Path) -> None:
    """整段重下，不做断点续传：跨会话复用 tmp 会拿到过期或混合字节。"""
    with _session().get(url, stream=True, timeout=(15, 600), headers=HEADERS) as response:
        response.raise_for_status()
        length = response.headers.get("Content-Length")
        expected_total = int(length) if length is not None else None
        written = 0
        with tmp_path.open("wb") as handle:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                if not chunk:
                    continue
                handle.write(chunk)
                written += len(chunk)
        if expected_total is not None and written != expected_total:
            msg = f"下载不完整：{written}/{expected_total} 字节"
            raise RuntimeError(msg)


def download_candidate(paths: Paths, work: Work, candidate: Candidate, index: int, retries: int = 3) -> DownloadOutcome:
    outcome = DownloadOutcome(url=candidate.url)
    if candidate.kind not in AUTO_KINDS:
        outcome.error = f"需要浏览器或人工处理（{candidate.kind}）"
        outcome.kind = "browser"
        return outcome
    tmp_path = paths.cache_dir / "dl" / f"{work.no}-{index}.part"
    tmp_path.parent.mkdir(parents=True, exist_ok=True)
    last_error = ""
    last_kind = "unknown"
    retryable = (
        requests.exceptions.ChunkedEncodingError,
        requests.exceptions.ConnectionError,
        requests.exceptions.Timeout,
    )
    for attempt in range(1, retries + 1):
        try:
            if candidate.kind == "gdrive_file":
                try:
                    _download_gdrive(candidate, tmp_path)
                except Exception as exc:  # noqa: BLE001 - gdown 失败时回退到直连
                    LOGGER.warning("gdown 失败（%s），改用直连：%s", exc, candidate.url)
                    if tmp_path.exists():
                        tmp_path.unlink()
                    _download_url(candidate.url, tmp_path)
            else:
                _download_http(candidate, tmp_path)
            check_download_output(paths, tmp_path)
            outcome.path = _finalize(paths, work, candidate, index, tmp_path)
            outcome.size = outcome.path.stat().st_size
        except Exception as exc:  # noqa: BLE001 - 统一重试后记录
            last_error = f"{type(exc).__name__}: {exc}"
            last_kind = error_kind(exc)
            LOGGER.warning("No.%s 下载失败（第 %s 次）：%s（%s）", work.no, attempt, candidate.url, last_error)
            if tmp_path.exists() and not isinstance(exc, retryable):
                tmp_path.unlink()
        else:
            LOGGER.info("No.%s 下载完成：%s（%.1f MB）", work.no, outcome.path.name, outcome.size / 1048576)
            return outcome
    outcome.error = last_error
    outcome.kind = last_kind
    return outcome


def check_download_output(paths: Paths, tmp_path: Path) -> None:
    """校验下载产物非空、非 HTML；zip 查尾部，7z/rar 用 7z l 校验结构。"""
    if not tmp_path.is_file() or tmp_path.stat().st_size == 0:
        msg = "产出文件为空"
        raise RuntimeError(msg)
    if _is_html(tmp_path):
        msg = "产出文件是 HTML 页面（下载被拦截或配额受限）"
        raise RuntimeError(msg)
    kind = _sniff_extension(tmp_path)
    if kind == ".zip" and not _has_zip_eocd(tmp_path):
        msg = "产出 zip 缺少结束记录（下载流截断），需重新下载"
        raise RuntimeError(msg)
    if kind in {".7z", ".rar"}:
        seven_zip = resolve_executable(paths.tools.seven_zip, DEFAULT_SEVEN_ZIP)
        try:
            result = subprocess.run(
                [seven_zip, "l", "-slt", str(tmp_path)],
                capture_output=True,
                text=True,
                timeout=ARCHIVE_LIST_TIMEOUT,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            msg = f"{kind} 列表校验失败：{exc}"
            raise RuntimeError(msg) from exc
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()[:300]
            msg = f"{kind} 列表校验失败（退出码 {result.returncode}）：{detail}"
            raise RuntimeError(msg)


def load_state(paths: Paths) -> dict[str, object]:
    if paths.downloads_json.is_file():
        return dict(json.loads(paths.downloads_json.read_text(encoding="utf-8")))
    return {}


def failed_works_by_kind(state: dict[str, object]) -> dict[int, list[str]]:
    """下载状态里的失败作品与错误类型；旧状态无类型时记 unknown。"""
    works_raw = state.get("works", {})
    works = works_raw if isinstance(works_raw, dict) else {}
    result: dict[int, list[str]] = {}
    for no_text, info in works.items():
        if not isinstance(info, dict) or info.get("status") != "failed":
            continue
        try:
            no = int(no_text)
        except (TypeError, ValueError):
            continue
        raw_kinds = info.get("error_kinds", [])
        kinds = [str(kind) for kind in raw_kinds] if isinstance(raw_kinds, list) else []
        result[no] = kinds or ["unknown"]
    return result


def save_state(paths: Paths, state: dict[str, object]) -> None:
    write_json_atomic(paths.downloads_json, state)


def _validate_existing(paths: Paths, path: Path) -> bool:
    """存量 raw 也过同一套完整性检查；坏包移出 raw，避免被当成已完成。"""
    try:
        check_download_output(paths, path)
    except Exception as exc:  # noqa: BLE001 - 坏包统一移走，逐文件记录
        LOGGER.warning("已有原始包校验失败，移入 %s：%s（%s）", INVALID_RAW_DIRNAME, path.name, exc)
        target = paths.cache_dir / INVALID_RAW_DIRNAME / path.name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.unlink(missing_ok=True)
        shutil.move(str(path), str(target))
        return False
    return True


def _existing_files(paths: Paths, work: Work) -> list[Path]:
    return sorted(
        path
        for path in paths.raw_dir.glob(f"{work.no} *")
        if path.is_file() and path.stat().st_size > 0 and _validate_existing(paths, path)
    )


def download_selections(
    paths: Paths,
    tasks: Iterable[tuple[Work, list[Candidate], list[Candidate]]],
    workers: int = 4,
    per_host: int = 2,
    gdrive_host: int = 3,
    force: bool = False,
    on_progress: Callable[[dict[int, WorkDownload]], None] | None = None,
) -> dict[int, WorkDownload]:
    """tasks 为 (作品, 选定候选, 备用候选) 序列；返回逐作品结果。"""
    paths.ensure()
    results: dict[int, WorkDownload] = {}
    lock = threading.Lock()
    host_semaphores = {
        "gdrive_file": threading.Semaphore(gdrive_host),
        "other": threading.Semaphore(per_host),
    }

    def semaphore_for(candidate: Candidate) -> threading.Semaphore:
        return host_semaphores["gdrive_file"] if candidate.kind == "gdrive_file" else host_semaphores["other"]

    def run_work(work: Work, picks: list[Candidate], fallbacks: list[Candidate]) -> WorkDownload:
        record = WorkDownload(no=work.no)
        downloaded_urls: set[str] = set()
        if not force:
            processed_dir = find_work_dir(paths.event_dir, work.no)
            if processed_dir is not None and not processed_dir.name.strip().isdigit():
                record.outcomes.append(DownloadOutcome(url="(processed)", path=processed_dir, size=0))
                return record
            existing = _existing_files(paths, work)
            if existing and len(existing) >= len(picks):
                record.outcomes = [
                    DownloadOutcome(url="(existing)", path=path, size=path.stat().st_size) for path in existing
                ]
                return record
        for index, candidate in enumerate(picks):
            if candidate.kind in BROWSER_KINDS:
                record.browser_urls.append(candidate.url)
                continue
            with semaphore_for(candidate):
                outcome = download_candidate(paths, work, candidate, index)
            if outcome.ok:
                downloaded_urls.add(candidate.url)
                record.outcomes.append(outcome)
                continue
            # 首选失败：按备用顺序取一个未用过的替代
            substitute = next(
                (
                    fallback
                    for fallback in fallbacks
                    if fallback.url not in downloaded_urls and fallback.kind in AUTO_KINDS
                ),
                None,
            )
            if substitute is None:
                record.errors.append(f"取件 {candidate.label or candidate.url} 失败：{outcome.error}")
                record.error_kinds.append(outcome.kind or "unknown")
                continue
            with semaphore_for(substitute):
                fallback_outcome = download_candidate(paths, work, substitute, 100 + index)
            if fallback_outcome.ok:
                fallback_outcome.substituted_for = candidate.url
                downloaded_urls.add(substitute.url)
                record.outcomes.append(fallback_outcome)
                LOGGER.warning("No.%s 使用备用链接：%s", work.no, substitute.label or substitute.url)
            else:
                record.errors.append(
                    f"取件 {candidate.label or candidate.url} 及其备用 {substitute.url} 均失败："
                    f"{fallback_outcome.error}"
                )
                record.error_kinds.append(fallback_outcome.kind or "unknown")
        for candidate in picks:
            if candidate.kind in BROWSER_KINDS and candidate.url not in record.browser_urls:
                record.browser_urls.append(candidate.url)
        return record

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures: dict[Future[WorkDownload], Work] = {}
        for work, picks, fallbacks in tasks:
            futures[executor.submit(run_work, work, picks, fallbacks)] = work
        for future in as_completed(futures):
            work = futures[future]
            try:
                record = future.result()
            except Exception as exc:  # noqa: BLE001 - 保证逐作品隔离
                record = WorkDownload(no=work.no, errors=[f"{type(exc).__name__}: {exc}"])
                record.error_kinds.append(error_kind(exc))
            with lock:
                results[work.no] = record
                if on_progress is not None:
                    on_progress(dict(results))
    return results


def write_reports(paths: Paths, results: dict[int, WorkDownload], snapshot: Snapshot) -> None:
    works = {work.no: work for work in snapshot.revealed}
    failed_lines = ["# 下载与处理失败清单", ""]
    manual_lines = ["# 需浏览器或人工下载清单", ""]
    for no in sorted(results):
        record = results[no]
        work = works.get(no)
        title = work.title if work else ""
        if record.browser_urls:
            manual_lines.append(f"## No.{no} {title}")
            manual_lines.extend(f"- {url}" for url in record.browser_urls)
            manual_lines.append("")
        failed_lines.extend(
            f"- No.{no} {title}：首选链接失败，已用备用 {outcome.path.name if outcome.path else ''}"
            for outcome in record.outcomes
            if outcome.substituted_for
        )
        if record.errors:
            failed_lines.append(f"## No.{no} {title}")
            failed_lines.extend(f"- {error}" for error in record.errors)
            failed_lines.append("")
    if len(failed_lines) == REPORT_HEADER_LINES:
        failed_lines.append("无。")
    if len(manual_lines) == REPORT_HEADER_LINES:
        manual_lines.append("无。")
    write_text_atomic(paths.failed_md, "\n".join(failed_lines) + "\n")
    write_text_atomic(paths.staging / "manual.md", "\n".join(manual_lines) + "\n")


def write_reports_from_state(paths: Paths, snapshot: Snapshot) -> None:
    """从下载状态文件汇总失败与手动清单（避免部分运行覆盖完整报告）。"""
    state = load_state(paths)
    works_state_raw = state.get("works", {})
    works_state = works_state_raw if isinstance(works_state_raw, dict) else {}
    works = {work.no: work for work in snapshot.revealed}
    failed_lines = ["# 下载失败清单", ""]
    manual_lines = ["# 需浏览器或人工下载清单", ""]
    any_failed = False
    any_manual = False
    for no in sorted(works):
        info = works_state.get(str(no))
        if not isinstance(info, dict):
            continue
        title = works[no].title
        browser = info.get("browser") or []
        errors = info.get("errors") or []
        if browser:
            any_manual = True
            manual_lines.append(f"## No.{no} {title}")
            manual_lines.extend(f"- {url}" for url in browser)
            manual_lines.append("")
        if errors:
            any_failed = True
            failed_lines.append(f"## No.{no} {title}")
            failed_lines.extend(f"- {error}" for error in errors)
            failed_lines.append("")
    if not any_failed:
        failed_lines.append("无。")
    if not any_manual:
        manual_lines.append("无。")
    write_text_atomic(paths.failed_md, "\n".join(failed_lines) + "\n")
    write_text_atomic(paths.staging / "manual.md", "\n".join(manual_lines) + "\n")


def summarize(results: dict[int, WorkDownload]) -> str:
    done = sum(1 for record in results.values() if record.status == "done")
    browser = sum(1 for record in results.values() if record.status == "browser")
    failed = sum(1 for record in results.values() if record.status == "failed")
    files = sum(len(record.files) for record in results.values())
    total = sum(size for record in results.values() for size in [sum(o.size for o in record.outcomes if o.ok)])
    return f"完成 {done}，待浏览器 {browser}，失败 {failed}；文件 {files} 个，共 {total / 1073741824:.2f} GiB"

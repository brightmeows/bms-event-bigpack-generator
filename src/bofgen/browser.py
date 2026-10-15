"""浏览器兜底下载：用 agent-browser 处理 OneDrive、MEGA、百度、蓝奏等来源。

流程：打开链接、等待页面、按候选控件文本点击下载、轮询下载目录直到文件完成。
下载文件先落到 `cache/browser-dl/`，再由调用方按常规命名规则移入 `raw/`。
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

LOGGER = logging.getLogger("bofgen.browser")

PART_SUFFIXES = (".crdownload", ".part", ".download")

DEFAULT_AGENT_BROWSER = "agent-browser"

CLICK_CANDIDATES: list[list[str]] = [
    ["find", "role", "button", "click", "--name", "Download"],
    ["find", "text", "Download this file to your device", "click"],
    ["find", "text", "Download", "click"],
    ["find", "role", "button", "click", "--name", "ダウンロード"],
    ["find", "text", "ダウンロード", "click"],
    ["find", "text", "下载", "click"],
    ["find", "text", "普通下载", "click"],
]


def _run(
    args: list[str], session: str, download_dir: Path, executable: str, timeout: int = 300
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["AGENT_BROWSER_SESSION"] = session
    env["AGENT_BROWSER_DOWNLOAD_PATH"] = str(download_dir)
    return subprocess.run(
        [executable, "--session", session, *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        check=False,
    )


def _wait_for_download(download_dir: Path, before: set[Path], timeout: int = 1800) -> Path | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        current = {path for path in download_dir.iterdir() if path.is_file()}
        new_files = current - before
        finished = [path for path in new_files if not path.name.endswith(PART_SUFFIXES)]
        if finished:
            return max(finished, key=lambda path: path.stat().st_size)
        partials = [path for path in new_files if path.name.endswith(PART_SUFFIXES)]
        if partials:
            time.sleep(5)
            continue
        time.sleep(3)
    return None


def reset_session(session: str, download_dir: Path, executable: str) -> None:
    """关闭旧会话，确保下载目录参数在浏览器启动时生效。"""
    _run(["close"], session, download_dir, executable, timeout=60)
    time.sleep(3)


def fetch_via_browser(
    url: str, download_dir: Path, session: str, executable: str, page_timeout: int = 240
) -> Path | None:
    """打开链接并尝试触发下载；成功返回下载到的文件。"""
    download_dir.mkdir(parents=True, exist_ok=True)
    before = {path for path in download_dir.iterdir() if path.is_file()}
    opened = _run(["open", url], session, download_dir, executable, timeout=page_timeout)
    if opened.returncode != 0:
        time.sleep(3)
        opened = _run(["open", url], session, download_dir, executable, timeout=page_timeout)
    if opened.returncode != 0:
        LOGGER.warning("打开失败：%s（%s）", url, (opened.stderr or opened.stdout).strip()[:300])
        return None
    _run(["wait", "--load", "load"], session, download_dir, executable, timeout=120)
    for _ in range(12):
        snapshot = _run(["snapshot", "-i", "-c"], session, download_dir, executable, timeout=120)
        if snapshot.returncode == 0 and re.search(
            r'"(Download|ダウンロード|下载)', snapshot.stdout, flags=re.IGNORECASE
        ):
            break
        time.sleep(5)
    for candidate in CLICK_CANDIDATES:
        result = _run(candidate, session, download_dir, executable, timeout=120)
        if result.returncode != 0:
            continue
        LOGGER.info("已点击下载控件：%s", " ".join(candidate))
        found = _wait_for_download(download_dir, before)
        if found is not None:
            return found
        before = {path for path in download_dir.iterdir() if path.is_file()}
    final = _run(["snapshot", "-i", "-c"], session, download_dir, executable, timeout=120)
    LOGGER.warning("未找到下载控件；页面快照：%s", (final.stdout or final.stderr).strip()[:400])
    return None


def move_download(source: Path, target: Path) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        target.unlink()
    shutil.move(str(source), str(target))
    return target


def download_name(url: str, work_no: int, index: int, suggested: str = "") -> str:
    """从下载文件名或 URL 生成 `<no> <slug>` 的基础名。"""
    name = suggested or url.rstrip("/").rsplit("/", 1)[-1]
    stem = re.sub(r"\.(zip|7z|rar|mp4|bms|bmson|wav|flac|ogg)$", "", name, flags=re.IGNORECASE)
    stem = re.sub(r"[\\/:*?\"<>|\r\n\t]+", "_", stem).strip() or f"pack{index}"
    return f"{work_no} {stem[:60]}"

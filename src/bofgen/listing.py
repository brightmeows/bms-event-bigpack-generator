"""文件夹候选的展开（当前支持 Google Drive）。"""

from __future__ import annotations

import gdown


def list_gdrive_folder(url: str) -> list[tuple[str, str]]:
    """列举公开 GDrive 文件夹内容，返回 (文件名, 文件直链)。不下载内容。"""
    items = gdown.download_folder(url=url, skip_download=True, quiet=True)
    result: list[tuple[str, str]] = []
    for item in items:
        file_id = getattr(item, "id", None)
        name = getattr(item, "path", None) or getattr(item, "local_path", None) or str(item)
        if not file_id:
            continue
        result.append((str(name), f"https://drive.google.com/uc?id={file_id}"))
    return result

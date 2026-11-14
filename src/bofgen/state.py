"""状态文件原子写：先写同目录临时文件，再 os.replace 换入。"""

from __future__ import annotations

import json
from pathlib import Path


def write_text_atomic(path: Path, text: str) -> None:
    """整文件替换；写到一半被杀时旧文件仍完整。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def write_json_atomic(path: Path, payload: object) -> None:
    write_text_atomic(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")

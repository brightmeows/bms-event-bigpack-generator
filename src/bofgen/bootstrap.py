"""把 bms-resource-scripts 注入 import 路径。

生成器复用该仓库的解压、命名与 HQ 转换函数；它以顶层模块形式组织
（`bms`、`fs`、`media`、`options`），因此按目录注入 `sys.path` 即可导入，
无需打包安装。
"""

from __future__ import annotations

import sys
from pathlib import Path


def ensure_scripts_importable(scripts_dir: Path) -> None:
    if not (scripts_dir / "bms" / "__init__.py").is_file():
        raise RuntimeError(f"找不到 bms-resource-scripts 仓库: {scripts_dir}")
    scripts_path = str(scripts_dir)
    if scripts_path not in sys.path:
        sys.path.insert(0, scripts_path)

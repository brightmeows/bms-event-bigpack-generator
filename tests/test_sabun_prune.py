"""prune_delivered 的增量剪枝行为：与已交付一致的剔除，变更与新增保留。"""

import zlib
from pathlib import Path

from bofgen.sabun import prune_delivered


def _manifest_entry(crc: str, size: int) -> dict[str, object]:
    return {"crc": crc, "size": size}


def test_prune_removes_identical_keeps_changed_and_new(tmp_path: Path) -> None:
    build = tmp_path / "sabun-build"
    work = build / "10. Test [tester]"
    work.mkdir(parents=True)
    (work / "same.bms").write_bytes(b"delivered-content")
    (work / "changed.bms").write_bytes(b"new-content")
    fresh = build / "20. Fresh [other]"
    fresh.mkdir()
    (fresh / "new.bms").write_bytes(b"brand-new")

    manifest = {
        "BOF22-20261029-4-APPEND-SABUN-001-475.7z": {
            "BOF22-20261029-4-APPEND-SABUN-001-475.7z": _manifest_entry("00000000", 0),
            "10. Test [tester]/same.bms": _manifest_entry(
                f"{zlib.crc32(b'delivered-content') & 0xFFFFFFFF:08X}",
                len(b"delivered-content"),
            ),
            "10. Test [tester]/changed.bms": _manifest_entry("AAAAAAAA", 11),
            "30. Gone [old]/old.bms": _manifest_entry("BBBBBBBB", 3),
        }
    }

    pruned = prune_delivered(build, manifest)
    assert pruned == 1
    assert (work / "same.bms").exists() is False
    assert (work / "changed.bms").read_bytes() == b"new-content"
    assert (fresh / "new.bms").read_bytes() == b"brand-new"
    assert fresh.is_dir() and work.is_dir()


def test_prune_ignores_non_sabun_archives(tmp_path: Path) -> None:
    build = tmp_path / "sabun-build"
    build.mkdir()
    (build / "keep.bms").write_bytes(b"whatever")
    manifest = {
        "BOF22-20261029-3-UPDATE-001-475.7z": {
            "keep.bms": _manifest_entry("AAAAAAAA", 8),
        }
    }
    assert prune_delivered(build, manifest) == 0
    assert (build / "keep.bms").exists()

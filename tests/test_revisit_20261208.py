"""20261208 回头修回归：解包翻倍、内容证据门、子集附件词表、交付日基准、撤包门禁、状态合并。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bofgen import delta as delta_module
from bofgen.cli import _merged_download_state
from bofgen.config import Tools
from bofgen.download import WorkDownload
from bofgen.pack import WorkEntry, archive_ranges
from bofgen.paths import Paths
from bofgen.process import _check_revision_content, _dedupe_archives
from bofgen.select import Candidate, SelectionTable
from bofgen.snapshot import Snapshot, Work
from bofgen.update import delivered_baseline_snapshot


def _paths(tmp_path: Path) -> Paths:
    return Paths(
        event="BOF22",
        snapshot_id="152",
        staging=tmp_path / "staging",
        event_dir=tmp_path / "events",
        packages_dir=tmp_path / "packages",
        tools=Tools(),
    )


def _work(no: int, title: str = "Title", addr: list[str] | None = None) -> Work:
    return Work(
        no=no,
        title=title,
        artist="Artist",
        team="Team",
        size_text="1 MB",
        update="",
        regist="",
        addr=addr if addr is not None else ["https://example.com/file.zip"],
    )


def test_dedupe_archives_skips_identical_content(tmp_path: Path) -> None:
    same = tmp_path / "45 pack.zip"
    same_copy = tmp_path / "45 pack_2.zip"
    other = tmp_path / "45 charts.zip"
    same.write_bytes(b"archive-body")
    same_copy.write_bytes(b"archive-body")
    other.write_bytes(b"different-body")

    unique = _dedupe_archives(_work(45), [same, same_copy, other])

    assert unique == [same, other]


def test_revision_content_gate_blocks_audio_loss(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    paths.staging.mkdir(parents=True)
    (paths.staging / "update-baseline.json").write_text(
        json.dumps({"45": {"dir": "45. X", "files": {"a.ogg": "x", "b.ogg": "y", "1.bms": "z"}}}),
        encoding="utf-8",
    )
    staged = tmp_path / "staged"
    (staged / "45").mkdir(parents=True)
    (staged / "45" / "1.bms").write_text("#TITLE x", encoding="utf-8")

    with pytest.raises(RuntimeError, match="音频 2 个，重解结果 0 个"):
        _check_revision_content(paths, _work(45), staged / "45")


def test_revision_content_gate_passes_healthy_and_first_delivery(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    paths.staging.mkdir(parents=True)
    (paths.staging / "update-baseline.json").write_text(
        json.dumps({"46": {"dir": "46. X", "files": {"a.ogg": "x", "1.bms": "z"}}}),
        encoding="utf-8",
    )
    staged = tmp_path / "staged" / "46"
    staged.mkdir(parents=True)
    (staged / "a.ogg").write_bytes(b"ogg")
    (staged / "1.bms").write_text("#TITLE x", encoding="utf-8")
    _check_revision_content(paths, _work(46), staged)

    # 无基线（首轮交付）不适用
    (paths.staging / "update-baseline.json").unlink()
    _check_revision_content(paths, _work(47), staged)


def test_subset_marker_tokens_mark_attachments() -> None:
    for label in ("(wmv bga file only)", "(追加譜面のみ)", "(bga単体)", "(音源のみ)"):
        candidate = Candidate(label=label, url="https://example.com/x", kind="gdrive_file")
        candidate.scored(label)
        assert candidate.attach, label
    # 已知残留缺口：前置配对把完整包注释贴到补丁链接上时不含子集词，靠内容证据门兜底
    candidate = Candidate(label="(ogg + MP4 BGA)", url="https://example.com/x", kind="gdrive_file")
    candidate.scored("(ogg + MP4 BGA)")
    assert not candidate.attach


def test_delivered_baseline_snapshot_prefers_delivered_date(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    paths.packages_dir.mkdir(parents=True)
    paths.staging.mkdir(parents=True)
    (paths.packages_dir / "manifest.csv").write_text(
        "archive,no\nBOF22-20261207-3-UPDATE-001-465.7z,42\nBOF22-20261113-3-UPDATE-001-475.7z,1\n",
        encoding="utf-8",
    )
    (paths.staging / "snapshot-152-20261113.toml").write_text("", encoding="utf-8")
    (paths.staging / "snapshot-152-20261207.toml").write_text("", encoding="utf-8")

    baseline = delivered_baseline_snapshot(paths)
    assert baseline is not None and baseline.name == "snapshot-152-20261207.toml"

    # 交付日快照缺失（早期批次）回退最新 dated
    (paths.staging / "snapshot-152-20261207.toml").unlink()
    baseline = delivered_baseline_snapshot(paths)
    assert baseline is not None and baseline.name == "snapshot-152-20261113.toml"


def test_delta_gate_ignores_withdrawn_work_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _paths(tmp_path)
    paths.staging.mkdir(parents=True)
    paths.packages_dir.mkdir(parents=True)
    snapshot = Snapshot(date="20261207", source_path=tmp_path / "snapshot.toml", works=[_work(90, addr=[])])
    table = SelectionTable(date="20261207", selections=[])
    monkeypatch.setattr(delta_module, "assert_archives_present", lambda _paths: {})
    monkeypatch.setattr(delta_module, "load_archive_manifest", lambda _paths: {})
    monkeypatch.setattr(delta_module, "scan_event_dir", lambda _paths: {90: {}})
    monkeypatch.setattr(delta_module, "_resolve_fs_nos", lambda _paths, _fs_nos: set())

    summary = delta_module.delta(paths, snapshot, table, dry_run=True)

    assert summary.get("blocked") is not True
    assert summary.get("missing") in (None, [])
    report = json.loads((paths.staging / "delta-report.json").read_text(encoding="utf-8"))
    assert report["missing"] == []


def test_merged_download_state_keeps_untouched_works(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    paths.staging.mkdir(parents=True)
    (paths.staging / "downloads.json").write_text(
        '{"date": "20261207", "works": {"42": {"status": "done", "files": []}}}',
        encoding="utf-8",
    )
    snapshot = Snapshot(date="20261208", source_path=tmp_path / "snapshot.toml", works=[])
    results = {170: WorkDownload(no=170)}

    state = _merged_download_state(paths, snapshot, results)

    works = state["works"]
    assert isinstance(works, dict)
    assert set(works) == {"42", "170"}
    assert state["date"] == "20261208"


def test_update_and_sabun_ranges_end_at_snapshot_max() -> None:
    def entry(no: int) -> WorkEntry:
        return WorkEntry(work=_work(no), dir_name=f"{no}. X", dir_path=Path("/x"), size=1)

    groups = [[entry(42)], [entry(449)]]
    # UPDATE：首包 001 起，末包到快照全局最大（不随装包集合缩水）
    assert archive_ranges(groups, 1, 475) == [(1, 42), (43, 475)]
    # SABUN：同为 001 起、末包到全局最大
    assert archive_ranges(groups, 1, 473) == [(1, 42), (43, 473)]

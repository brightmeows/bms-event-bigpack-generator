"""批 1 门禁与轮次状态的离线测试。"""

from __future__ import annotations

import argparse
import json
import zipfile
from pathlib import Path

import pytest
import requests

from bofgen import adopt as adopt_module
from bofgen import cli as cli_module
from bofgen import delta as delta_module
from bofgen import download as download_module
from bofgen import pack as pack_module
from bofgen import process as process_module
from bofgen.adopt import ArchivePlan, apply_metadata, cleanup_renamed_dirs
from bofgen.cli import _blocking_ambiguous
from bofgen.config import Tools
from bofgen.delta import missing_required_dirs
from bofgen.download import WorkDownload, failed_works_by_kind
from bofgen.pack import latest_delivered_files, register_historical_archives
from bofgen.paths import Paths
from bofgen.round import load_round, mark_done, set_phase, sync_round
from bofgen.select import Selection, SelectionTable
from bofgen.snapshot import Snapshot, Work

EXIT_OK = 0
EXIT_INVALID = 2


def _paths(tmp_path: Path) -> Paths:
    return Paths(
        event="BOF22",
        snapshot_id="152",
        staging=tmp_path / "staging",
        event_dir=tmp_path / "events",
        packages_dir=tmp_path / "packages",
        tools=Tools(),
    )


def _work(no: int, title: str = "Title") -> Work:
    return Work(
        no=no,
        title=title,
        artist="Artist",
        team="Team",
        size_text="1 MB",
        update="",
        regist="",
        addr=["https://example.com/file.zip"],
    )


def _selection(no: int) -> Selection:
    return Selection(work=_work(no), picks=[], reasons=["候选并列"])


def test_round_state_resets_on_new_snapshot_and_keeps_done(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    state = sync_round(paths, "sha-1", "20261114", [2, 1, 2])
    assert state.revisions == [1, 2]
    assert state.done_revisions == []

    mark_done(paths, state, [1])
    loaded = load_round(paths)
    assert loaded is not None
    assert loaded.done_revisions == [1]

    resumed = sync_round(paths, "sha-1", "20261114", [1, 2])
    assert resumed.done_revisions == [1]

    reset = sync_round(paths, "sha-2", "20261115", [3])
    assert reset.revisions == [3]
    assert reset.done_revisions == []
    assert reset.phase == "frozen"

    set_phase(paths, reset, "processed")
    loaded = load_round(paths)
    assert loaded is not None
    assert loaded.phase == "processed"
    assert not (paths.staging / ".update-round.json.tmp").exists()


def test_missing_required_dirs_ignores_skipped_and_delivered(tmp_path: Path) -> None:
    snapshot = Snapshot(
        date="20261114",
        source_path=tmp_path / "snapshot.toml",
        works=[_work(1), _work(2), _work(3)],
    )
    table = SelectionTable(date="20261114", selections=[_selection(1), _selection(2)], skipped={2})
    baseline = {3: {"chart.bms": {"00000000"}}}

    assert missing_required_dirs(snapshot, table, baseline, {}) == [1]
    assert missing_required_dirs(snapshot, table, baseline, {1: {}}) == []


def test_blocking_ambiguous_ignores_named_dirs_but_honours_only(tmp_path: Path) -> None:
    event_dir = tmp_path / "events"
    (event_dir / "1. Named [Artist]").mkdir(parents=True)
    (event_dir / "2").mkdir()
    table = SelectionTable(date="20261114", selections=[_selection(1), _selection(2)])

    assert [item.work.no for item in _blocking_ambiguous(table, None, event_dir)] == [2]
    assert [item.work.no for item in _blocking_ambiguous(table, {1, 2}, event_dir)] == [1, 2]


def test_force_reunpack_without_raw_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _paths(tmp_path)
    work_dir = paths.event_dir / "1. Title [Artist]"
    work_dir.mkdir(parents=True)
    monkeypatch.setattr(process_module, "find_raw_files", lambda *_args: [])
    monkeypatch.setattr(process_module, "find_work_dir", lambda *_args: work_dir)

    result = process_module.process_work(paths, _work(1), force_reunpack=True)

    assert result.status == "failed"
    assert "没有原始包" in result.errors[0]


def test_history_registers_only_archives_older_than_freeze(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    paths.packages_dir.mkdir(parents=True)
    paths.staging.mkdir(parents=True)
    (paths.staging / "freeze.json").write_text(json.dumps({"date": "20261114"}), encoding="utf-8")
    (paths.packages_dir / "historical-archives.json").write_text(
        json.dumps({"confirmed_at": "2026-11-01T00:00:00+08:00", "archives": []}),
        encoding="utf-8",
    )
    older = "BOF22-20261101-1-NEW-GENERAL-001-100.7z"
    current = "BOF22-20261114-1-NEW-GENERAL-101-200.7z"
    (paths.packages_dir / "SHA256SUMS").write_text(f"aaa  {older}\nbbb  {current}\n", encoding="utf-8")

    assert register_historical_archives(paths) == [older]
    assert register_historical_archives(paths) == []
    data = json.loads((paths.packages_dir / "historical-archives.json").read_text(encoding="utf-8"))
    assert [item["name"] for item in data["archives"]] == [older]


def test_delta_blocks_when_required_work_has_no_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _paths(tmp_path)
    paths.staging.mkdir(parents=True)
    paths.packages_dir.mkdir(parents=True)
    snapshot = Snapshot(
        date="20261114",
        source_path=tmp_path / "snapshot.toml",
        works=[_work(1), _work(2)],
    )
    table = SelectionTable(date="20261114", selections=[_selection(1), _selection(2)])
    monkeypatch.setattr(delta_module, "assert_archives_present", lambda _paths: {})
    monkeypatch.setattr(delta_module, "load_archive_manifest", lambda _paths: {})
    monkeypatch.setattr(delta_module, "scan_event_dir", lambda _paths: {1: {}})
    monkeypatch.setattr(delta_module, "_resolve_fs_nos", lambda _paths, _fs_nos: set())

    summary = delta_module.delta(paths, snapshot, table, dry_run=True)

    assert summary["missing"] == [2]
    assert summary["blocked"] is True
    report = json.loads((paths.staging / "delta-report.json").read_text(encoding="utf-8"))
    assert report["missing"] == [2]


def test_download_returns_nonzero_when_a_work_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _paths(tmp_path)
    paths.staging.mkdir(parents=True)
    snapshot = Snapshot(date="20261114", source_path=tmp_path / "snapshot.toml", works=[_work(1)])
    table = SelectionTable(date="20261114", selections=[])
    monkeypatch.setattr(cli_module, "_paths_from_args", lambda _args: paths)
    monkeypatch.setattr(cli_module, "_load_table", lambda _paths: (snapshot, table))
    monkeypatch.setattr(
        cli_module,
        "download_selections",
        lambda *_args, **_kwargs: {1: WorkDownload(no=1, errors=["boom"])},
    )
    monkeypatch.setattr(cli_module, "write_reports", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cli_module, "save_state", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cli_module, "write_reports_from_state", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cli_module, "summarize", lambda _results: "summary")
    args = argparse.Namespace(
        only=None,
        workers=1,
        gdrive=1,
        per_host=1,
        force=False,
        config=None,
        event="BOF22",
        snapshot_id="152",
        verbose=False,
    )

    assert cli_module.cmd_download(args) == 1


def _write_zip(path: Path, files: dict[str, str]) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)


def test_process_new_work_uses_staging_and_cleans_raw(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    paths.raw_dir.mkdir(parents=True)
    paths.event_dir.mkdir(parents=True)
    _write_zip(paths.raw_dir / "1 test.zip", {"song.bms": "#TITLE Test\n#ARTIST Artist\n#BPM 120\n"})

    result = process_module.process_work(paths, _work(1))

    assert result.status == "processed"
    assert (paths.event_dir / "1. Test [Artist]").is_dir()
    assert not list(paths.raw_dir.iterdir())
    assert not (paths.event_dir.parent / process_module.STAGING_DIRNAME).exists()


def test_force_reunpack_replaces_old_directory(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    paths.raw_dir.mkdir(parents=True)
    paths.event_dir.mkdir(parents=True)
    _write_zip(paths.raw_dir / "1 old.zip", {"song.bms": "#TITLE Old\n#ARTIST Artist\n#BPM 120\n"})
    assert process_module.process_work(paths, _work(1)).status == "processed"

    _write_zip(paths.raw_dir / "1 new.zip", {"song.bms": "#TITLE New\n#ARTIST Artist\n#BPM 120\n"})
    result = process_module.process_work(paths, _work(1), force_reunpack=True)

    assert result.status == "processed"
    assert (paths.event_dir / "1. New [Artist]").is_dir()
    assert not (paths.event_dir / "1. Old [Artist]").exists()


def test_supplement_merges_into_staged_copy(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    paths.raw_dir.mkdir(parents=True)
    paths.event_dir.mkdir(parents=True)
    _write_zip(
        paths.raw_dir / "1 base.zip",
        {"song.bms": "#TITLE Test\n#ARTIST Artist\n#BPM 120\n", "base.txt": "base"},
    )
    assert process_module.process_work(paths, _work(1)).status == "processed"

    _write_zip(paths.raw_dir / "1 extra.zip", {"extra.txt": "extra"})
    result = process_module.process_work(paths, _work(1), force_reconvert=True)

    work_dir = paths.event_dir / "1. Test [Artist]"
    assert result.status == "processed"
    assert (work_dir / "base.txt").read_text(encoding="utf-8") == "base"
    assert (work_dir / "extra.txt").read_text(encoding="utf-8") == "extra"


def test_recover_staging_restores_old_directory(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    paths.event_dir.mkdir(parents=True)
    old_dir = paths.event_dir / "1. Old [Artist]"
    old_dir.mkdir()
    (old_dir / "song.bms").write_text("#TITLE Old\n#ARTIST Artist\n#BPM 120\n", encoding="utf-8")
    root = paths.event_dir.parent / process_module.STAGING_DIRNAME / paths.event / "1"
    root.mkdir(parents=True)
    old_dir.replace(root / process_module.STAGING_OLD_DIRNAME)
    (root / process_module.STAGING_ORIGINAL_FILENAME).write_text(
        json.dumps({"old_name": old_dir.name}), encoding="utf-8"
    )

    result = process_module.process_work(paths, _work(1))

    assert result.status == "skipped"
    assert old_dir.is_dir()
    assert not root.exists()


def test_download_rejects_truncated_7z(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _paths(tmp_path)
    bad = tmp_path / "bad.7z"
    bad.write_bytes(b"7z\xbc\xaf\x27\x1c" + b"junk")

    class Failed:
        returncode = 1
        stdout = ""
        stderr = "bad archive"

    monkeypatch.setattr(download_module.subprocess, "run", lambda *_args, **_kwargs: Failed())

    with pytest.raises(RuntimeError, match="7z 列表校验失败"):
        download_module.check_download_output(paths, bad)


def test_repair_delivery_state_rebuilds_missing_records(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _paths(tmp_path)
    paths.packages_dir.mkdir(parents=True)
    archive = paths.packages_dir / "BOF22-20261114-1-NEW-GENERAL-001-001.7z"
    archive.write_bytes(b"placeholder")
    monkeypatch.setattr(pack_module, "sha256_file", lambda _path: "deadbeef")
    monkeypatch.setattr(
        pack_module,
        "archive_manifest_of",
        lambda _archive, _seven_zip: {"1. Test [Artist]/song.bms": {"crc": "00000000", "size": 10}},
    )

    notes = pack_module.repair_delivery_state(paths)

    assert any("SHA256SUMS" in note for note in notes)
    assert any("manifest" in note for note in notes)
    assert any("archive-manifest" in note for note in notes)
    sums = (paths.packages_dir / "SHA256SUMS").read_text(encoding="utf-8")
    assert archive.name in sums and "deadbeef" in sums
    manifest = (paths.packages_dir / "manifest.csv").read_text(encoding="utf-8")
    assert "1. Test [Artist]" in manifest
    archived = json.loads((paths.staging / pack_module.ARCHIVE_MANIFEST_FILENAME).read_text(encoding="utf-8"))
    assert archive.name in archived
    assert pack_module.repair_delivery_state(paths) == []


def test_sabun_pack_prunes_a_copy_and_keeps_build_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _paths(tmp_path)
    paths.staging.mkdir(parents=True)
    paths.packages_dir.mkdir(parents=True)
    work_dir = paths.event_dir / "1. Test [Artist]"
    work_dir.mkdir(parents=True)
    build_root = paths.staging / "sabun-build"
    built = build_root / work_dir.name
    built.mkdir(parents=True)
    (built / "diff.bms").write_text("#TITLE Test\n#BPM 120\n", encoding="utf-8")
    snapshot = Snapshot(date="20261114", source_path=tmp_path / "snapshot.toml", works=[_work(1)])
    monkeypatch.setattr(pack_module, "assert_archives_present", lambda _paths: {})
    monkeypatch.setattr(
        pack_module,
        "load_plan",
        lambda _paths: {
            "build_root": str(build_root),
            "entries": [{"id": "1", "matched_nos": [1], "warnings": []}],
        },
    )
    monkeypatch.setattr(
        pack_module,
        "create_archive",
        lambda _paths, archive, _group, root=None, metadata=None: archive.write_bytes(b"archive"),
    )
    monkeypatch.setattr(pack_module, "verify_archive", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pack_module, "_merge_manifest_rows", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pack_module, "write_sha256sums", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pack_module, "append_archive_manifest", lambda *_args, **_kwargs: None)

    summary = pack_module.pack_sabun(paths, snapshot)

    assert summary["archives"]
    assert (built / "diff.bms").is_file()
    assert not (paths.staging / pack_module.SABUN_PACK_DIRNAME).exists()


def test_error_kind_classifies_download_failures() -> None:
    assert download_module.error_kind(requests.exceptions.Timeout()) == "network"
    response = requests.Response()
    response.status_code = 429
    assert download_module.error_kind(requests.HTTPError(response=response)) == "rate_limit"
    assert download_module.error_kind(RuntimeError("产出文件是 HTML 页面（下载被拦截或配额受限）")) == "html"
    assert download_module.error_kind(RuntimeError("产出 zip 缺少结束记录（下载流截断）")) == "truncated"
    assert download_module.error_kind(RuntimeError("配额受限")) == "quota"


def test_failed_works_by_kind_keeps_legacy_unknown() -> None:
    state: dict[str, object] = {
        "works": {
            "1": {"status": "failed", "error_kinds": ["network"]},
            "2": {"status": "done"},
            "3": {"status": "failed"},
        }
    }
    assert failed_works_by_kind(state) == {1: ["network"], 3: ["unknown"]}


def test_override_command_validates_and_clears(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _paths(tmp_path)
    paths.staging.mkdir(parents=True)
    snapshot = Snapshot(date="20261114", source_path=tmp_path / "snapshot.toml", works=[_work(1)])
    monkeypatch.setattr(cli_module, "_paths_from_args", lambda _args: paths)
    monkeypatch.setattr(cli_module, "load_snapshot", lambda _path: snapshot)
    base = {
        "config": None,
        "event": "BOF22",
        "snapshot_id": "152",
        "verbose": False,
        "no": 1,
        "skip": False,
        "clear": False,
        "show": False,
        "reason": "manual pick",
    }
    valid = argparse.Namespace(**base, picks=["https://example.com/file.zip"])
    assert cli_module.cmd_override(valid) == EXIT_OK
    overrides = json.loads(paths.selection_overrides.read_text(encoding="utf-8"))
    assert overrides["1"]["picks"] == ["https://example.com/file.zip"]

    invalid = argparse.Namespace(**base, picks=["https://example.com/unknown.zip"])
    assert cli_module.cmd_override(invalid) == EXIT_INVALID

    no_reason = argparse.Namespace(**{**base, "skip": True, "reason": ""})
    assert cli_module.cmd_override(no_reason) == EXIT_INVALID

    cleared = argparse.Namespace(**{**base, "clear": True})
    assert cli_module.cmd_override(cleared) == EXIT_OK
    assert json.loads(paths.selection_overrides.read_text(encoding="utf-8")) == {}


def test_status_json_reports_gate_blockers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = _paths(tmp_path)
    paths.staging.mkdir(parents=True)
    paths.event_dir.mkdir(parents=True)
    snapshot = Snapshot(date="20261114", source_path=tmp_path / "snapshot.toml", works=[_work(1)])
    monkeypatch.setattr(cli_module, "_paths_from_args", lambda _args: paths)
    monkeypatch.setattr(cli_module, "load_snapshot", lambda _path: snapshot)
    monkeypatch.setattr(cli_module, "load_state", lambda _paths: {})
    monkeypatch.setattr(cli_module, "load_process_state", lambda _paths: {})
    monkeypatch.setattr(cli_module, "packed_nos", lambda _paths: set())
    monkeypatch.setattr(cli_module, "load_round", lambda _paths: None)
    args = argparse.Namespace(
        json=True,
        config=None,
        event="BOF22",
        snapshot_id="152",
        verbose=False,
    )

    assert cli_module.cmd_status(args) == EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == 1
    assert payload["counts"]["works"] == 1
    assert payload["gates"]["packable"] is False
    assert payload["gates"]["blockers"]["missing_dirs"] == [1]


def test_latest_delivered_files_uses_latest_base_and_later_updates() -> None:
    manifest: dict[str, dict[str, dict[str, object]]] = {
        "BOF22-20261101-1-NEW-GENERAL-001-001.7z": {
            "1. Old [Artist]/song.bms": {"crc": "AAAAAAAA", "size": 1},
            "1. Old [Artist]/old.txt": {"crc": "BBBBBBBB", "size": 1},
        },
        "BOF22-20261102-3-UPDATE-001-001.7z": {
            "1. Old [Artist]/new.txt": {"crc": "CCCCCCCC", "size": 1},
        },
        "BOF22-20261103-1-NEW-GENERAL-001-001.7z": {
            "1. New [Artist]/song.bms": {"crc": "DDDDDDDD", "size": 1},
        },
    }

    assert latest_delivered_files(manifest, 1) == ("1. New [Artist]", {"song.bms"})


def test_apply_metadata_cleans_renamed_and_deleted(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    old_dir = paths.event_dir / "1. Old [Artist]"
    new_dir = paths.event_dir / "1. New [Artist]"
    old_dir.mkdir(parents=True)
    new_dir.mkdir(parents=True)
    (new_dir / "stale.txt").write_text("stale", encoding="utf-8")
    metadata: dict[str, object] = {
        "works": [
            {
                "no": 1,
                "dir": new_dir.name,
                "files": ["song.bms"],
                "deleted": ["stale.txt"],
                "renamed_from": old_dir.name,
            }
        ]
    }

    apply_metadata(paths, metadata)

    assert not old_dir.exists()
    assert not (new_dir / "stale.txt").exists()


def test_cleanup_renamed_dirs_keeps_latest_top(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    old_dir = paths.event_dir / "1. Old [Artist]"
    new_dir = paths.event_dir / "1. New [Artist]"
    old_dir.mkdir(parents=True)
    new_dir.mkdir(parents=True)
    plan = ArchivePlan(path=new_dir, name="test.7z", date="20261114", order=1, tops={1: new_dir.name}, metadata=None)

    assert cleanup_renamed_dirs(paths, [plan]) == [1]
    assert not old_dir.exists()
    assert new_dir.exists()


def test_adopt_dry_run_reports_plan_without_writing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _paths(tmp_path)
    paths.staging.mkdir(parents=True)
    paths.packages_dir.mkdir(parents=True)
    paths.event_dir.mkdir(parents=True)
    for name in ("manifest.csv", "SHA256SUMS", "historical-archives.json"):
        (paths.packages_dir / name).write_text("{}" if name.endswith(".json") else "", encoding="utf-8")
    (paths.staging / "freeze.json").write_text(json.dumps({"sha256": "a" * 64, "date": "20261114"}), encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    archive = paths.packages_dir / "BOF22-20261114-1-NEW-GENERAL-001-001.7z"
    plan = ArchivePlan(
        path=archive,
        name=archive.name,
        date="20261114",
        order=1,
        tops={1: "1. Test [Artist]"},
        metadata=None,
    )
    monkeypatch.setattr(adopt_module, "archive_plan", lambda _paths: [plan])
    monkeypatch.setattr(adopt_module, "verify_archives", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(adopt_module, "find_snapshot_commit", lambda *_args: ("abc123", b"content", None))

    summary = adopt_module.adopt(paths, source_repo=repo, apply=False)

    assert summary["applied"] is False
    assert summary["works"] == 1
    assert summary["snapshot_commit"] == "abc123"
    assert not (paths.event_dir / "1. Test [Artist]").exists()

"""一轮 update 的轮次状态：修订待办与断点续传。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from .paths import Paths
from .state import write_json_atomic

ROUND_FILENAME = "update-round.json"

PHASE_FROZEN = "frozen"
PHASE_PLANNED = "planned"
PHASE_DOWNLOADED = "downloaded"
PHASE_PROCESSED = "processed"
PHASE_PACKED = "packed"


@dataclass
class RoundState:
    snapshot_sha256: str
    frozen_date: str
    revisions: list[int] = field(default_factory=list)
    done_revisions: list[int] = field(default_factory=list)
    phase: str = PHASE_FROZEN

    def save(self, paths: Paths) -> Path:
        path = paths.staging / ROUND_FILENAME
        write_json_atomic(
            path,
            {
                "snapshot_sha256": self.snapshot_sha256,
                "frozen_date": self.frozen_date,
                "revisions": self.revisions,
                "done_revisions": self.done_revisions,
                "phase": self.phase,
            },
        )
        return path


def load_round(paths: Paths) -> RoundState | None:
    path = paths.staging / ROUND_FILENAME
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    return RoundState(
        snapshot_sha256=str(data.get("snapshot_sha256", "")),
        frozen_date=str(data.get("frozen_date", "")),
        revisions=[int(no) for no in data.get("revisions", [])],
        done_revisions=[int(no) for no in data.get("done_revisions", [])],
        phase=str(data.get("phase", PHASE_FROZEN)),
    )


def sync_round(paths: Paths, snapshot_sha256: str, frozen_date: str, revisions: list[int]) -> RoundState:
    """冻结指纹变化即开新一轮；同一轮保留已完成的修订。"""
    current = load_round(paths)
    revision_set = sorted(set(revisions))
    if current is None or current.snapshot_sha256 != snapshot_sha256 or current.frozen_date != frozen_date:
        state = RoundState(snapshot_sha256=snapshot_sha256, frozen_date=frozen_date, revisions=revision_set)
    else:
        state = current
        state.revisions = revision_set
        state.done_revisions = sorted(set(state.done_revisions) & set(revision_set))
    state.save(paths)
    return state


def mark_done(paths: Paths, state: RoundState, nos: list[int]) -> RoundState:
    state.done_revisions = sorted(set(state.done_revisions) | set(nos))
    state.save(paths)
    return state


def set_phase(paths: Paths, state: RoundState, phase: str) -> RoundState:
    state.phase = phase
    state.save(paths)
    return state

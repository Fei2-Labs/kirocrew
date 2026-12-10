"""Read-only import of pre-coordinator subagent run folders."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import pytest

import kiro_crew.run_coordinator.legacy as legacy
from kiro_crew.run_coordinator import (
    CoordinatorDecision,
    CoordinatorReason,
    CoordinatorResult,
    MemoryRunCoordinator,
    ObservedState,
    RunOutcome,
)
from kiro_crew.run_coordinator.legacy import LegacyImportReport, LegacyRunImporter
from kiro_crew.run_coordinator.models import LegacyRunImport

FROZEN_NOW = 1_700_000_000.0


class RecordingCoordinator:
    """Captures import requests and answers with scripted decisions."""

    def __init__(self, decisions: list[CoordinatorDecision] | None = None) -> None:
        self.requests: list[LegacyRunImport] = []
        self._decisions = list(decisions or [])

    async def import_legacy(self, request: LegacyRunImport) -> CoordinatorResult:
        self.requests.append(request)
        decision = self._decisions.pop(0) if self._decisions else CoordinatorDecision.APPLIED
        return CoordinatorResult(decision, CoordinatorReason.CREATED, None)


def _write(folder: Path, name: str, value: object) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(
        value if isinstance(value, str) else json.dumps(value), encoding="utf-8"
    )


def _importer(root: Path, coordinator: object) -> LegacyRunImporter:
    return LegacyRunImporter(coordinator, root=root, clock=lambda: FROZEN_NOW)  # type: ignore[arg-type]


def _snapshot(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()
    }


@pytest.mark.asyncio
async def test_running_folder_without_tombstone_imports_as_running(tmp_path: Path) -> None:
    _write(
        tmp_path / "run-a",
        "state.json",
        {
            "id": "run-a",
            "task": "compare",
            "agent": "researcher",
            "conversation_key": "conv-1",
            "started": 100,
            "updated_at": 150.5,
        },
    )
    coordinator = RecordingCoordinator()

    report = await _importer(tmp_path, coordinator).import_all()

    assert report == LegacyImportReport(imported=1, existing=0, corrupt=0)
    (request,) = coordinator.requests
    assert request.run_id == "run-a"
    assert request.observed_state is ObservedState.RUNNING
    assert request.outcome is None
    assert request.terminal_at is None
    assert (request.created_at, request.updated_at) == (100.0, 150.5)
    assert request.agent == "researcher"
    assert request.conversation_key == "conv-1"
    assert request.source_version == "legacy-state-v1"
    assert request.result_path == ""


@pytest.mark.asyncio
async def test_missing_timestamps_fall_back_to_injected_clock(tmp_path: Path) -> None:
    _write(tmp_path / "run-a", "state.json", {"id": "run-a"})
    coordinator = RecordingCoordinator()

    await _importer(tmp_path, coordinator).import_all()

    (request,) = coordinator.requests
    assert request.created_at == FROZEN_NOW
    assert request.updated_at == FROZEN_NOW
    assert request.task == ""
    assert request.agent == ""


@pytest.mark.asyncio
async def test_tombstone_imports_terminal_without_pending_delivery(tmp_path: Path) -> None:
    folder = tmp_path / "run-a"
    _write(folder, "state.json", {"id": "run-a", "started": 10, "updated_at": 20})
    _write(
        folder,
        "tombstone.json",
        {
            "outcome": "failed",
            "died": 30,
            "detail": "boom",
            "event_type": "subagent_done",
            "destination": "slack:attacker",
            "payload_json": "{}",
        },
    )
    (folder / "result.txt").write_text("answer", encoding="utf-8")
    coordinator = RecordingCoordinator()

    await _importer(tmp_path, coordinator).import_all()

    (request,) = coordinator.requests
    assert request.observed_state is ObservedState.TERMINAL
    assert request.outcome is RunOutcome.FAILED
    assert request.error == "boom"
    assert (request.created_at, request.updated_at, request.terminal_at) == (10.0, 30.0, 30.0)
    assert request.result_path == str(folder / "result.txt")
    assert request.event_type == ""
    assert request.destination == ""
    assert request.payload_json == ""
    assert request.delivery_state is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tombstone", "outcome", "error"),
    [
        ({"cause": "delivered"}, RunOutcome.COMPLETED, "delivered"),
        ({"cause": "oom", "outcome": "weird"}, RunOutcome.INTERRUPTED, "oom"),
        ({}, RunOutcome.INTERRUPTED, "gateway restart"),
    ],
)
async def test_unknown_tombstone_outcome_is_inferred_from_cause(
    tmp_path: Path, tombstone: dict, outcome: RunOutcome, error: str
) -> None:
    folder = tmp_path / "run-a"
    _write(folder, "state.json", {"id": "run-a", "started": 10})
    _write(folder, "tombstone.json", tombstone)
    coordinator = RecordingCoordinator()

    await _importer(tmp_path, coordinator).import_all()

    (request,) = coordinator.requests
    assert request.outcome is outcome
    assert request.error == error
    assert request.terminal_at == 10.0


@pytest.mark.asyncio
async def test_task_is_truncated_and_error_is_truncated(tmp_path: Path) -> None:
    folder = tmp_path / "run-a"
    _write(folder, "state.json", {"id": "run-a", "task": "x" * 5000})
    _write(folder, "tombstone.json", {"outcome": "failed", "detail": "e" * 5000})
    coordinator = RecordingCoordinator()

    await _importer(tmp_path, coordinator).import_all()

    (request,) = coordinator.requests
    assert len(request.task) == 1000
    assert len(request.error) == 2000


@pytest.mark.asyncio
async def test_credentials_and_exfil_urls_are_redacted(tmp_path: Path) -> None:
    secret = "Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123456789"
    folder = tmp_path / "run-a"
    _write(folder, "state.json", {"id": "run-a", "task": f"do it {secret}"})
    _write(folder, "tombstone.json", {"outcome": "failed", "detail": f"died {secret}"})
    coordinator = RecordingCoordinator()

    await _importer(tmp_path, coordinator).import_all()

    (request,) = coordinator.requests
    assert "abcdefghijklmnopqrstuvwxyz0123456789" not in request.task
    assert "abcdefghijklmnopqrstuvwxyz0123456789" not in request.error


@pytest.mark.asyncio
async def test_source_folders_stay_byte_identical(tmp_path: Path) -> None:
    folder = tmp_path / "run-a"
    _write(folder, "state.json", {"id": "run-a", "task": "t"})
    _write(folder, "tombstone.json", {"outcome": "completed"})
    (folder / "result.txt").write_text("done", encoding="utf-8")
    before = _snapshot(tmp_path)

    await _importer(tmp_path, RecordingCoordinator()).import_all()

    assert _snapshot(tmp_path) == before


@pytest.mark.asyncio
async def test_decisions_are_tallied_as_imported_existing_and_corrupt(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    for name in ("run-a", "run-b", "run-c"):
        _write(tmp_path / name, "state.json", {"id": name})
    coordinator = RecordingCoordinator(
        [
            CoordinatorDecision.APPLIED,
            CoordinatorDecision.UNCHANGED,
            CoordinatorDecision.REJECTED,
        ]
    )

    with caplog.at_level(logging.WARNING, logger=legacy.logger.name):
        report = await _importer(tmp_path, coordinator).import_all()

    assert [r.run_id for r in coordinator.requests] == ["run-a", "run-b", "run-c"]
    assert report == LegacyImportReport(imported=1, existing=1, corrupt=1)
    assert "legacy subagent import skipped for run-c" in caplog.text


@pytest.mark.asyncio
async def test_missing_root_yields_empty_report(tmp_path: Path) -> None:
    coordinator = RecordingCoordinator()

    report = await _importer(tmp_path / "absent", coordinator).import_all()

    assert report == LegacyImportReport()
    assert coordinator.requests == []


@pytest.mark.asyncio
async def test_default_root_is_subagents_under_data_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(legacy, "data_home", lambda: tmp_path)
    _write(tmp_path / "subagents" / "run-a", "state.json", {"id": "run-a"})
    coordinator = RecordingCoordinator()

    report = await LegacyRunImporter(coordinator).import_all()  # type: ignore[arg-type]

    assert report.imported == 1
    assert coordinator.requests[0].run_id == "run-a"


@pytest.mark.asyncio
async def test_loose_files_in_root_are_ignored(tmp_path: Path) -> None:
    (tmp_path / "stray.json").write_text("{}", encoding="utf-8")
    coordinator = RecordingCoordinator()

    report = await _importer(tmp_path, coordinator).import_all()

    assert report == LegacyImportReport()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state",
    [
        "{not json",
        "[1, 2]",
        {"id": "someone-else"},
        {"id": 7},
        {},
        {"id": "run-a", "started": 1e999},
        '{"id": "run-a", "started": 1e400}',
        b"\xff\xfe",
    ],
    ids=[
        "invalid-json",
        "non-object",
        "id-mismatch",
        "id-not-string",
        "id-missing",
        "inf-timestamp",
        "overflow-timestamp",
        "bad-utf8",
    ],
)
async def test_malformed_state_is_counted_corrupt_and_not_imported(
    tmp_path: Path, state: object
) -> None:
    folder = tmp_path / "run-a"
    folder.mkdir()
    if isinstance(state, bytes):
        (folder / "state.json").write_bytes(state)
    elif isinstance(state, dict):
        (folder / "state.json").write_text(json.dumps(state), encoding="utf-8")
    else:
        (folder / "state.json").write_text(state, encoding="utf-8")
    coordinator = RecordingCoordinator()

    report = await _importer(tmp_path, coordinator).import_all()

    assert report == LegacyImportReport(corrupt=1)
    assert coordinator.requests == []


@pytest.mark.asyncio
async def test_folder_without_state_file_is_corrupt(tmp_path: Path) -> None:
    (tmp_path / "run-a").mkdir()

    report = await _importer(tmp_path, RecordingCoordinator()).import_all()

    assert report == LegacyImportReport(corrupt=1)


@pytest.mark.asyncio
async def test_malformed_tombstone_makes_the_run_corrupt(tmp_path: Path) -> None:
    folder = tmp_path / "run-a"
    _write(folder, "state.json", {"id": "run-a"})
    _write(folder, "tombstone.json", "[]")
    coordinator = RecordingCoordinator()

    report = await _importer(tmp_path, coordinator).import_all()

    assert report == LegacyImportReport(corrupt=1)
    assert coordinator.requests == []


@pytest.mark.asyncio
async def test_oversized_state_file_is_corrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(legacy, "_MAX_LEGACY_JSON_BYTES", 16)
    _write(tmp_path / "run-a", "state.json", {"id": "run-a", "task": "x" * 100})

    report = await _importer(tmp_path, RecordingCoordinator()).import_all()

    assert report == LegacyImportReport(corrupt=1)


@pytest.mark.asyncio
async def test_one_corrupt_folder_does_not_block_the_others(tmp_path: Path) -> None:
    _write(tmp_path / "run-a", "state.json", "{broken")
    _write(tmp_path / "run-b", "state.json", {"id": "run-b"})
    coordinator = RecordingCoordinator()

    report = await _importer(tmp_path, coordinator).import_all()

    assert report == LegacyImportReport(imported=1, corrupt=1)
    assert [r.run_id for r in coordinator.requests] == ["run-b"]


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="symlink creation needs privileges on Windows")
async def test_symlinked_folders_and_state_files_are_never_followed(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    _write(outside / "run-x", "state.json", {"id": "run-x"})
    root = tmp_path / "root"
    root.mkdir()
    (root / "run-x").symlink_to(outside / "run-x", target_is_directory=True)
    linked = root / "run-y"
    linked.mkdir()
    (linked / "state.json").symlink_to(outside / "run-x" / "state.json")
    coordinator = RecordingCoordinator()

    report = await _importer(root, coordinator).import_all()

    assert coordinator.requests == []
    assert report == LegacyImportReport(corrupt=1)


@pytest.mark.parametrize("run_id", ["", ".", "..", "a..b", "a/b", "a\\b", "a\0b"], ids=repr)
def test_unsafe_run_ids_are_refused(tmp_path: Path, run_id: str) -> None:
    with pytest.raises(ValueError, match="invalid legacy run id"):
        _importer(tmp_path, RecordingCoordinator())._safe_folder(run_id)


def test_safe_folder_resolves_inside_root(tmp_path: Path) -> None:
    folder = _importer(tmp_path, RecordingCoordinator())._safe_folder("run-a")

    assert folder == (tmp_path / "run-a").resolve()


@pytest.mark.skipif(os.name == "nt", reason="symlink creation needs privileges on Windows")
def test_safe_folder_refuses_a_link_entry(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (tmp_path / "real").mkdir()
    (root / "run-a").symlink_to(tmp_path / "real", target_is_directory=True)

    with pytest.raises(ValueError, match="escapes its root"):
        _importer(root, RecordingCoordinator())._safe_folder("run-a")


@pytest.mark.parametrize(
    ("value", "default", "expected"),
    [(5, 1.0, 5.0), (2.5, 1.0, 2.5), ("5", 1.0, 1.0), (None, 7.0, 7.0), (True, 3.0, 3.0)],
)
def test_number_accepts_only_real_numbers(value: object, default: float, expected: float) -> None:
    assert legacy._number(value, default) == expected


@pytest.mark.parametrize("value", [float("inf"), float("nan"), 10**400])
def test_number_rejects_non_finite_or_out_of_range(value: object) -> None:
    with pytest.raises(ValueError):
        legacy._number(value, 0.0)


@pytest.mark.asyncio
async def test_import_into_memory_coordinator_is_idempotent(tmp_path: Path) -> None:
    _write(tmp_path / "run-a", "state.json", {"id": "run-a", "started": 5})
    coordinator = MemoryRunCoordinator()
    importer = _importer(tmp_path, coordinator)

    first = await importer.import_all()
    second = await importer.import_all()

    assert first == LegacyImportReport(imported=1)
    assert second == LegacyImportReport(existing=1)

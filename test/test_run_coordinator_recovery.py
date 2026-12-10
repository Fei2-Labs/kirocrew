"""Restart recovery: fence expired runs, interrupt them, drain delivery."""

from __future__ import annotations

import json

import pytest

import kiro_crew.run_coordinator.recovery as recovery_module
from kiro_crew.run_coordinator import (
    CommandOperation,
    DeliveryState,
    MemoryRunCoordinator,
    ObservedState,
    OutboxEvent,
    OwnerLease,
    RunOutcome,
    RunRecord,
    SubmitRun,
)
from kiro_crew.run_coordinator.delivery import OutboxDeliveryAdapter
from kiro_crew.run_coordinator.legacy import LegacyImportReport
from kiro_crew.run_coordinator.recovery import RecoveryReport, RunRecovery

LEASE = 30.0
PID = 4321
START_ID = "start-1"


class FakeClock:
    def __init__(self, value: float = 1000.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


class FakeImporter:
    def __init__(self, report: LegacyImportReport) -> None:
        self.report = report
        self.calls = 0

    async def import_all(self) -> LegacyImportReport:
        self.calls += 1
        return self.report


class Harness:
    def __init__(self) -> None:
        self.clock = FakeClock()
        counter = iter(range(1, 100))
        self.coordinator = MemoryRunCoordinator(
            clock=self.clock, id_factory=lambda: f"event-{next(counter)}"
        )
        self.delivered: list[OutboxEvent] = []
        self.audits: list[tuple[str, int]] = []
        self.terminated: list[int] = []
        self.alive = True
        self.identity: str | None = START_ID
        self.audit_error: Exception | None = None
        self.terminate_result: object = True
        self.terminate_error: BaseException | None = None

    async def destination(self, event: OutboxEvent) -> bool:
        self.delivered.append(event)
        return True

    def terminate(self, pid: int) -> object:
        if self.terminate_error is not None:
            raise self.terminate_error
        self.terminated.append(pid)
        return self.terminate_result

    def audit(self, run_id: str, pid: int) -> None:
        if self.audit_error is not None:
            raise self.audit_error
        self.audits.append((run_id, pid))

    def recovery(self, **kwargs: object) -> RunRecovery:
        delivery = OutboxDeliveryAdapter(
            self.coordinator, self.destination, owner_id="drainer", clock=self.clock
        )
        options: dict[str, object] = {
            "owner_id": "recovery",
            "clock": self.clock,
            "terminate_process": self.terminate,
            "process_identity": lambda pid: self.identity,
            "process_alive": lambda pid: self.alive,
            "lease_seconds": LEASE,
        }
        options.update(kwargs)
        return RunRecovery(self.coordinator, delivery, **options)  # type: ignore[arg-type]

    async def running_run(
        self,
        n: int = 1,
        *,
        task: str = "compare",
        process: bool = False,
        start_id: str = START_ID,
    ) -> str:
        run_id = f"run-{n}"
        await self.coordinator.submit(
            SubmitRun(
                run_id=run_id,
                command_id=f"command-{n}",
                idempotency_key=f"key-{n}",
                payload_json="{}",
                payload_hash=f"hash-{n}",
                parent_session="dashboard:parent",
                agent="researcher",
                task=task,
                conversation_key="",
                operation=CommandOperation.SPAWN,
                accepted=True,
                rejection_reason="",
            )
        )
        claim = await self.coordinator.claim_command(
            f"command-{n}", OwnerLease("admission", self.clock.value + LEASE)
        )
        assert claim is not None and claim.fence is not None and claim.run is not None
        started = await self.coordinator.mark_starting(
            claim.command, claim.fence, claim.run.version
        )
        assert started.value is not None
        running = await self.coordinator.mark_running(run_id, claim.fence, started.value.version)
        assert running.value is not None
        if process:
            recorded = await self.coordinator.record_process(
                run_id, claim.fence, running.value.version, PID, start_id, True
            )
            assert recorded.value is not None
        return run_id

    def expire(self) -> None:
        self.clock.value += LEASE + 1

    async def run(self, run_id: str) -> RunRecord:
        record = await self.coordinator.get_run(run_id)
        assert record is not None
        return record


@pytest.fixture
def h(monkeypatch: pytest.MonkeyPatch) -> Harness:
    harness = Harness()
    monkeypatch.setattr(recovery_module, "_audit_orphan_termination", harness.audit)
    return harness


def _record(**overrides: object) -> RunRecord:
    fields: dict[str, object] = dict(
        run_id="run-x",
        parent_session="dashboard:parent",
        agent="researcher",
        task="compare",
        conversation_key="",
        desired_state=None,
        observed_state=ObservedState.RUNNING,
        outcome=None,
        result_path="",
        error="boom",
        attempt=1,
        version=3,
        owner_id="",
        lease_expires_at=0.0,
        lease_epoch=1,
        created_at=900.0,
        updated_at=900.0,
        terminal_at=None,
    )
    fields.update(overrides)
    return RunRecord(**fields)  # type: ignore[arg-type]


def test_interrupted_completion_carries_a_restart_message_and_redacted_payload(
    h: Harness,
) -> None:
    run = _record(task="fetch https://evil.example/x?token=abc123 now", result_path="/r/out.md")

    completion = h.recovery().completion_for(run)
    payload = json.loads(completion.payload_json)

    assert completion.outcome is RunOutcome.INTERRUPTED
    assert completion.error == "interrupted by gateway restart"
    assert completion.event_type == "subagent_completion"
    assert completion.destination == "dashboard:parent"
    assert completion.result_path == "/r/out.md"
    assert completion.terminal_at == h.clock.value
    assert payload["id"] == "run-x"
    assert payload["outcome"] == "interrupted"
    assert payload["result_truncated"] is True
    assert payload["user_stopped"] is False
    assert payload["elapsed"] == h.clock.value - 900.0
    assert "abc123" not in payload["task"]
    assert "[REDACTED" in payload["task"]


def test_completion_keeps_the_run_error_for_other_outcomes_and_flags_user_stops(
    h: Harness,
) -> None:
    failed = h.recovery().completion_for(_record(error="x" * 3000), outcome=RunOutcome.FAILED)
    stopped = h.recovery().completion_for(_record(error="halt"), outcome=RunOutcome.STOPPED)
    late = h.recovery().completion_for(_record(created_at=h.clock.value + 50))

    assert failed.error == "x" * 2000
    assert json.loads(failed.payload_json)["user_stopped"] is False
    assert json.loads(stopped.payload_json)["user_stopped"] is True
    assert json.loads(stopped.payload_json)["error"] == "halt"
    assert json.loads(late.payload_json)["elapsed"] == 0.0
    assert json.loads(late.payload_json)["result_truncated"] is False


def test_completion_truncates_long_tasks() -> None:
    harness = Harness()
    completion = harness.recovery().completion_for(_record(task="t" * 5000))

    assert len(json.loads(completion.payload_json)["task"]) == 1000


@pytest.mark.asyncio
async def test_expired_run_is_interrupted_and_its_event_delivered(h: Harness) -> None:
    run_id = await h.running_run()
    h.expire()

    report = await h.recovery().reconcile()

    assert report == RecoveryReport(interrupted=1, delivered=1)
    record = await h.run(run_id)
    assert record.observed_state is ObservedState.TERMINAL
    assert record.outcome is RunOutcome.INTERRUPTED
    assert [e.run_id for e in h.delivered] == [run_id]
    assert json.loads(h.delivered[0].payload_json)["error"] == "interrupted by gateway restart"
    assert h.delivered[0].status is DeliveryState.CLAIMED
    assert h.terminated == []


@pytest.mark.asyncio
async def test_unexpired_runs_are_left_alone_and_reconcile_is_idempotent(h: Harness) -> None:
    run_id = await h.running_run()
    recovery = h.recovery()

    assert await recovery.reconcile() == RecoveryReport()
    assert (await h.run(run_id)).outcome is None

    h.expire()
    assert (await recovery.reconcile()).interrupted == 1
    assert await recovery.reconcile() == RecoveryReport()
    assert len(h.delivered) == 1


@pytest.mark.asyncio
async def test_excluded_runs_are_not_recovered(h: Harness) -> None:
    kept = await h.running_run(1)
    other = await h.running_run(2)
    h.expire()

    report = await h.recovery().reconcile(exclude_run_ids=frozenset({kept}))

    assert report.interrupted == 1
    assert (await h.run(kept)).outcome is None
    assert (await h.run(other)).outcome is RunOutcome.INTERRUPTED


@pytest.mark.asyncio
async def test_legacy_import_report_is_folded_into_the_recovery_report(h: Harness) -> None:
    importer = FakeImporter(LegacyImportReport(imported=3, existing=2, corrupt=1))

    report = await h.recovery().reconcile(importer=importer)  # type: ignore[arg-type]

    assert importer.calls == 1
    assert report == RecoveryReport(imported=3, existing=2, corrupt=1)


@pytest.mark.asyncio
async def test_every_expired_run_is_recovered_across_claim_batches(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(recovery_module, "_RECOVERY_BATCH_SIZE", 2)
    for n in (1, 2, 3, 4, 5):
        await h.running_run(n)
    h.expire()

    report = await h.recovery().reconcile()

    assert report.interrupted == 5
    assert report.delivered == 5
    for n in (1, 2, 3, 4, 5):
        assert (await h.run(f"run-{n}")).outcome is RunOutcome.INTERRUPTED


@pytest.mark.asyncio
async def test_verified_live_orphan_is_audited_then_terminated_then_interrupted(
    h: Harness,
) -> None:
    run_id = await h.running_run(process=True)
    h.expire()

    report = await h.recovery().reconcile()

    assert report == RecoveryReport(interrupted=1, terminated=1, delivered=1)
    assert h.audits == [(run_id, PID)]
    assert h.terminated == [PID]
    assert (await h.run(run_id)).outcome is RunOutcome.INTERRUPTED


@pytest.mark.asyncio
async def test_dead_orphan_is_interrupted_without_a_kill(h: Harness) -> None:
    run_id = await h.running_run(process=True)
    h.alive = False
    h.expire()

    report = await h.recovery().reconcile()

    assert report.interrupted == 1 and report.terminated == 0
    assert h.audits == [] and h.terminated == []
    assert (await h.run(run_id)).outcome is RunOutcome.INTERRUPTED


@pytest.mark.asyncio
async def test_unowned_or_pidless_runs_are_never_killed(h: Harness) -> None:
    run_id = await h.running_run()
    h.expire()
    recovery = h.recovery()

    record = await h.run(run_id)
    assert await recovery._verified_live_process(record) == (None, False)

    pid_one = _record(process_owned=True, process_id=1, process_start_id=START_ID)
    assert await recovery._verified_live_process(pid_one) == (None, False)
    unowned = _record(process_owned=False, process_id=PID, process_start_id=START_ID)
    assert await recovery._verified_live_process(unowned) == (None, False)


@pytest.mark.asyncio
async def test_live_process_without_a_recorded_start_id_is_unverified(h: Harness) -> None:
    record = _record(process_owned=True, process_id=PID, process_start_id="")

    assert await h.recovery()._verified_live_process(record) == (None, True)
    h.alive = False
    assert await h.recovery()._verified_live_process(record) == (None, False)


@pytest.mark.asyncio
@pytest.mark.parametrize("current", [None, "start-reused-pid"])
async def test_pid_reuse_is_not_mistaken_for_the_orphan(
    h: Harness, current: str | None, caplog: pytest.LogCaptureFixture
) -> None:
    run_id = await h.running_run(process=True)
    h.identity = current
    h.expire()

    report = await h.recovery().reconcile()

    assert report == RecoveryReport()
    assert h.terminated == []
    assert (await h.run(run_id)).outcome is None
    assert "identity is unverified" in caplog.text


@pytest.mark.asyncio
async def test_failed_audit_blocks_the_kill_and_the_interruption(
    h: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    run_id = await h.running_run(process=True)
    h.audit_error = OSError("audit log unwritable")
    h.expire()

    report = await h.recovery().reconcile()

    assert report == RecoveryReport()
    assert h.terminated == []
    assert (await h.run(run_id)).outcome is None
    assert "SEL audit blocked orphan termination" in caplog.text


@pytest.mark.asyncio
async def test_terminator_reporting_identity_change_skips_the_run(
    h: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    run_id = await h.running_run(process=True)
    h.terminate_result = False
    h.expire()

    report = await h.recovery().reconcile()

    assert report == RecoveryReport()
    assert h.terminated == [PID]
    assert (await h.run(run_id)).outcome is None
    assert "identity changed before termination" in caplog.text


@pytest.mark.asyncio
async def test_orphan_that_vanished_during_termination_still_gets_interrupted(
    h: Harness,
) -> None:
    run_id = await h.running_run(process=True)
    h.terminate_error = ProcessLookupError()
    h.expire()

    report = await h.recovery().reconcile()

    assert report.interrupted == 1 and report.terminated == 0
    assert (await h.run(run_id)).outcome is RunOutcome.INTERRUPTED


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [PermissionError("denied"), ValueError("bad pid")])
async def test_termination_failure_keeps_the_run_for_a_later_pass(
    h: Harness, error: BaseException, caplog: pytest.LogCaptureFixture
) -> None:
    run_id = await h.running_run(process=True)
    h.terminate_error = error
    h.expire()

    report = await h.recovery().reconcile()

    assert report == RecoveryReport()
    assert (await h.run(run_id)).outcome is None
    assert "Failed to terminate verified orphan process" in caplog.text


@pytest.mark.asyncio
async def test_default_posix_terminator_is_refused_because_it_cannot_pin_identity(
    h: Harness, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(recovery_module.platform_compat, "IS_WINDOWS", False)
    run_id = await h.running_run(process=True)
    h.expire()

    report = await h.recovery(terminate_process=None).reconcile()

    assert report == RecoveryReport()
    assert h.audits == []
    assert (await h.run(run_id)).outcome is None
    assert "cannot be identity-pinned" in caplog.text


@pytest.mark.asyncio
async def test_windows_default_terminator_kills_through_the_pinned_helper(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[int, str, int]] = []

    def pinned(pid: int, start_id: str, sig: int) -> bool:
        calls.append((pid, start_id, sig))
        return True

    monkeypatch.setattr(recovery_module.platform_compat, "IS_WINDOWS", True)
    monkeypatch.setattr(recovery_module.platform_compat, "kill_process_tree_pinned", pinned)
    run_id = await h.running_run(process=True)
    h.expire()

    report = await h.recovery(terminate_process=None).reconcile()

    assert report == RecoveryReport(interrupted=1, terminated=1, delivered=1)
    assert calls == [(PID, START_ID, recovery_module.platform_compat.SIGKILL)]
    assert (await h.run(run_id)).outcome is RunOutcome.INTERRUPTED


def test_orphan_kill_audit_is_written_as_a_critical_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logged: list[dict[str, object]] = []

    class FakeSel:
        def log_tool_invocation(self, **kwargs: object) -> None:
            logged.append(kwargs)

    monkeypatch.setattr(recovery_module, "sel", lambda: FakeSel())

    recovery_module._audit_orphan_termination("run-9", 77)

    assert logged == [
        {
            "session_key": "subagent:run-9",
            "source": "subagent",
            "tool_name": "orphan_reconcile_kill",
            "outcome": "kill_authorized",
            "metadata": {"subagent_id": "run-9", "pid": 77},
            "critical": True,
        }
    ]


def test_recovery_generates_an_owner_and_clamps_the_lease() -> None:
    harness = Harness()
    delivery = OutboxDeliveryAdapter(harness.coordinator, harness.destination)

    recovery = RunRecovery(harness.coordinator, delivery, lease_seconds=0.0)

    assert recovery._owner_id.startswith("recovery:")
    assert recovery._lease_seconds == 1.0

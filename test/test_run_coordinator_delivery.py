"""Fenced outbox delivery: claim, deliver, acknowledge, retry and re-claim."""

from __future__ import annotations

import asyncio

import pytest

from kiro_crew.run_coordinator import (
    CommandOperation,
    DeliveryFence,
    DeliveryState,
    MemoryRunCoordinator,
    OutboxEvent,
    OwnerLease,
    RunCompletion,
    RunOutcome,
    SubmitRun,
)
from kiro_crew.run_coordinator.delivery import OutboxDeliveryAdapter

LEASE = 60.0


class FakeClock:
    def __init__(self, value: float = 1000.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


class FlakyCoordinator(MemoryRunCoordinator):
    """Memory coordinator whose delivery calls can be made to fail on demand."""

    def __init__(self, **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self.mark_failures: list[BaseException] = []
        self.mark_calls = 0
        self.refuse_ack_claims = False

    async def mark_delivered(self, fence: DeliveryFence):  # type: ignore[no-untyped-def]
        self.mark_calls += 1
        if self.mark_failures:
            raise self.mark_failures.pop(0)
        return await super().mark_delivered(fence)

    async def claim_outbox(  # type: ignore[no-untyped-def]
        self, owner, limit, event_id="", acknowledgement=False
    ):
        if acknowledgement and self.refuse_ack_claims:
            return []
        return await super().claim_outbox(owner, limit, event_id, acknowledgement)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def coordinator(clock: FakeClock) -> FlakyCoordinator:
    counter = iter(range(1, 100))
    return FlakyCoordinator(clock=clock, id_factory=lambda: f"event-{next(counter)}")


async def _terminal_run(coordinator: MemoryRunCoordinator, clock: FakeClock, n: int = 1) -> str:
    """Drive run ``n`` to a terminal state so its outbox event exists."""

    await coordinator.submit(
        SubmitRun(
            run_id=f"run-{n}",
            command_id=f"command-{n}",
            idempotency_key=f"key-{n}",
            payload_json="{}",
            payload_hash=f"hash-{n}",
            parent_session="dashboard:parent",
            agent="researcher",
            task="compare",
            conversation_key="",
            operation=CommandOperation.SPAWN,
            accepted=True,
            rejection_reason="",
        )
    )
    claim = await coordinator.claim_command(
        f"command-{n}", OwnerLease("admission", clock.value + 10)
    )
    assert claim is not None and claim.fence is not None and claim.run is not None
    started = await coordinator.mark_starting(claim.command, claim.fence, claim.run.version)
    assert started.value is not None
    done = await coordinator.complete(
        RunCompletion(
            run_id=f"run-{n}",
            outcome=RunOutcome.COMPLETED,
            result_path="",
            error="",
            event_type="subagent_completion",
            destination="dashboard:parent",
            payload_json='{"n":%d}' % n,
            terminal_at=clock.value,
        ),
        claim.fence,
        started.value.version,
    )
    assert done.value is not None
    return done.value.event_id


def _adapter(
    coordinator: MemoryRunCoordinator,
    clock: FakeClock,
    destination,  # type: ignore[no-untyped-def]
    **kwargs: float,
) -> OutboxDeliveryAdapter:
    kwargs.setdefault("lease_seconds", LEASE)
    kwargs.setdefault("retry_base_seconds", 0.0)
    return OutboxDeliveryAdapter(
        coordinator, destination, owner_id="drainer", clock=clock, **kwargs
    )


async def _event(coordinator: MemoryRunCoordinator, event_id: str) -> OutboxEvent:
    async with coordinator._lock:
        return coordinator._outbox[event_id]


@pytest.mark.asyncio
async def test_accepted_event_is_marked_delivered_and_reported(
    coordinator: FlakyCoordinator, clock: FakeClock
) -> None:
    event_id = await _terminal_run(coordinator, clock)
    seen: list[OutboxEvent] = []

    async def destination(event: OutboxEvent) -> bool:
        seen.append(event)
        return True

    adapter = _adapter(coordinator, clock, destination)
    attempts = await adapter.drain_once()

    assert [(a.event_id, a.status) for a in attempts] == [(event_id, DeliveryState.DELIVERED)]
    assert [e.event_id for e in seen] == [event_id]
    assert seen[0].status is DeliveryState.CLAIMED
    assert seen[0].claim_owner == "drainer"
    assert (await _event(coordinator, event_id)).status is DeliveryState.DELIVERED
    assert await adapter.drain_once() == []


@pytest.mark.asyncio
async def test_nonpositive_limit_and_empty_outbox_deliver_nothing(
    coordinator: FlakyCoordinator, clock: FakeClock
) -> None:
    calls: list[str] = []

    async def destination(event: OutboxEvent) -> bool:
        calls.append(event.event_id)
        return True

    adapter = _adapter(coordinator, clock, destination)
    event_id = await _terminal_run(coordinator, clock)

    assert await adapter.drain_once(limit=0) == []
    assert await adapter.drain_once(limit=-3) == []
    assert calls == []
    assert (await _event(coordinator, event_id)).status is DeliveryState.PENDING
    assert [a.event_id for a in await adapter.drain_once()] == [event_id]
    assert await adapter.drain_once() == []


@pytest.mark.asyncio
async def test_drain_respects_limit_and_event_id_filter(
    coordinator: FlakyCoordinator, clock: FakeClock
) -> None:
    first = await _terminal_run(coordinator, clock, 1)
    clock.value += 1
    second = await _terminal_run(coordinator, clock, 2)
    clock.value += 1
    third = await _terminal_run(coordinator, clock, 3)
    delivered: list[str] = []

    async def destination(event: OutboxEvent) -> bool:
        delivered.append(event.event_id)
        return True

    adapter = _adapter(coordinator, clock, destination)

    assert [a.event_id for a in await adapter.drain_once(event_id=second)] == [second]
    assert [a.event_id for a in await adapter.drain_once(limit=1)] == [first]
    assert [a.event_id for a in await adapter.drain_once(event_id="missing")] == []
    assert [a.event_id for a in await adapter.drain_once()] == [third]
    assert delivered == [second, first, third]


@pytest.mark.asyncio
async def test_deferred_event_waits_a_lease_window_then_acknowledges_by_identity(
    coordinator: FlakyCoordinator, clock: FakeClock
) -> None:
    event_id = await _terminal_run(coordinator, clock)
    calls = 0

    async def destination(event: OutboxEvent) -> bool:
        nonlocal calls
        calls += 1
        return False

    adapter = _adapter(coordinator, clock, destination)
    attempts = await adapter.drain_once()

    assert [(a.event_id, a.status) for a in attempts] == [(event_id, DeliveryState.PENDING)]
    released = await _event(coordinator, event_id)
    assert released.available_at == clock.value + LEASE
    assert await adapter.drain_once() == []
    assert calls == 1

    acked = await adapter.acknowledge(event_id)
    assert acked is not None and acked.status is DeliveryState.DELIVERED
    assert (await _event(coordinator, event_id)).status is DeliveryState.DELIVERED
    clock.value += LEASE + 1
    assert await adapter.drain_once() == []
    assert calls == 1


@pytest.mark.asyncio
async def test_acknowledge_unknown_event_returns_none(
    coordinator: FlakyCoordinator, clock: FakeClock
) -> None:
    async def destination(event: OutboxEvent) -> bool:
        return True

    adapter = _adapter(coordinator, clock, destination)

    assert await adapter.acknowledge("event-404") is None


@pytest.mark.asyncio
async def test_acknowledge_during_delivery_uses_the_live_fence(
    coordinator: FlakyCoordinator, clock: FakeClock
) -> None:
    event_id = await _terminal_run(coordinator, clock)
    inner: list[OutboxEvent | None] = []
    holder: dict[str, OutboxDeliveryAdapter] = {}

    async def destination(event: OutboxEvent) -> bool:
        inner.append(await holder["adapter"].acknowledge(event.event_id))
        return False

    adapter = _adapter(coordinator, clock, destination)
    holder["adapter"] = adapter
    await adapter.drain_once()

    assert inner[0] is not None and inner[0].status is DeliveryState.DELIVERED
    assert (await _event(coordinator, event_id)).status is DeliveryState.DELIVERED
    assert adapter._inflight == {}


@pytest.mark.asyncio
async def test_acknowledge_reclaims_when_the_captured_fence_went_stale(
    coordinator: FlakyCoordinator, clock: FakeClock
) -> None:
    event_id = await _terminal_run(coordinator, clock)
    holder: dict[str, OutboxDeliveryAdapter] = {}
    inner: list[OutboxEvent | None] = []

    async def destination(event: OutboxEvent) -> bool:
        clock.value += LEASE + 1  # the claim expires while the consumer works
        inner.append(await holder["adapter"].acknowledge(event.event_id))
        return False

    adapter = _adapter(coordinator, clock, destination)
    holder["adapter"] = adapter
    await adapter.drain_once()

    assert inner[0] is not None and inner[0].status is DeliveryState.DELIVERED
    assert (await _event(coordinator, event_id)).status is DeliveryState.DELIVERED


@pytest.mark.asyncio
async def test_acknowledge_returns_none_when_reclaim_is_refused(
    coordinator: FlakyCoordinator, clock: FakeClock
) -> None:
    await _terminal_run(coordinator, clock)
    holder: dict[str, OutboxDeliveryAdapter] = {}
    inner: list[OutboxEvent | None] = []

    async def destination(event: OutboxEvent) -> bool:
        clock.value += LEASE + 1
        coordinator.refuse_ack_claims = True
        inner.append(await holder["adapter"].acknowledge(event.event_id))
        return False

    adapter = _adapter(coordinator, clock, destination)
    holder["adapter"] = adapter
    await adapter.drain_once(limit=1)

    assert inner == [None]


@pytest.mark.asyncio
async def test_failed_destination_is_released_with_exponential_backoff(
    coordinator: FlakyCoordinator, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    event_id = await _terminal_run(coordinator, clock)

    async def destination(event: OutboxEvent) -> bool:
        raise RuntimeError("destination down")

    adapter = _adapter(coordinator, clock, destination, retry_base_seconds=2.0)

    first = await adapter.drain_once()
    assert [(a.event_id, a.status) for a in first] == [(event_id, DeliveryState.PENDING)]
    assert (await _event(coordinator, event_id)).available_at == clock.value + 2.0
    assert "Outbox delivery failed" in caplog.text
    assert await adapter.drain_once() == []

    clock.value += 2.0
    await adapter.drain_once()
    assert (await _event(coordinator, event_id)).available_at == clock.value + 4.0
    assert adapter._inflight == {}


@pytest.mark.asyncio
async def test_backoff_is_capped_at_the_retry_ceiling(
    coordinator: FlakyCoordinator, clock: FakeClock
) -> None:
    event_id = await _terminal_run(coordinator, clock)

    async def destination(event: OutboxEvent) -> bool:
        raise RuntimeError("down")

    adapter = _adapter(
        coordinator, clock, destination, retry_base_seconds=10.0, retry_max_seconds=25.0
    )
    for _ in range(4):
        await adapter.drain_once()
        clock.value += 1000.0

    assert adapter._retry_at(70) == clock.value + 25.0
    assert (await _event(coordinator, event_id)).attempts == 4


@pytest.mark.asyncio
async def test_cancelled_destination_releases_the_claim_and_propagates(
    coordinator: FlakyCoordinator, clock: FakeClock
) -> None:
    event_id = await _terminal_run(coordinator, clock)

    async def destination(event: OutboxEvent) -> bool:
        raise asyncio.CancelledError

    adapter = _adapter(coordinator, clock, destination)
    with pytest.raises(asyncio.CancelledError):
        await adapter.drain_once()

    released = await _event(coordinator, event_id)
    assert released.status is DeliveryState.PENDING
    assert released.claim_owner == ""
    assert adapter._inflight == {}


@pytest.mark.asyncio
async def test_transient_ack_failure_is_retried_without_redelivering(
    coordinator: FlakyCoordinator, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    event_id = await _terminal_run(coordinator, clock)
    calls = 0

    async def destination(event: OutboxEvent) -> bool:
        nonlocal calls
        calls += 1
        return True

    coordinator.mark_failures = [RuntimeError("db busy"), RuntimeError("db busy")]
    adapter = _adapter(coordinator, clock, destination)
    attempts = await adapter.drain_once()

    assert [(a.event_id, a.status) for a in attempts] == [(event_id, DeliveryState.DELIVERED)]
    assert calls == 1
    assert coordinator.mark_calls == 3
    assert "Outbox acknowledgement failed" in caplog.text
    assert adapter._accepted == set()


@pytest.mark.asyncio
async def test_interrupted_ack_does_not_deliver_the_event_twice(
    coordinator: FlakyCoordinator, clock: FakeClock
) -> None:
    event_id = await _terminal_run(coordinator, clock)
    calls = 0

    async def destination(event: OutboxEvent) -> bool:
        nonlocal calls
        calls += 1
        return True

    coordinator.mark_failures = [asyncio.CancelledError()]
    adapter = _adapter(coordinator, clock, destination)
    with pytest.raises(asyncio.CancelledError):
        await adapter.drain_once()
    assert event_id in adapter._accepted
    assert (await _event(coordinator, event_id)).status is DeliveryState.CLAIMED

    clock.value += LEASE + 1  # the abandoned claim expires
    attempts = await adapter.drain_once()

    assert [(a.event_id, a.status) for a in attempts] == [(event_id, DeliveryState.DELIVERED)]
    assert calls == 1
    assert adapter._accepted == set()


@pytest.mark.asyncio
async def test_ack_after_lease_expiry_reclaims_the_event_and_settles(
    coordinator: FlakyCoordinator, clock: FakeClock
) -> None:
    event_id = await _terminal_run(coordinator, clock)
    calls = 0

    async def destination(event: OutboxEvent) -> bool:
        nonlocal calls
        calls += 1
        clock.value += LEASE + 1  # the claim lapses while the destination works
        return True

    adapter = _adapter(coordinator, clock, destination)
    attempts = await adapter.drain_once()

    assert [(a.event_id, a.status) for a in attempts] == [(event_id, DeliveryState.DELIVERED)]
    assert calls == 1
    delivered = await _event(coordinator, event_id)
    assert delivered.status is DeliveryState.DELIVERED
    assert delivered.claim_epoch == 2
    assert adapter._inflight == {}


@pytest.mark.asyncio
async def test_ack_with_refused_reclaim_reports_nothing_and_keeps_the_fence(
    coordinator: FlakyCoordinator, clock: FakeClock
) -> None:
    event_id = await _terminal_run(coordinator, clock)

    async def destination(event: OutboxEvent) -> bool:
        clock.value += LEASE + 1
        coordinator.refuse_ack_claims = True
        return True

    adapter = _adapter(coordinator, clock, destination)
    attempts = await adapter.drain_once(limit=1)

    assert attempts == []
    assert event_id in adapter._accepted
    assert event_id in adapter._inflight
    assert (await _event(coordinator, event_id)).status is not DeliveryState.DELIVERED


def test_adapter_clamps_lease_and_retry_bounds_and_generates_an_owner() -> None:
    async def destination(event: OutboxEvent) -> bool:
        return True

    adapter = OutboxDeliveryAdapter(
        MemoryRunCoordinator(),
        destination,
        lease_seconds=0.0,
        retry_base_seconds=-5.0,
        retry_max_seconds=-1.0,
    )

    assert adapter._owner_id.startswith("delivery:")
    assert adapter._lease_seconds == 1.0
    assert adapter._retry_base_seconds == 0.0
    assert adapter._retry_max_seconds == 0.0
    assert OutboxDeliveryAdapter(MemoryRunCoordinator(), destination)._owner_id != adapter._owner_id

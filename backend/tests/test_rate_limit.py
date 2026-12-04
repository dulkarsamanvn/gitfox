"""Sliding-window limiter behavior with a controlled clock."""

from app.services import rate_limit
from app.services.rate_limit import SlidingWindowLimiter, retry_after


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_allows_up_to_the_limit_then_reports_the_wait() -> None:
    clock = Clock()
    limiter = SlidingWindowLimiter(2, 60, clock)
    assert limiter.acquire("a") is None
    clock.now += 10
    assert limiter.acquire("a") is None
    clock.now += 5
    assert limiter.acquire("a") == 45  # The first hit expires 60s after it was made.
    assert limiter.acquire("b") is None  # Other clients are independent.


def test_window_slides() -> None:
    clock = Clock()
    limiter = SlidingWindowLimiter(1, 60, clock)
    assert limiter.acquire("a") is None
    clock.now += 59.9
    assert limiter.acquire("a") is not None
    clock.now += 0.1
    assert limiter.acquire("a") is None


def test_refund_returns_a_slot() -> None:
    limiter = SlidingWindowLimiter(1, 60, Clock())
    assert limiter.acquire("a") is None
    limiter.refund("a")
    assert limiter.acquire("a") is None
    limiter.refund("missing")  # No error for unknown clients.


def test_key_count_is_bounded(monkeypatch) -> None:
    monkeypatch.setattr(rate_limit, "_MAX_KEYS", 3)
    clock = Clock()
    limiter = SlidingWindowLimiter(1, 60, clock)
    for key in "abc":
        assert limiter.acquire(key) is None
    assert limiter.acquire("d") == 60  # Full of active clients: refuse new ones.
    clock.now += 61
    assert limiter.acquire("d") is None  # Expired clients are dropped first.


def test_retry_after_is_a_whole_number_of_seconds() -> None:
    assert retry_after(0) == "1"
    assert retry_after(44.2) == "45"

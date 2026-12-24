import pytest
from conftest import FakeClock, RecordingSleep, make_sleep

from olxscraper.policy import RateLimiter, RetryTransport, TTLCache


@pytest.mark.asyncio
async def test_rate_limiter_enforces_min_interval():
    clock = FakeClock()
    sleeper = RecordingSleep()
    rl = RateLimiter(1.0, sleep=sleeper, clock=clock, jitter=0.0)
    await rl.acquire(); await rl.acquire(); await rl.acquire()
    assert sleeper.calls == [1.0, 1.0]


@pytest.mark.asyncio
async def test_rate_limiter_no_wait_when_clock_advanced():
    clock = FakeClock()
    sleeper = RecordingSleep()
    rl = RateLimiter(1.0, sleep=sleeper, clock=clock, jitter=0.0)
    await rl.acquire()
    clock.advance(5)
    await rl.acquire()
    assert sleeper.calls == []


def test_ttl_cache_expiry():
    clock = FakeClock()
    c = TTLCache(10, clock=clock)
    c.set("k", 1)
    assert c.get("k") == 1
    clock.advance(10.001)
    assert c.get("k") is None


@pytest.mark.asyncio
async def test_retry_gives_up_on_permanent_error():
    calls = {"n": 0}
    def boom():
        calls["n"] += 1
        raise ValueError("permanent")
    clock = FakeClock()
    rt = RetryTransport(max_attempts=3, is_transient=lambda e: isinstance(e, KeyError),
                        sleep=make_sleep(clock))
    with pytest.raises(ValueError):
        await rt.run(boom)
    assert calls["n"] == 1


def test_policy_keeps_the_dead_retry_status_hint_deleted():
    """RETRY_STATUS_HINT = "429/5xx" was unused AND actively wrong: the retry buffer is
    driven by service._is_transient, which retries ONLY 429 (a 5xx just advances the route
    chain, it is never retried by the service). The constant masqueraded as a source of
    truth, so it was deleted (T-A4 §4) — this guard keeps it gone and re-adds a red test if
    someone resurrects the misleading string."""
    import olxscraper.policy as policy_mod
    assert not hasattr(policy_mod, "RETRY_STATUS_HINT")

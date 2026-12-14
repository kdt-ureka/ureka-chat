import asyncio
from socket import gaierror

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

import app.worker as worker
from app.config import Settings


class StopLoop(Exception):
    pass


def run_loop(monkeypatch, *, jobs, poll=0.5, interval=5.0, maintenance_duration=0.0, maintenance_errors=()):
    now = [0.0]
    maintenance_at, sleeps, claims = [], [], []

    async def maintenance():
        maintenance_at.append(now[0])
        if len(maintenance_at) <= len(maintenance_errors):
            raise maintenance_errors[len(maintenance_at) - 1]
        now[0] += maintenance_duration

    async def run_once(app):
        claims.append(now[0])
        if len(claims) > len(jobs):
            raise StopLoop
        busy = jobs[len(claims) - 1]
        if isinstance(busy, Exception):
            raise busy
        if busy:
            now[0] += 0.25
        return busy

    async def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(worker, "maintenance", maintenance)
    monkeypatch.setattr(worker, "run_once", run_once)
    monkeypatch.setattr(worker.asyncio, "sleep", sleep)

    # The real loop uses its event loop's monotonic clock, never wall time.
    async def execute():
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "time", lambda: now[0])
        # Startup reads the environment-backed settings once.
        monkeypatch.setenv("CHAT_WORKER_POLL_INTERVAL_SECONDS", str(poll))
        monkeypatch.setenv("CHAT_WORKER_MAINTENANCE_INTERVAL_SECONDS", str(interval))
        from app.config import get_settings

        get_settings.cache_clear()
        try:
            await worker.main()
        except StopLoop:
            pass
        finally:
            get_settings.cache_clear()

    asyncio.run(execute())
    return maintenance_at, sleeps, claims


def test_idle_loop_separates_maintenance_from_polling(monkeypatch):
    maintenance, sleeps, _ = run_loop(monkeypatch, jobs=[False] * 11)
    assert sleeps == [0.5] * 11, "WORKER-IDLE-INTERVAL"
    assert maintenance == [0.0, 5.0], "WORKER-MAINTENANCE-CADENCE"


def test_busy_loop_does_not_sleep_and_still_maintains(monkeypatch):
    maintenance, sleeps, claims = run_loop(monkeypatch, jobs=[True] * 21)
    assert not sleeps, "WORKER-BUSY-NO-SLEEP"
    assert len(claims) == 22
    assert maintenance == [0.0, 5.0], "WORKER-BUSY-MAINTENANCE"


def test_custom_intervals_are_used(monkeypatch):
    maintenance, sleeps, _ = run_loop(monkeypatch, jobs=[False] * 5, poll=0.2, interval=0.8)
    assert sleeps == [0.2] * 5, "WORKER-CUSTOM-POLL"
    assert maintenance == [0.0, 0.8], "WORKER-CUSTOM-MAINTENANCE"


def test_slow_maintenance_does_not_catch_up_in_a_burst(monkeypatch):
    maintenance, _, _ = run_loop(monkeypatch, jobs=[False] * 3, maintenance_duration=8)
    assert maintenance == [0.0], "WORKER-NO-MAINTENANCE-BURST"


@pytest.mark.parametrize(
    "field", ["chat_worker_poll_interval_seconds", "chat_worker_maintenance_interval_seconds"]
)
@pytest.mark.parametrize("value", [0, -1, float("nan"), float("inf"), -float("inf")])
def test_worker_intervals_reject_nonpositive_and_nonfinite(field, value):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **{field: value})


def test_worker_interval_defaults_and_environment(monkeypatch):
    for key in ("CHAT_WORKER_POLL_INTERVAL_SECONDS", "CHAT_WORKER_MAINTENANCE_INTERVAL_SECONDS"):
        monkeypatch.delenv(key, raising=False)
    settings = Settings(_env_file=None)
    assert settings.chat_worker_poll_interval_seconds == 0.5
    assert settings.chat_worker_maintenance_interval_seconds == 5
    monkeypatch.setenv("CHAT_WORKER_POLL_INTERVAL_SECONDS", "0.25")
    monkeypatch.setenv("CHAT_WORKER_MAINTENANCE_INTERVAL_SECONDS", "10")
    settings = Settings(_env_file=None)
    assert settings.chat_worker_poll_interval_seconds == 0.25
    assert settings.chat_worker_maintenance_interval_seconds == 10


def test_connection_errors_back_off_and_reset_after_recovery(monkeypatch, caplog):
    error = OperationalError(None, None, gaierror("private DB address"))
    maintenance, sleeps, claims = run_loop(
        monkeypatch,
        maintenance_errors=[error],
        jobs=[error] * 4 + [True, error, False],
    )
    assert sleeps == [1, 2, 4, 5, 5, 1, 0.5]
    assert maintenance[:2] == [0, 1]
    assert claims[0] == 1
    assert "during maintenance (OperationalError)" in caplog.text
    assert "during poll (OperationalError)" in caplog.text
    warnings = [record.getMessage() for record in caplog.records if record.name == worker.__name__]
    assert [message.split("consecutive_failures=")[1].split(";")[0] for message in warnings] == [
        "1",
        "2",
        "3",
        "4",
        "5",
        "1",
    ]
    assert "private DB address" not in caplog.text


def test_unexpected_database_error_still_propagates(monkeypatch):
    with pytest.raises(ProgrammingError):
        run_loop(monkeypatch, jobs=[ProgrammingError(None, None, ValueError("bad SQL"))])


def test_pool_timeout_backs_off_and_resumes_polling(monkeypatch):
    error = PoolTimeoutError("pool busy")
    maintenance, sleeps, _ = run_loop(
        monkeypatch, maintenance_errors=[error], jobs=[error, True, error, False]
    )
    assert maintenance == [0.0, 1.0]
    assert sleeps == [1, 2, 1, 0.5]

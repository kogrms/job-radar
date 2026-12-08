"""Queue round-trip: enqueue a job through Redis and run it with a real arq worker in burst mode."""

from arq import create_pool
from arq.connections import RedisSettings
from arq.worker import Worker

from job_radar.config import Settings
from job_radar.worker import ping


async def test_ping_round_trip(settings: Settings) -> None:
    redis_settings = RedisSettings.from_dsn(settings.redis_url)
    pool = await create_pool(redis_settings)
    try:
        job = await pool.enqueue_job("ping")
        assert job is not None
        worker = Worker(functions=[ping], redis_settings=redis_settings, burst=True, poll_delay=0.05)
        await worker.async_run()
        await worker.close()
        assert await job.result(timeout=5) == "pong"
    finally:
        await pool.aclose()


async def test_drain_skips_when_all_slots_busy() -> None:
    """Overlapping cron drains are capped: with every slot taken a tick returns at once without draining."""
    import asyncio

    from job_radar.worker import drain_steps

    release = asyncio.Event()
    started = 0

    class SlowEngine:
        async def drain(self) -> dict[str, int]:
            nonlocal started
            started += 1
            await release.wait()
            return {"done": 1}

    ctx = {"steps": SlowEngine(), "drain_slots": asyncio.Semaphore(2)}
    running = [asyncio.create_task(drain_steps(ctx)) for _ in range(2)]
    await asyncio.sleep(0)
    assert started == 2
    assert await drain_steps(ctx) == {"busy": 1}
    assert started == 2
    release.set()
    assert await asyncio.gather(*running) == [{"done": 1}, {"done": 1}]
    assert await drain_steps(ctx) == {"done": 1}  # slots are given back

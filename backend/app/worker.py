"""Dedicated standalone background worker/scheduler process (`RUN_ROLE=worker`)."""

from __future__ import annotations

import asyncio
import signal

from app.core.tracing import init_telemetry, instrument_sqlalchemy_engines, shutdown_telemetry
from app.db.session import engine
from app.logger import logger
from app.realtime.connection_manager import broadcast
from app.services.scheduler import start_background_loops, stop_background_loops
from app.services.storage import close_shared_s3_client
from app.services.telemetry import flush_llm_usage_queue


async def run_worker() -> None:
    init_telemetry(None)
    instrument_sqlalchemy_engines(engine)
    try:
        await broadcast.connect()
    except Exception as exc:
        logger.warning("Worker running without Redis Pub/Sub (%s)", exc)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    tasks = start_background_loops("worker")
    logger.info("Wrennon dedicated worker started (%d loops active).", len(tasks))
    try:
        await stop_event.wait()
    finally:
        logger.info("Stopping Wrennon worker gracefully...")
        await stop_background_loops(tasks)
        await flush_llm_usage_queue()
        close_shared_s3_client()
        shutdown_telemetry()
        try:
            await broadcast.disconnect()
        except Exception as exc:
            logger.debug("Worker Redis Pub/Sub disconnect skipped (%s)", type(exc).__name__)


def main() -> None:
    try:
        asyncio.run(run_worker())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

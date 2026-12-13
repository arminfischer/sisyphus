"""Start the daily feed digest, scheduler, and dashboard."""

import logging
import threading
import time
from datetime import datetime, timezone

import uvicorn
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from agent.config import settings
from agent.digest import run_scheduled_digest
from agent.feeds import ensure_initial_sources, ensure_private_reddit_source
from agent.memory.db import Digest, get_session, init_db

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
)
log = logging.getLogger("sisyphus")


def _start_dashboard() -> None:
    try:
        uvicorn.run(
            "agent.dashboard.app:app",
            host="0.0.0.0",
            port=settings.dashboard_port,
            log_level="warning",
            reload=False,
        )
    except Exception:
        log.exception("Dashboard failed to start on port %s.", settings.dashboard_port)


def _has_digest_today() -> bool:
    today = datetime.now(timezone.utc).replace(
        hour=0,
        minute=0,
        second=0,
        microsecond=0,
        tzinfo=None,
    )
    with get_session() as session:
        return session.query(Digest.id).filter(Digest.created_at >= today).first() is not None


def main() -> None:
    log.info("Starting the daily feed digest")
    init_db()
    ensure_initial_sources()
    ensure_private_reddit_source()

    dashboard_thread = threading.Thread(target=_start_dashboard, daemon=True)
    dashboard_thread.start()
    log.info("Dashboard starting at http://0.0.0.0:%s", settings.dashboard_port)

    scheduler = BackgroundScheduler(timezone="UTC")
    scheduler.add_job(
        run_scheduled_digest,
        CronTrigger(hour=settings.digest_hour, minute=0),
        id="daily_digest",
        coalesce=True,
        max_instances=1,
    )
    if not _has_digest_today():
        scheduler.add_job(
            run_scheduled_digest,
            trigger="date",
            next_run_time=datetime.now(timezone.utc),
            id="initial_digest",
            coalesce=True,
            max_instances=1,
        )

    scheduler.start()
    log.info(
        "Daily digest scheduled for %02d:00 UTC; LLM budget is $%.2f/day.",
        settings.digest_hour,
        settings.llm_daily_budget_usd,
    )
    try:
        while True:
            time.sleep(1)
    except (KeyboardInterrupt, SystemExit):
        log.info("Shutting down")
        scheduler.shutdown(wait=False)


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, SystemExit):
        pass

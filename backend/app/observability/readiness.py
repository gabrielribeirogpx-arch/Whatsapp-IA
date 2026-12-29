"""Read-only probes and low-cardinality HTTP failure events."""
import logging
import time

from fastapi import APIRouter
from redis import Redis
from rq.registry import ScheduledJobRegistry
from rq.scheduler import RQScheduler
from starlette.responses import JSONResponse

from app.core.startup_checks import check_database_revision
from app.services.queue import REDIS_URL

router = APIRouter()
logger = logging.getLogger(__name__)


def _response(ready):
    return JSONResponse({"status": "ready" if ready else "unavailable"},
                        status_code=200 if ready else 503,
                        headers={"Cache-Control": "no-store"})


def _redis():
    return Redis.from_url(REDIS_URL, socket_timeout=1, socket_connect_timeout=1)


@router.get("/health/ready", include_in_schema=False)
def api_ready():
    component = "database"
    try:
        if not check_database_revision()["at_head"]:
            component = "schema"
        else:
            component = "redis"
            with _redis() as client:
                if client.ping():
                    return _response(True)
    except Exception:
        pass
    logger.warning("event=readiness_failed component=%s", component)
    return _response(False)


@router.get("/health/ready/scheduler", include_in_schema=False)
def scheduler_ready():
    """Separate from API liveness. A lease alone cannot prove job execution."""
    reason = "redis"
    try:
        with _redis() as client:
            # No registry iteration or cleanup during observation.
            pipe = client.pipeline(transaction=False)
            pipe.ttl(RQScheduler.get_locking_key("normal"))
            pipe.zcount(ScheduledJobRegistry.key_template.format("normal"), "-inf", int(time.time()) - 60)
            lease, overdue = pipe.execute()
        if lease > 0 and not overdue:
            return _response(True)
        reason = "overdue" if overdue else "lease_missing"
    except Exception:
        pass
    logger.warning("event=scheduler_unready queue=normal reason=%s", reason)
    return _response(False)


class HTTPFailureEvents:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        def record(status):
            route = getattr(scope.get("route"), "path", None)
            path = scope["path"]
            family = ("webhook" if path.startswith(("/webhook", "/api/webhook"))
                      else "api" if path.startswith("/api/") else "other")
            logger.warning("event=http_failure status=%d family=%s route=%s",
                           status, family, route or "unmatched")

        started = False

        async def observe(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                if message["status"] >= 400:
                    record(message["status"])
            await send(message)

        try:
            await self.app(scope, receive, observe)
        except Exception:
            if not started:
                record(500)
            raise

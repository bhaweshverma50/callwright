"""Wake the hosted Cloud SQL instance on demand.

Hosted topology: Postgres is a Cloud SQL instance that is stopped (activation policy ``NEVER``)
when the realtime VM powers itself off idle (deploy/vm/idle-shutdown.sh), and started again here.
When a request cannot connect to Postgres, ``db_down_handler`` asks the Cloud SQL Admin API what
the instance is doing:

* stopped: set the activation policy to ``ALWAYS`` (debounced per process) and answer 503
  ``waking_up``, which the web app's wake gate retries until the database answers;
* starting: answer 503 ``waking_up`` without another start call. Starting means policy
  ``ALWAYS`` and not ``RUNNABLE`` yet, or a start operation still running: Cloud SQL reports
  ``RUNNABLE`` minutes before Postgres accepts connections (seen on 2026-12-09), or this process
  started the instance within START_GRACE_S;
* running or unknown: the outage is something else, answer 503 ``dependency_unavailable``.

Configured with WAKE_DB_PROJECT and WAKE_DB_INSTANCE; unset means no waking (local development).
The Cloud Run service account needs ``cloudsql.instances.get`` and ``cloudsql.instances.update``
on the instance (deploy.sh setup).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Literal

import httpx
from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import InterfaceError, OperationalError

from app.core.errors import ProblemError, problem_response
from app.core.vm_waker import METADATA_TOKEN_URL, dependency_unavailable

logger = logging.getLogger("app.db_waker")

SQLADMIN_API = "https://sqladmin.googleapis.com/v1"
DB_WAKE_RETRY_AFTER_S = 30
DB_WAKE_DEBOUNCE_S = 60.0
STATUS_TTL_S = 15.0
# After this process starts the instance, connection failures count as "still starting" this long.
START_GRACE_S = 20 * 60.0
# asyncpg raises the builtin TimeoutError / ConnectionError when it cannot open a connection;
# SQLAlchemy wraps driver errors in OperationalError / InterfaceError.
DB_DOWN_ERRORS: tuple[type[Exception], ...] = (
    OperationalError,
    InterfaceError,
    ConnectionError,
    TimeoutError,
)

DbStatus = Literal["running", "starting", "stopped", "unknown"]
Clock = Callable[[], float]


class CloudSqlWaker:
    """Reads and starts one Cloud SQL instance; status is cached briefly, starts are debounced."""

    def __init__(
        self,
        project: str | None,
        instance: str | None,
        *,
        http: httpx.AsyncClient | None = None,
        clock: Clock = time.monotonic,
        debounce_s: float = DB_WAKE_DEBOUNCE_S,
    ) -> None:
        self.project, self.instance = project, instance
        self._http = http
        self._clock = clock
        self._debounce_s = debounce_s
        self._status: DbStatus = "unknown"
        self._status_at: float | None = None
        self._last_start: float | None = None
        self._task: asyncio.Task[None] | None = None
        self.starts = 0

    @property
    def configured(self) -> bool:
        return bool(self.project and self.instance)

    @property
    def _url(self) -> str:
        return f"{SQLADMIN_API}/projects/{self.project}/instances/{self.instance}"

    async def _call(
        self, method: str, json: dict[str, object] | None = None, *, url: str | None = None
    ) -> httpx.Response:
        client = self._http or httpx.AsyncClient(timeout=10.0)
        try:
            token = await client.get(METADATA_TOKEN_URL, headers={"Metadata-Flavor": "Google"})
            token.raise_for_status()
            headers = {"Authorization": f"Bearer {token.json()['access_token']}"}
            return await client.request(method, url or self._url, headers=headers, json=json)
        finally:
            if self._http is None:
                await client.aclose()

    async def status(self) -> DbStatus:
        if not self.configured:
            return "unknown"
        now = self._clock()
        if self._status_at is not None and now - self._status_at < STATUS_TTL_S:
            return self._status
        status: DbStatus = "unknown"
        try:
            response = await self._call("GET")
            response.raise_for_status()
            body = response.json()
            if body.get("settings", {}).get("activationPolicy") != "ALWAYS":
                status = "stopped"
            elif (
                body.get("state") != "RUNNABLE"
                or self._started_recently(now)
                or await self._operation_running()
            ):
                status = "starting"
            else:
                status = "running"
        except (httpx.HTTPError, KeyError, ValueError):
            logger.exception("reading Cloud SQL instance %s failed", self.instance)
        self._status, self._status_at = status, now
        return status

    def _started_recently(self, now: float) -> bool:
        return self._last_start is not None and now - self._last_start < START_GRACE_S

    async def _operation_running(self) -> bool:
        """True while an update (a start) of the instance is still pending or running."""
        url = f"{SQLADMIN_API}/projects/{self.project}/operations"
        try:
            response = await self._call("GET", url=f"{url}?instance={self.instance}&maxResults=3")
            response.raise_for_status()
            items = response.json().get("items", [])
        except (httpx.HTTPError, KeyError, ValueError):
            logger.warning("listing Cloud SQL operations for %s failed", self.instance, exc_info=True)
            return False
        return any(
            op.get("operationType") == "UPDATE" and op.get("status") in ("PENDING", "RUNNING") for op in items
        )

    def trigger(self) -> bool:
        """Schedule a start unless one is running or happened within the debounce window."""
        if not self.configured:
            return False
        now = self._clock()
        if self._task is not None and not self._task.done():
            return False
        if self._last_start is not None and now - self._last_start < self._debounce_s:
            return False
        self._last_start = now
        self._status, self._status_at = "starting", now
        self._task = asyncio.get_running_loop().create_task(self._start())
        return True

    async def _start(self) -> None:
        try:
            response = await self._call("PATCH", {"settings": {"activationPolicy": "ALWAYS"}})
            self.starts += 1
            if response.status_code >= 400:
                logger.error(
                    "starting Cloud SQL %s failed: %s %s", self.instance, response.status_code, response.text
                )
            else:
                logger.warning("database unreachable: started Cloud SQL %s", self.instance)
        except (httpx.HTTPError, KeyError, ValueError):
            logger.exception("starting Cloud SQL %s failed", self.instance)

    async def wait(self) -> None:
        if self._task is not None:
            await asyncio.gather(self._task, return_exceptions=True)

    async def aclose(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)


def db_waking_up() -> ProblemError:
    return ProblemError(
        503,
        "waking_up",
        "Starting the database",
        "Starting the database. It sleeps when nobody is using Callwright, so this can take a few minutes.",
        retry_after_s=DB_WAKE_RETRY_AFTER_S,
        headers={"Retry-After": str(DB_WAKE_RETRY_AFTER_S)},
    )


async def db_down_handler(request: Request, exc: Exception) -> JSONResponse:
    """Exception handler for failed database connections: wake a sleeping database and answer 503."""
    waker: CloudSqlWaker | None = getattr(request.app.state, "db_waker", None)
    status = await waker.status() if waker is not None else "unknown"
    if waker is not None and status == "stopped":
        waker.trigger()
    if status in ("stopped", "starting"):
        logger.info("database asleep (%s, %s); waiting for it to start", status, type(exc).__name__)
        return problem_response(db_waking_up(), request)
    # Running (or unknown) but unreachable: a real outage, or a timeout from another backing service.
    logger.warning("backing service unreachable (%s, database %s)", type(exc).__name__, status, exc_info=exc)
    return problem_response(dependency_unavailable(), request)

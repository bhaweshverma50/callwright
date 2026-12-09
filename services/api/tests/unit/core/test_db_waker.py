"""Waking a stopped Cloud SQL instance when a request cannot reach Postgres."""

from __future__ import annotations

import json
from typing import Any

import httpx
from fastapi import FastAPI
from sqlalchemy.exc import OperationalError
from starlette.requests import Request

from app.core.db_waker import SQLADMIN_API, CloudSqlWaker, db_down_handler
from app.core.vm_waker import METADATA_TOKEN_URL

INSTANCE_URL = f"{SQLADMIN_API}/projects/callwright-dev/instances/callwright-pg"


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


OPERATIONS_URL = f"{SQLADMIN_API}/projects/callwright-dev/operations"


def sqladmin(
    calls: list[httpx.Request], instance: dict[str, Any], operations: list[dict[str, Any]] | None = None
) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if str(request.url).startswith(OPERATIONS_URL):
            return httpx.Response(200, json={"items": operations or []})
        if str(request.url) == METADATA_TOKEN_URL:
            return httpx.Response(200, json={"access_token": "ya29.token"})
        if str(request.url) == INSTANCE_URL:
            if request.method == "GET":
                return httpx.Response(200, json=instance)
            return httpx.Response(200, json={"kind": "sql#operation"})
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def waker(
    calls: list[httpx.Request],
    instance: dict[str, Any],
    clock: FakeClock | None = None,
    operations: list[dict[str, Any]] | None = None,
) -> CloudSqlWaker:
    return CloudSqlWaker(
        "callwright-dev",
        "callwright-pg",
        http=sqladmin(calls, instance, operations),
        clock=clock or FakeClock(),
    )


def stopped() -> dict[str, Any]:
    return {"state": "STOPPED", "settings": {"activationPolicy": "NEVER"}}


async def test_status_reads_the_activation_policy_and_state() -> None:
    calls: list[httpx.Request] = []
    assert await waker(calls, stopped()).status() == "stopped"
    assert (
        await waker(calls, {"state": "PENDING_CREATE", "settings": {"activationPolicy": "ALWAYS"}}).status()
        == "starting"
    )
    assert (
        await waker(calls, {"state": "RUNNABLE", "settings": {"activationPolicy": "ALWAYS"}}).status()
        == "running"
    )
    assert await CloudSqlWaker(None, None).status() == "unknown"


async def test_start_patches_the_policy_once_per_debounce_window() -> None:
    calls: list[httpx.Request] = []
    clock = FakeClock()
    w = waker(calls, stopped(), clock)
    assert w.trigger() is True
    await w.wait()
    assert w.trigger() is False  # debounced
    patch = [c for c in calls if c.method == "PATCH"]
    assert len(patch) == 1
    assert patch[0].headers["Authorization"] == "Bearer ya29.token"
    assert json.loads(patch[0].content) == {"settings": {"activationPolicy": "ALWAYS"}}
    clock.now += 61
    assert w.trigger() is True
    await w.wait()


async def test_handler_wakes_a_stopped_database_and_answers_waking_up() -> None:
    calls: list[httpx.Request] = []
    app = FastAPI()
    app.state.db_waker = waker(calls, stopped())
    scope = {
        "type": "http",
        "app": app,
        "method": "GET",
        "path": "/v1/agents",
        "headers": [],
        "query_string": b"",
    }

    response = await db_down_handler(
        Request(scope), OperationalError("select 1", {}, ConnectionRefusedError())
    )
    await app.state.db_waker.wait()
    assert response.status_code == 503
    assert json.loads(bytes(response.body))["code"] == "waking_up"
    assert any(c.method == "PATCH" for c in calls)


async def test_handler_reports_a_running_database_as_unavailable() -> None:
    calls: list[httpx.Request] = []
    app = FastAPI()
    app.state.db_waker = waker(calls, {"state": "RUNNABLE", "settings": {"activationPolicy": "ALWAYS"}})
    scope = {
        "type": "http",
        "app": app,
        "method": "GET",
        "path": "/v1/agents",
        "headers": [],
        "query_string": b"",
    }

    response = await db_down_handler(
        Request(scope), OperationalError("select 1", {}, ConnectionRefusedError())
    )
    assert response.status_code == 503
    assert json.loads(bytes(response.body))["code"] == "dependency_unavailable"
    assert not any(c.method == "PATCH" for c in calls)


async def test_runnable_with_a_start_still_running_counts_as_starting() -> None:
    # Cloud SQL reports RUNNABLE minutes before Postgres accepts connections.
    calls: list[httpx.Request] = []
    runnable = {"state": "RUNNABLE", "settings": {"activationPolicy": "ALWAYS"}}
    running_op = [{"operationType": "UPDATE", "status": "RUNNING"}]
    assert await waker(calls, runnable, operations=running_op).status() == "starting"
    done_op = [{"operationType": "UPDATE", "status": "DONE"}]
    assert await waker(calls, runnable, operations=done_op).status() == "running"


async def test_a_database_this_process_started_counts_as_starting_for_a_while() -> None:
    calls: list[httpx.Request] = []
    clock = FakeClock()
    w = waker(calls, {"state": "RUNNABLE", "settings": {"activationPolicy": "ALWAYS"}}, clock)
    w.trigger()
    await w.wait()
    clock.now += 60
    assert await w.status() == "starting"
    clock.now += 20 * 60
    assert await w.status() == "running"

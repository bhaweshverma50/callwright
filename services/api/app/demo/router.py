"""Homepage playground: visitors call a demo agent from the browser without an account.

``GET /v1/public/demo`` lists the scenario keys that are switched on. It never touches Redis, so
a page view does not wake the realtime VM. ``POST /v1/public/demo-calls`` starts a browser call
to the published version of that scenario's agent in the demo workspace through 003's
``start_web_call``. Each visitor IP gets ``DEMO_CALLS_PER_HOUR`` calls that actually connected
(``connected_at`` set: the browser joined and the agent answered) in the last hour, so attempts
that die while the servers start or the agent never joins cost the visitor nothing. A looser Redis
bucket on attempts guards against spam; that Redis read is also what wakes a sleeping VM (503
``waking_up``, which the page retries). Calls are charged to the demo workspace, so its balance
caps total spend, and each agent's maximum duration caps a call.
"""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.calls.models import Call
from app.core.client_ip import client_ip
from app.core.config import Settings
from app.core.errors import ProblemError, problem_responses, too_many_requests
from app.core.rate_limit import TokenBucket
from app.sessions.router import deps_from
from app.sessions.schemas import WebCallRequest, WebCallSession
from app.sessions.service import start_web_call

router = APIRouter(tags=["demo"])

# Attempts (connected or not) per visitor per hour, as a multiple of the connected-call quota.
ATTEMPTS_PER_CALL = 5


class DemoInfo(BaseModel):
    agents: list[str]


class DemoCallRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent: str = Field(pattern=r"^[a-z0-9_-]{1,32}$")


@dataclass(frozen=True)
class DemoCaller:
    workspace_id: str
    user_id: str | None = None


def demo_agent_ids(settings: Settings) -> dict[str, str]:
    """Scenario key to agent id, in DEMO_AGENTS order; empty when the playground is off."""
    if not settings.demo_workspace_id:
        return {}
    pairs = (part.split("=", 1) for part in settings.demo_agents.split(",") if "=" in part)
    return {key.strip(): value.strip() for key, value in pairs if key.strip() and value.strip()}


@router.get("/public/demo", response_model=DemoInfo)
async def demo_info(request: Request) -> DemoInfo:
    return DemoInfo(agents=list(demo_agent_ids(request.app.state.settings)))


@router.post(
    "/public/demo-calls",
    status_code=201,
    response_model=WebCallSession,
    responses=problem_responses(402, 404, 409, 422, 429, 503),
)
async def start_demo_call(body: DemoCallRequest, request: Request) -> dict[str, Any]:
    settings = request.app.state.settings
    agent_id = demo_agent_ids(settings).get(body.agent)
    if agent_id is None:
        raise ProblemError(404, "not_found", "Not found", "This demo agent is not available.")
    per_hour = settings.demo_calls_per_hour
    ip = client_ip(request)
    attempts = per_hour * ATTEMPTS_PER_CALL
    bucket = TokenBucket(request.app.state.redis, rate_per_s=attempts / 3600, burst=attempts)
    limited = await bucket.take("demo", ip)
    if not limited.allowed:
        raise too_many_requests(
            limited.retry_after_s,
            "Too many demo call attempts this hour. Create an account to keep calling.",
        )
    visitor = _visitor_key(settings.auth_jwt_secret.get_secret_value(), ip)
    retry_after = await _connected_quota_used(request, settings.demo_workspace_id, visitor, per_hour)
    if retry_after is not None:
        raise too_many_requests(
            retry_after,
            f"That is {per_hour} demo calls this hour. Create an account to keep calling.",
        )
    request_body = WebCallRequest(
        agent_id=agent_id,
        version="published",
        metadata={"source": "homepage_playground", "demo_visitor": visitor},
    )
    return await start_web_call(
        deps_from(request), DemoCaller(workspace_id=settings.demo_workspace_id), request_body
    )


def _visitor_key(secret: str, ip: str) -> str:
    """Keyed hash of the visitor IP, so call metadata never holds the address itself."""
    return hmac.new(secret.encode(), f"demo:{ip}".encode(), hashlib.sha256).hexdigest()[:32]


async def _connected_quota_used(
    request: Request, workspace_id: str, visitor: str, per_hour: int
) -> int | None:
    """Seconds until the visitor may call again, or None while under the connected-call quota."""
    since = datetime.now(UTC) - timedelta(hours=1)
    # ponytail: unindexed metadata filter, fine for one demo workspace; add an expression index if it grows.
    query = (
        select(Call.connected_at)
        .where(
            Call.workspace_id == workspace_id,
            Call.metadata_["demo_visitor"].astext == visitor,
            Call.connected_at >= since,
        )
        .order_by(Call.connected_at)
    )
    async with request.app.state.db.transaction(workspace_id=workspace_id) as session:
        connected = list((await session.execute(query)).scalars())
    if len(connected) < per_hour:
        return None
    oldest = connected[len(connected) - per_hour]
    return max(1, int((oldest - since).total_seconds()) + 1)

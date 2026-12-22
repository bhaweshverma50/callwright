"""What the flows module registers with other features (plan "Dependencies").

* 002 ``flow`` snapshot resolver: every version recorded for a flow agent (saves of flow-wide
  settings, draft test calls) carries the current draft flow compiled, so a test call runs
  exactly what is on the canvas (research R16). Publish passes its own compiled block, kept as is.
* 002 ``flow`` validator: a version whose flow did not compile cannot be published.
* 002 duplicate hook: duplicating a flow agent copies its flow (a version: that version's).
* 002 restore hook: restoring a version puts its graph back on the canvas.
* 005 mock coverage hook: webhook nodes without a canned response.
* 003: flow agents may take calls now that the worker runs flows.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from app.agents import hooks as agent_hooks
from app.agents.models import Agent
from app.core.ids import new_id
from app.flows import service
from app.flows.models import Flow
from app.tools import service as tools


async def resolve_flow(ctx: agent_hooks.HookContext) -> Any:
    if ctx.agent_type != "flow" or ctx.session is None or ctx.agent_id is None:
        return None
    if isinstance(ctx.value, Mapping) and ctx.value.get("compiled"):
        return dict(ctx.value)
    return await service.compile_draft(ctx.session, ctx.agent_id, ctx.config, graph_of(ctx.config))


def validate_flow(ctx: agent_hooks.HookContext) -> agent_hooks.HookIssues:
    issues = agent_hooks.HookIssues()
    value = ctx.value
    if (
        ctx.agent_type == "flow"
        and isinstance(value, Mapping)
        and "compiled" in value
        and value["compiled"] is None
    ):
        issues.publish_blockers.append(
            {
                "pointer": "/flow",
                "code": "flow_has_errors",
                "message": "The flow has errors. Fix them in the flow builder.",
            }
        )
    return issues


def graph_of(config: Mapping[str, Any]) -> dict[str, Any] | None:
    """The graph a version config carries; None for a draft (its graph is the canvas)."""
    block = config.get("flow")
    graph = block.get("graph") if isinstance(block, Mapping) else None
    return copy.deepcopy(dict(graph)) if isinstance(graph, Mapping) else None


async def restore_flow(ctx: agent_hooks.RestoreContext) -> None:
    graph = graph_of(ctx.config)
    if graph is None:
        return
    flow = await service.replace_graph(
        ctx.session, ctx.agent, graph, user_id=ctx.user_id, allow_http_webhook=ctx.allow_http_webhook
    )
    if flow is not None and ctx.published:
        flow.last_published_version_id = ctx.version_id
        await ctx.session.flush()


async def duplicate_flow(ctx: agent_hooks.DuplicateContext) -> None:
    source = await service.flow_for_agent(ctx.session, ctx.source_agent_id)
    if source is None:
        return
    agent = await ctx.session.get(Agent, ctx.new_agent_id)
    now = datetime.now(UTC)
    copy_ = Flow(
        id=new_id("flw"),
        workspace_id=ctx.workspace_id,
        agent_id=ctx.new_agent_id,
        name=agent.name if agent is not None else source.name,
        graph=graph_of(ctx.config) or copy.deepcopy(source.graph),
        revision=1,
        last_validation={},
        created_at=now,
        updated_at=now,
    )
    if agent is not None:
        copy_.last_validation = await service.validate_graph(
            ctx.session, agent, copy_.graph, allow_http_webhook=ctx.allow_http_webhook
        )
    ctx.session.add(copy_)
    await ctx.session.flush()


def register() -> None:
    agent_hooks.register_snapshot_resolver("flow", resolve_flow)
    agent_hooks.register_validator("flow", validate_flow)
    agent_hooks.register_duplicate_hook(duplicate_flow)
    agent_hooks.register_restore_hook(restore_flow)
    tools.register_flow_mock_hook(service.webhook_nodes_without_mock)
    tools.register_flow_usage_hook(service.tool_node_usages)

"""Task rounds and dynamic transfers of a live flow: the last answer counts, a reply the session
starts early and throws away does not, and the model picks the transfer number."""

from __future__ import annotations

import asyncio
import copy
from typing import Any

import pytest

from tests.flow_support import FlowScript, RecordingControl, Rule, compiled_config, flow_llm
from tests.flow_support import run_flow_call as run_call
from tests.harness.runner import build_runtime
from worker.adapters.registry import AdapterRegistry
from worker.flow.runtime import CallwrightFlowRunner
from worker.pipeline import build_agent, plan_session
from worker.tools import transfer
from worker.tools.base import ToolResult
from worker.tools.registry import build_call_tools

pytestmark = pytest.mark.usefixtures("no_llm_prewarm")

SALES, SUPPORT = "+14155550100", "+14155550111"


async def test_the_answer_of_the_last_round_is_extracted() -> None:
    script = FlowScript(extract={"priya": {"name": "Priya"}})
    result = await run_call(
        compiled_config("task_max_rounds"), script, ["Hold on", "One second", "My name is Priya"]
    )
    assert "Thanks Priya." in result.control.said + result.replies


async def test_replies_started_early_and_discarded_do_not_use_up_rounds() -> None:
    """LiveKit runs the model on a caller line before the turn is confirmed and discards the
    run when the caller goes on speaking."""
    from livekit.agents import AgentSession, ModelSettings

    rt = build_runtime(compiled_config("task_max_rounds"), {})
    flows = CallwrightFlowRunner()
    plan = plan_session(rt, AdapterRegistry(), flows)
    control = RecordingControl()
    tools = build_call_tools(rt, control)
    agent = build_agent(plan, rt, control, tools, flows=flows)
    async with AgentSession(llm=flow_llm(FlowScript()), vad=None) as session:
        await session.start(agent)

        async def early_reply(line: str) -> None:
            ctx = agent.chat_ctx.copy()
            ctx.add_message(role="user", content=line)

            async def run() -> None:
                async for _ in agent.llm_node(ctx, [], ModelSettings()):
                    pass

            task = asyncio.ensure_future(run())
            await asyncio.wait([task], timeout=0.1)
            task.cancel()
            await asyncio.wait([task])

        before = len(control.transitions)
        for line in ("My", "My name", "My name is"):
            await early_reply(line)
        assert len(control.transitions) == before
        for line in ("My name is", "Well"):
            await session.run(user_input=line)
        await early_reply("Pri")  # the last round, not confirmed yet
        assert len(control.transitions) == before
        await session.run(user_input="Priya")
        assert len(control.transitions) > before
    await tools.aclose()


@pytest.mark.parametrize(("picked", "dialed"), [(SUPPORT, SUPPORT), ("nobody", SALES)])
async def test_the_model_picks_the_number_of_a_dynamic_transfer(
    monkeypatch: pytest.MonkeyPatch, picked: str, dialed: str
) -> None:
    config = copy.deepcopy(compiled_config("transfer_fallback"))
    config["flow"]["compiled"]["nodes"]["n_xfer0000"]["transfer"]["transfer"].update(
        routing_type="dynamic",
        number=None,
        routing_instructions=f"Sales {SALES}, support {SUPPORT}",
        allowed_numbers=[SALES, SUPPORT],
    )
    seen: list[Any] = []

    async def execute(self: Any, spec: Any, arguments: Any, ctx: Any) -> ToolResult:
        seen.append(arguments["destination"])
        await ctx.control.hang_up("call_transfer")
        return ToolResult(llm_payload="{}")

    monkeypatch.setattr(transfer.TransferExecutor, "execute", execute)
    script = FlowScript(
        rules=[Rule("person", tool="route_to_wants_a_person")], classify={"broken": picked}
    )
    await run_call(
        config,
        script,
        ["My phone is broken, get me a person"],
        runtime={"channel": "sip_inbound"},
    )
    assert seen == [dialed]

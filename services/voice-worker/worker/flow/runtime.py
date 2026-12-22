"""Flow runtime on LiveKit Agents (T059, T066, T079, T080; research R10, R12, R13).

Each conversational node (agent, task) is its own agent built like 003's ``CallwrightAgent``
(voice style instruction, pronunciation and output gain in the TTS node, 005's spoken filler
before lookups) with its own instructions, tools and, when the node overrides them, its own
LLM, TTS and STT. Transitions are parameterless function tools; calling one hands the session
to the next node's agent (the framework's handoff). Non-conversational nodes run in the
executor between handoffs: a short-lived step agent runs them in ``on_enter`` and then hands
over to the conversational node the chain lands on.

The opening (who speaks first, greeting, leading Say nodes) is part of the session plan, so
003's pre-synthesised, uninterruptible greeting path plays it at once.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

import httpx
from callwright_contract.calls import DisconnectReason
from callwright_contract.data_channel import FLOW_TOPIC
from callwright_contract.values import COMPLETE_TASK_TOOL, SCHEDULE_CALLBACK_TOOL, SET_LANGUAGE_TOOL

from worker.adapters.registry import (
    UnsupportedLanguage,
    UnsupportedVendor,
    VendorSpec,
)
from worker.agent import (
    FLOW_ENDING_INSTRUCTION,
    make_agent_class,
    resolve_llm,
    resolve_stt,
    resolve_tts,
    tts_gain_for,
)
from worker.call_behavior import STOCK_GOODBYE, ends_with_goodbye
from worker.flow import FlowComponents, llm_ops
from worker.flow import nodes as _handlers  # noqa: F401  (registers the node handlers)
from worker.flow.compiled import TaskSection, load_compiled
from worker.flow.context import (
    BackgroundSummarizer,
    Message,
    caller_lines,
    handoff,
    known_facts,
    spoken_messages,
)
from worker.flow.events import FlowEvents
from worker.flow.executor import FlowRun, WebhookResult
from worker.flow.nodes.end import generates as end_generates
from worker.flow.nodes.start import Opening, opening
from worker.flow.registry import CONVERSATIONAL, Move
from worker.flow.templating import as_text
from worker.tools import CallControl, ToolActivity
from worker.tools.base import ToolSpecView
from worker.tools.http import HttpExecutor
from worker.tools.registry import CallTools, FillerPolicy, filler_texts, simulated_http

if TYPE_CHECKING:
    from callwright_contract.protocol import RuntimeConfig

    from worker.agent import SessionPlan, TtsTextHook

log = logging.getLogger("callwright.flow")
GREETING_WAIT_S = 20.0
# The generated goodbye of an End node (B): written while the reply that took the transition
# plays, so usually no wait is heard; never more than GOODBYE_AFTER_PLAYOUT_S after it (and
# GOODBYE_TIMEOUT_S overall) before the configured or stock line is said instead.
GOODBYE_TIMEOUT_S = 4.0
GOODBYE_AFTER_PLAYOUT_S = 1.5
REPLY_PLAYOUT_WAIT_S = 30.0
TURN_CONFIRM_WAIT_S = 10.0
IGNORED = "Ignored: the call already moved to another step this turn."


@dataclass
class NodeComponents:
    """A node's own components (``llm``, ``tts``, ``stt``) and, with its own voice, the voice's
    spec and output gain for the node's plan."""

    built: dict[str, Any] = field(default_factory=dict)
    tts: VendorSpec | None = None
    tts_gain: float = 1.0


# Built-in tools of the call (005's registry) that every conversational node gets: booking a
# callback (011) and, when the claim offers more than one language, switching language (012).
# end_call is not one of them: a flow ends through its own routing (End nodes, end_call tools).
NODE_BUILTINS = frozenset({SCHEDULE_CALLBACK_TOOL, SET_LANGUAGE_TOOL})


def node_tools(base: CallTools, node: Mapping[str, Any]) -> CallTools:
    """The node's tool set: its compiled tools, the call's built-in schedule_callback and
    set_language, and knowledge search when switched on, sharing the call's executors, secrets
    and variable stores."""
    specs = [
        ToolSpecView.from_snapshot(t) for t in node.get("tools") or [] if isinstance(t, Mapping)
    ]
    own = {s.name for s in specs}
    specs += [s for s in base.specs if s.type in NODE_BUILTINS and s.name not in own]
    kb = base.kb if (node.get("kb_search") or {}).get("enabled") else None
    executors = dict(base.executors)
    if any(s.type == "http" for s in specs) and "http" not in executors and not base.ctx.simulation:
        client = httpx.AsyncClient(follow_redirects=False)
        base.clients.append(client)
        executors["http"] = HttpExecutor(client)
    fillers = FillerPolicy(
        filler_texts([*specs, *([kb] if kb else [])]),
        end_call_names=frozenset(s.name for s in specs if s.type == "end_call"),
    )
    ctx = replace(base.ctx, reply_spoke=lambda: fillers.reply_spoke)
    return CallTools(base.control, specs, executors, ctx, fillers, kb, clients=[])


class LiveFlowServices:
    """``FlowServices`` over the running ``AgentSession`` and 005's executors."""

    def __init__(self, call: FlowCall) -> None:
        self.call = call

    async def say(self, text: str, *, allow_interruptions: bool = True) -> None:
        session = self.call.session
        if session is None:
            await self.call.control.say(text, allow_interruptions=allow_interruptions)
            return
        handle = session.say(text, allow_interruptions=allow_interruptions)
        try:
            await handle
        except Exception as exc:  # the flow goes on to its next step
            log.warning("flow line not said on %s: %r", self.call.control.call_id, exc)

    def _llm(self) -> Any:
        session = self.call.session
        return getattr(session, "llm", None) if session is not None else None

    async def classify(self, instructions: str, categories: list[Mapping[str, Any]]) -> str | None:
        llm = self._llm()
        if llm is None:
            return None
        return await llm_ops.classify(llm, self.call.history(), instructions, categories)

    async def extract(self, instructions: str, schema: Mapping[str, Any]) -> dict[str, Any]:
        llm = self._llm()
        if llm is None:
            return {}
        return await llm_ops.extract(llm, self.call.history(), instructions, schema)

    async def webhook(
        self,
        node_id: str,
        request: Mapping[str, Any],
        mock_response: str | None,
        variables: Mapping[str, Any],
    ) -> WebhookResult:
        base = self.call.base_tools
        label = str(self.call.run.node(node_id).get("label") or node_id)
        spec = ToolSpecView(
            tool_id=None,
            type="http",
            name=f"webhook_{node_id}",
            description=label,
            config=dict(request),
            mock_response=mock_response,
        )
        self.call.sync_variables()
        ctx = replace(base.ctx, say=self._say_line)
        if ctx.simulation and ctx.simulated_answer is not None:
            result = await ctx.simulated_answer(spec, {}, ctx)
        elif ctx.simulation:
            result = simulated_http(spec, ctx)
        else:
            executor = base.executors.get("http")
            if executor is None:
                client = httpx.AsyncClient(follow_redirects=False)
                base.clients.append(client)
                executor = HttpExecutor(client)
                base.executors["http"] = executor
            result = await executor.execute(spec, {}, ctx)
        self.call.control.report_tool(
            ToolActivity(
                spec.name,
                arguments={},
                output=(result.output or result.llm_payload)[:2000],
                is_error=result.is_error,
                extra={
                    "tool_type": "http",
                    "flow_node_id": node_id,
                    "error_code": result.error_code,
                    **(
                        {"answer_source": result.extra["answer_source"]}
                        if "answer_source" in result.extra
                        else {}
                    ),
                },
            )
        )
        mapped = result.extra.get("mapped_variables") or {}
        return WebhookResult(ok=not result.is_error, mapped=dict(mapped), detail=result.error_code)

    async def transfer(self, node_id: str, spec: Mapping[str, Any]) -> bool:
        base = self.call.base_tools
        executor = base.executors.get("transfer_call")
        if executor is None:
            return False
        arguments: dict[str, Any] = {}
        if spec.get("routing_type") == "dynamic":
            allowed = [str(n) for n in spec.get("allowed_numbers") or []]
            picked = None
            if len(allowed) > 1:
                routing = self.call.run.render(spec.get("routing_instructions"))
                picked = await self.classify(routing, [{"name": n} for n in allowed])
            # No answer in time: the first number, as before. A wrong team can pass the caller on;
            # a transfer that never happens cannot.
            arguments["destination"] = picked or (allowed[0] if allowed else "")
        view = ToolSpecView(None, "transfer_call", f"transfer_{node_id}", "Transfer", dict(spec))
        result = await executor.execute(view, arguments, replace(base.ctx, say=self._say_line))
        return not result.is_error

    async def end(self, message: str, *, generate: bool = False) -> None:
        """Say the closing line, then hang up. ``generate``: the End node has no line of its own
        (empty or the stock default), so the agent says a goodbye that fits the call."""
        call = self.call
        if generate:
            message = await call.closing_line(message)
        else:
            await call.wait_for_reply_playout()
        if message:
            await self.say(message, allow_interruptions=False)
        await call.control.hang_up("agent_hangup")

    async def hang_up(self, reason: DisconnectReason, diagnostic: str | None = None) -> None:
        await self.call.control.hang_up(reason, diagnostic=diagnostic)

    async def _say_line(self, text: str) -> None:
        await self.say(text)


class FlowCall:
    """Everything one flow call needs across its node agents."""

    def __init__(
        self,
        runtime: RuntimeConfig,
        control: CallControl,
        plan: SessionPlan,
        *,
        extra_tools: Sequence[Any] = (),
        extra_instructions: str = "",
        on_tts_text: Callable[[str], None] | None = None,
        components: FlowComponents | None = None,
        base_tools: CallTools,
    ) -> None:
        compiled = load_compiled(runtime.config)
        self.runtime = runtime
        self.control = control
        self.plan = plan
        self.extra_tools = list(extra_tools)
        self.extra_instructions = extra_instructions
        self.on_tts_text = on_tts_text
        self.components = components
        self.compiled = compiled
        variables: dict[str, Any] = dict(runtime.variables)
        self.events = FlowEvents(
            control,
            offset_ms=control.offset_ms,
            publish=_publisher(control),
            turn_index=lambda: self.turns,
        )
        self.services = LiveFlowServices(self)
        self.run = FlowRun(
            compiled,
            self.services,
            self.events,
            variables,
            call_id=control.call_id,
        )
        self.base_tools = base_tools
        if components is not None and components.on_timing is not None:
            timing = components.on_timing
            self.run.on_engine = lambda ms: timing("engine_ms", ms)
        self.summarizer = BackgroundSummarizer(self._summarize)
        self.uses_summary = any(
            n.get("context_strategy") == "summarize" for n in compiled["nodes"].values()
        )
        self.session: Any = None
        self.current_agent: Any = None
        self.turns = 0
        self.greeting_done = asyncio.Event()
        self.opening = opening(compiled, variables)
        self._listening = False
        self._pending_llm_timing = False
        # 012: the language replies must use (set_language and the caller's saved language);
        # node agents built later keep it.
        self.reply_language: str | None = plan.reply_language
        # Components every node uses unless it overrides them (set when a turn-boundary swap
        # replaces the call's speech recognition, model or voice).
        self.default_components: dict[str, Any] = {}
        # The tool call context of the transition being taken (to wait for its reply's
        # playout) and the text of the current reply (for the generated goodbye).
        self.run_ctx: Any = None
        self.reply_text = ""
        self._goodbye: asyncio.Future[Any] | None = None
        self._goodbye_started = 0.0

    def attach(self, session: Any) -> None:
        if self.session is session:
            return
        self.session = session
        if self._listening or session is None:
            return
        self._listening = True
        session.on("conversation_item_added", self._on_item)
        session.on("metrics_collected", self._on_metrics)

    def _on_item(self, ev: Any) -> None:
        role = getattr(ev.item, "role", None)
        if role == "user":
            self.turns += 1
        elif role == "assistant":
            self.greeting_done.set()
            if self.uses_summary:
                self.summarizer.schedule(self.history())

    def _on_metrics(self, ev: Any) -> None:
        metrics = getattr(ev, "metrics", None)
        if not self._pending_llm_timing or getattr(metrics, "type", None) != "llm_metrics":
            return
        self._pending_llm_timing = False
        ttft = getattr(metrics, "ttft", None)
        if ttft is not None and self.components is not None and self.components.on_timing:
            self.components.on_timing("transition_llm_ms", round(float(ttft) * 1000))

    def history(self) -> list[Message]:
        return spoken_messages(self.session) if self.session is not None else []

    async def _summarize(self, history: Sequence[Message], previous: str | None) -> str:
        llm = getattr(self.session, "llm", None)
        if llm is None:
            return previous or ""
        return await llm_ops.summarize(llm, history, previous)

    async def wait_for_reply_playout(self) -> None:
        """Let the reply that took the current transition finish playing (its own words come
        before the End node's line and the hang-up)."""
        ctx, self.run_ctx = self.run_ctx, None
        wait = getattr(ctx, "wait_for_playout", None)
        if callable(wait):
            try:
                await asyncio.wait_for(wait(), REPLY_PLAYOUT_WAIT_S)
            except Exception as exc:  # the End node's line and the hang-up follow anyway
                log.info("reply playout not awaited on %s: %r", self.control.call_id, exc)

    def start_goodbye(self) -> None:
        """Start writing the goodbye of an End node without a line of its own, from the
        conversation so far and the reply now playing (so it is usually ready when that reply
        ends). Nothing to write when the reply already said goodbye."""
        if self._goodbye is not None:
            return
        history = self.history()
        said = self.reply_text.strip()
        if said and not (history and history[-1] == ("assistant", said)):
            history.append(("assistant", said))
        loop = asyncio.get_running_loop()
        self._goodbye_started = loop.time()
        if history and history[-1][0] == "assistant" and ends_with_goodbye(history[-1][1]):
            done: asyncio.Future[Any] = loop.create_future()
            done.set_result(None)
            self._goodbye = done
            return
        llm = getattr(self.session, "llm", None) if self.session is not None else None
        if llm is not None:
            self._goodbye = asyncio.ensure_future(
                llm_ops.goodbye(llm, history, self.reply_language, booked=self.booked_callback())
            )

    def booked_callback(self) -> str | None:
        """The time of a callback booked on this call (schedule_callback's answer), so the
        goodbye can confirm it."""
        items = getattr(getattr(self.session, "history", None), "items", None) or []
        for item in reversed(items):
            if getattr(item, "type", None) != "function_call_output":
                continue
            if getattr(item, "name", None) != SCHEDULE_CALLBACK_TOOL:
                continue
            with contextlib.suppress(ValueError, TypeError):
                answer = json.loads(str(getattr(item, "output", "") or ""))
                if isinstance(answer, dict) and answer.get("scheduled"):
                    return str(answer.get("spoken_time") or "") or None
        return None

    def cancel_goodbye(self) -> None:
        task, self._goodbye = self._goodbye, None
        if task is not None and not task.done():
            task.cancel()

    async def closing_line(self, configured: str) -> str:
        """The generated goodbye (``start_goodbye``), said after the current reply. Empty when
        that reply already said goodbye; the configured text (else the stock line) when the
        model fails, answers nothing or is not back in time."""
        fallback = configured or STOCK_GOODBYE
        self.start_goodbye()
        task, started = self._goodbye, self._goodbye_started
        self._goodbye = None
        await self.wait_for_reply_playout()
        if task is None:
            return fallback
        loop = asyncio.get_running_loop()
        budget = max(GOODBYE_AFTER_PLAYOUT_S, started + GOODBYE_TIMEOUT_S - loop.time())
        try:
            text = await asyncio.wait_for(task, budget)
        except Exception as exc:
            log.info("generated goodbye not used on %s: %r", self.control.call_id, exc)
            return fallback
        if text is None:
            return ""
        return text or fallback

    def rebuild(self, plan: SessionPlan, components: Mapping[str, Any]) -> Any:
        """A turn-boundary swap (012 set_language, FR-046 overrides): the call's plan and
        default components change, and the current node's agent is rebuilt with them, keeping
        its conversation. Returns the new agent, or None between nodes."""
        self.plan = plan
        self.reply_language = plan.reply_language
        self.default_components = {k: v for k, v in components.items() if v is not None}
        current = self.current_agent
        node_id = getattr(current, "node_id", None)
        if node_id is None:
            return None
        return flow_agent_classes()[0](
            self, node_id, initial=True, chat_ctx=current.chat_ctx, rebuild=True
        )

    def sync_variables(self) -> None:
        """Flow variables for 005's request templating (flat names only)."""
        store = self.base_tools.ctx.dynamic_variables
        for key, value in self.run.state.variables.items():
            if "." not in key:
                store[key] = as_text(value)

    def entry_agent(self) -> Any:
        started = self.run.clock()
        for source, move in self.opening.moves:
            self.run.state.transition_count += 1
            self.run.record(source, move, started)
        if self.opening.entry_node_id is not None:
            return self.agent_for(self.opening.entry_node_id, initial=True)
        if self.opening.next is not None:
            source, move = self.opening.next
            return self.step_agent(source, move, wait_for_greeting=bool(self.opening.greeting))
        return self.step_agent(None, None)

    def agent_for(self, node_id: str, *, initial: bool = False, chat_ctx: Any = None) -> Any:
        return flow_agent_classes()[0](self, node_id, initial=initial, chat_ctx=chat_ctx)

    def step_agent(
        self,
        source: str | None,
        move: Move | None,
        *,
        wait_for_greeting: bool = False,
        chat_ctx: Any = None,
    ) -> Any:
        return flow_agent_classes()[1](
            self, source, move, wait_for_greeting=wait_for_greeting, chat_ctx=chat_ctx
        )

    async def handoff_to(self, from_id: str, move: Move, chat_ctx: Any) -> Any:
        """The agent that continues the call after ``move`` (a node agent or a step agent)."""
        target = self.run.node(move.target)
        if target.get("type") in CONVERSATIONAL:
            landing = await self.run.advance(from_id, move)
            self.sync_variables()
            return self.agent_for(landing.node_id, chat_ctx=chat_ctx) if landing.node_id else None
        return self.step_agent(from_id, move, chat_ctx=chat_ctx)

    def node_chat_ctx(self, strategy: str, previous: Any) -> tuple[Any, str]:
        """Chat context and extra instructions for a node entered with ``strategy``."""
        from livekit.agents import llm as lk_llm

        if previous is None or strategy == "inherit":
            return (previous.copy() if previous is not None else None), ""
        result = handoff(
            strategy, self.history(), self.summarizer.summary, self.run.state.variables
        )
        ctx = lk_llm.ChatContext.empty()
        for role, text in result.messages:
            ctx.add_message(role="user" if role == "user" else "assistant", content=text)
        extra = known_facts(result.facts)
        if result.summary:
            extra = f"Summary of the call so far: {result.summary}"
        return ctx, extra

    def node_components(self, node: Mapping[str, Any]) -> NodeComponents:
        """The node's own LLM, TTS and STT when they differ from the call's (per-node overrides)."""
        out = NodeComponents()
        if self.components is None:
            return out
        registry = self.components.registry
        language = str(node.get("language") or self.plan.language)
        try:
            llm = resolve_llm({"llm": node.get("llm") or {}}, registry)
            if llm != self.plan.llm:
                out.built["llm"] = self.components.build(llm)
            if self.plan.language != (self.plan.agent_language or self.plan.language):
                # The call runs in the caller's language (012): the call's speech recognition
                # and voice for it win over the node's own, which are for the node's language.
                return out
            tts = resolve_tts({"tts": node.get("tts") or {}}, registry, language=language)
            if tts != self.plan.tts:
                out.built["tts"] = self.components.build(tts)
                out.tts, out.tts_gain = tts, tts_gain_for(tts, registry)
            stt, _ = resolve_stt(
                {"stt": node.get("stt") or {}},
                registry,
                self.runtime.stt_auto_rules,
                language=language,
            )
            if stt != self.plan.stt:
                out.built["stt"] = self.components.build(stt)
        except (UnsupportedVendor, UnsupportedLanguage) as exc:
            log.warning("node override not applied on %s: %s", self.control.call_id, exc)
        return out


def _publisher(control: CallControl) -> Any:
    participant = getattr(control.room, "local_participant", None)
    if participant is None:
        return None

    async def publish(data: bytes) -> None:
        await participant.publish_data(data, reliable=True, topic=FLOW_TOPIC)

    return publish


def _chunk_text(chunk: Any) -> str:
    if isinstance(chunk, str):
        return chunk
    delta = getattr(chunk, "delta", None)
    return str(getattr(delta, "content", None) or "") if delta is not None else ""


def raise_stop_response() -> None:
    """End the tool call without a follow-up reply from the model."""
    from livekit.agents.llm import StopResponse

    raise StopResponse()


_classes: tuple[type[Any], type[Any]] | None = None


def flow_agent_classes() -> tuple[type[Any], type[Any]]:
    """``(FlowNodeAgent, FlowStepAgent)``, built lazily so pure tests never import LiveKit."""
    global _classes
    if _classes is not None:
        return _classes
    base: type[Any] = make_agent_class()

    class FlowNodeAgent(base):  # type: ignore[misc]
        """One conversational node: its instructions, tools, transitions and components."""

        def __init__(
            self,
            call: FlowCall,
            node_id: str,
            *,
            initial: bool,
            chat_ctx: Any = None,
            rebuild: bool = False,
        ) -> None:
            self.call = call
            self.node_id = node_id
            self.node = call.run.node(node_id)
            self.initial = initial
            self.completed = False
            node = self.node
            strategy = "inherit" if rebuild else node["context_strategy"]
            ctx, extra = call.node_chat_ctx(strategy, chat_ctx)
            # Caller lines before this node; the ones after it are its rounds.
            self.lines_before = len(caller_lines(ctx))
            self.rounds = 0
            instructions = call.run.render(node.get("instructions"))
            self.task = TaskSection.of(node["task"]) if node.get("task") else None
            task = self.task
            if task is not None:
                fields = ", ".join(task.json_schema.get("properties", {}).keys())
                extra = "\n\n".join(
                    p
                    for p in (
                        extra,
                        f"Collect these details from the caller: {fields}. Once you have them, "
                        f"call {COMPLETE_TASK_TOOL} with the values.",
                    )
                    if p
                )
            components = call.node_components(node)
            plan = replace(call.plan, instructions=instructions, reply_language=call.reply_language)
            if components.tts is not None:
                plan = replace(plan, tts=components.tts, tts_gain=components.tts_gain)
            tools_set = node_tools(call.base_tools, node)
            tools = [*tools_set.function_tools(), *self._transition_tools(), *call.extra_tools]
            if task is not None:
                tools.append(self._task_tool(task))
            kwargs: dict[str, Any] = {**call.default_components, **components.built}
            if ctx is not None:
                kwargs["chat_ctx"] = ctx
            super().__init__(
                plan,
                tools=tools,
                on_tts_text=call.on_tts_text,
                extra_instructions="\n\n".join(p for p in (extra, call.extra_instructions) if p),
                filler_policy=tools_set.fillers,
                ending_instruction=FLOW_ENDING_INSTRUCTION,
                **kwargs,
            )

        async def set_reply_language(self, label: str) -> None:
            """012 set_language: reply in ``label`` now, and in every node after this one."""
            self.call.reply_language = label
            await super().set_reply_language(label)

        def _transition_tools(self) -> list[Any]:
            out = []
            for t in self.node.get("transitions") or []:
                name = str(t["function_name"])

                async def run(_args: dict[str, Any], ctx: Any, name: str = name) -> Any:
                    return await self._take(name, ctx)

                out.append(
                    llm_ops.raw_tool(
                        name,
                        str(t.get("description") or ""),
                        {"type": "object", "properties": {}},
                        run,
                    )
                )
            return out

        def _task_tool(self, task: TaskSection) -> Any:
            schema = dict(task.json_schema)

            async def run(args: dict[str, Any], _ctx: Any) -> Any:
                required = [str(r) for r in schema.get("required") or []]
                missing = [r for r in required if args.get(r) in (None, "")]
                if missing:
                    return f"Still missing: {', '.join(missing)}. Ask the caller for them."
                return await self._complete(args, complete=True)

            return llm_ops.raw_tool(
                COMPLETE_TASK_TOOL, "Save the collected details and continue.", schema, run
            )

        async def _take(self, function_name: str, run_ctx: Any = None) -> Any:
            call = self.call
            if not call.run.claim_turn(call.turns):
                return IGNORED
            move = call.run.transition_move(self.node_id, function_name)
            if move is None:
                return "Unknown transition."
            target = call.run.node(move.target)
            if target.get("type") == "end":
                # Speech recognition can finish "I'm getting a call." as a turn of its own
                # while the caller is still saying "Can you call me back?": do not hang up on
                # a caller who is still talking. The reply's words play first; a goodbye to
                # write is started meanwhile.
                if end_generates(target):
                    call.start_goodbye()
                call.run_ctx = run_ctx
                await call.wait_for_reply_playout()
                if not await call.control.caller_quiet():
                    call.cancel_goodbye()
                    call.run.state.turn_moved = None
                    raise_stop_response()
            call.run_ctx = run_ctx
            agent = await call.handoff_to(self.node_id, move, self.chat_ctx)
            call.run_ctx = None
            if agent is None:
                raise_stop_response()  # the call ended: no follow-up reply over the hang-up
            return agent

        async def _complete(self, values: Mapping[str, Any], *, complete: bool) -> Any:
            call = self.call
            self.completed = True
            task = self.task
            found = {k: v for k, v in values.items() if v not in (None, "")}
            variables: dict[str, Any] = {f"task_result.{k}": v for k, v in found.items()}
            variables["task_result"] = dict(found)
            if task is None or not task.success_target:
                return "There is no next step."
            if not call.run.claim_turn(call.turns) and complete:
                return IGNORED
            move = Move(
                target=task.success_target,
                trigger="success",
                edge_id=task.success_edge_id,
                variables=variables,
                note=None if complete else f"max rounds reached after {self.rounds}",
            )
            agent = await call.handoff_to(self.node_id, move, self.chat_ctx)
            if agent is None and complete:
                raise_stop_response()
            return agent if agent is not None else "The call has ended."

        async def on_enter(self) -> None:
            call = self.call
            call.attach(self.session)
            call.current_agent = self
            if self.initial:
                return
            begin = call.run.render(self.node.get("begin_message")).strip()
            if begin:
                self.session.say(begin)
            else:
                call._pending_llm_timing = True
                self.session.generate_reply()

        async def llm_node(self, chat_ctx: Any, tools: list[Any], model_settings: Any) -> Any:
            """A task node that reached its maximum caller rounds completes with what it has
            instead of replying (FR-012). LiveKit also runs this early, on a line the caller may
            still be adding to, and cancels it when they go on: rounds are therefore counted from
            the conversation, and the task completes only once the line is part of the call."""
            task = self.task
            lines = caller_lines(chat_ctx)
            self.rounds = len(lines) - self.lines_before
            if task is not None and not self.completed and self.rounds >= task.max_rounds:
                call = self.call
                await self._confirmed(lines[-1].id)
                schema = dict(task.json_schema)
                values = await call.services.extract(
                    call.run.render(self.node.get("instructions")), schema
                )
                agent = await self._complete(values, complete=False)
                if agent is not None and not isinstance(agent, str):
                    self.session.update_agent(agent)
                return
            self.call.reply_text = ""
            async for chunk in super().llm_node(chat_ctx, tools, model_settings):
                self.call.reply_text += _chunk_text(chunk)
                yield chunk

        async def _confirmed(self, line_id: str) -> None:
            # ponytail: polls; LiveKit has no awaitable for "this turn was confirmed".
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(TURN_CONFIRM_WAIT_S):
                    while all(i.id != line_id for i in caller_lines(self.session.history)):
                        await asyncio.sleep(0.02)

    class FlowStepAgent(base):  # type: ignore[misc]
        """Runs non-conversational nodes, then hands over to the node the chain lands on."""

        def __init__(
            self,
            call: FlowCall,
            source: str | None,
            move: Move | None,
            *,
            wait_for_greeting: bool,
            chat_ctx: Any = None,
        ) -> None:
            self.call = call
            self.source = source
            self.move = move
            self.wait_for_greeting = wait_for_greeting
            self.carried_ctx = chat_ctx
            kwargs: dict[str, Any] = {"chat_ctx": chat_ctx} if chat_ctx is not None else {}
            super().__init__(
                replace(call.plan, instructions=""),
                tools=[],
                on_tts_text=call.on_tts_text,
                **kwargs,
            )

        async def on_enter(self) -> None:
            call = self.call
            call.attach(self.session)
            if self.move is None:
                await call.services.hang_up("error", diagnostic="flow_dead_end")
                return
            if self.wait_for_greeting:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(call.greeting_done.wait(), timeout=GREETING_WAIT_S)
            landing = await call.run.advance(self.source, self.move)
            call.sync_variables()
            if landing.node_id is not None:
                self.session.update_agent(
                    call.agent_for(landing.node_id, chat_ctx=self.carried_ctx or self.chat_ctx)
                )
            elif not call.control.ending:
                await call.services.hang_up("error", diagnostic="flow_dead_end")

    _classes = (FlowNodeAgent, FlowStepAgent)
    return _classes


class CallwrightFlowRunner:
    """The ``FlowRunner`` (004): one :class:`FlowCall` per running call, by call id."""

    def __init__(self) -> None:
        self._calls: dict[str, FlowCall] = {}

    def opening(self, runtime: RuntimeConfig) -> Opening:
        return opening(load_compiled(runtime.config), runtime.variables)

    def build_agent(
        self,
        runtime: RuntimeConfig,
        control: CallControl,
        plan: SessionPlan,
        tools: CallTools,
        *,
        extra_tools: Sequence[Any] = (),
        extra_instructions: str = "",
        on_tts_text: TtsTextHook | None = None,
        components: FlowComponents | None = None,
    ) -> Any:
        call = FlowCall(
            runtime,
            control,
            plan,
            extra_tools=extra_tools,
            extra_instructions=extra_instructions,
            on_tts_text=on_tts_text,
            components=components,
            base_tools=tools,
        )
        self._calls[control.call_id] = call
        return call.entry_agent()

    def rebuild(self, call_id: str, plan: SessionPlan, components: Mapping[str, Any]) -> Any:
        call = self._calls.get(call_id)
        return call.rebuild(plan, components) if call is not None else None

    def visited_nodes(self, call_id: str) -> list[str]:
        call = self._calls.get(call_id)
        return list(call.run.state.visited) if call is not None else []

    def release(self, call_id: str) -> None:
        self._calls.pop(call_id, None)

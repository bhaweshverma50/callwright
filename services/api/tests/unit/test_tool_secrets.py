"""Secret header lifecycle (005 T038): encrypt, mask, keep, replace, switch off, delete."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI
from sqlalchemy import select

from app.agents.service import Actor
from app.core.secrets import WorkspaceSecret, get_secret, key_wrapper
from app.tools import service
from app.tools.schemas import ToolCreate, ToolUpdate
from tests.conftest import make_workspace


def _config(*headers: dict[str, Any]) -> dict[str, Any]:
    return {"url": "https://api.example.com/x", "headers": list(headers)}


async def _secret_names(session: Any) -> set[str]:
    return set((await session.execute(select(WorkspaceSecret.name))).scalars())


async def test_secret_lifecycle(app: FastAPI) -> None:
    user_id, workspace_id = await make_workspace(app)
    actor = Actor(workspace_id=workspace_id, user_id=user_id)
    wrapper = key_wrapper(app.state.settings)
    async with app.state.db.transaction(workspace_id=workspace_id) as session:
        tool = await service.create_tool(
            session,
            actor,
            wrapper,
            ToolCreate(
                type="http",
                name="lookup",
                description="d",
                config=_config({"name": "X-Key", "value": "super-secret-7777", "secret": True}),
            ),
        )
        header = tool.config["headers"][0]
        assert "value" not in header and header["masked_value"] == "****7777"
        ref = header["secret_ref"]
        assert await get_secret(session, wrapper, workspace_id, ref) == "super-secret-7777"
        view = service.tool_view(tool)
        assert "super-secret" not in str(view)

        tool = await service.update_tool(
            session, actor, wrapper, tool.id, ToolUpdate(config=_config({"name": "X-Key", "secret": True}))
        )
        assert tool.config["headers"][0]["secret_ref"] == ref

        tool = await service.update_tool(
            session,
            actor,
            wrapper,
            tool.id,
            ToolUpdate(config=_config({"name": "X-Key", "secret": True, "value": "rotated-8888"})),
        )
        # Published versions hold the ref: a new value goes under it, so their calls keep working.
        assert tool.config["headers"][0]["secret_ref"] == ref
        assert tool.config["headers"][0]["masked_value"] == "****8888"
        assert await get_secret(session, wrapper, workspace_id, ref) == "rotated-8888"

        tool = await service.update_tool(
            session,
            actor,
            wrapper,
            tool.id,
            ToolUpdate(config=_config({"name": "X-Key", "secret": False, "value": "plain"})),
        )
        assert tool.config["headers"][0] == {"name": "X-Key", "value": "plain", "secret": False}
        assert ref not in await _secret_names(session)

        tool = await service.update_tool(
            session,
            actor,
            wrapper,
            tool.id,
            ToolUpdate(config=_config({"name": "X-Key", "secret": True, "value": "again-9999"})),
        )
        last_ref = tool.config["headers"][0]["secret_ref"]
        copy = await service.duplicate_tool(session, actor, wrapper, tool.id)
        copy_ref = copy.config["headers"][0]["secret_ref"]
        assert (
            copy_ref != last_ref
            and await get_secret(session, wrapper, workspace_id, copy_ref) == "again-9999"
        )
        await service.delete_tool(session, actor, tool.id, force=False)
        names = await _secret_names(session)
        assert last_ref not in names and copy_ref in names


async def test_a_refused_edit_leaves_stored_secrets_alone(app: FastAPI) -> None:
    user_id, workspace_id = await make_workspace(app)
    actor = Actor(workspace_id=workspace_id, user_id=user_id)
    wrapper = key_wrapper(app.state.settings)
    async with app.state.db.transaction(workspace_id=workspace_id) as session:
        existing = {"name": "X-Key", "value": "super-secret-7777", "secret": True}
        tool = await service.create_tool(
            session,
            actor,
            wrapper,
            ToolCreate(type="http", name="lookup", description="d", config=_config(existing)),
        )
        ref = tool.config["headers"][0]["secret_ref"]
        _, issues = await service._store_headers(
            session,
            wrapper,
            workspace_id,
            tool.id,
            [{"name": "X-Key", "value": "rotated-8888", "secret": True}, {"name": "X-New", "secret": True}],
            tool.config["headers"],
        )
        assert [i["pointer"] for i in issues] == ["/config/headers/1/value"]
        assert await get_secret(session, wrapper, workspace_id, ref) == "super-secret-7777"


async def test_a_new_key_for_another_host_never_reaches_the_published_url(app: FastAPI) -> None:
    """Published versions keep the old URL: a key meant for another host gets its own ref, and
    the old key stays for them."""
    user_id, workspace_id = await make_workspace(app)
    actor = Actor(workspace_id=workspace_id, user_id=user_id)
    wrapper = key_wrapper(app.state.settings)

    def config(url: str, value: str | None) -> dict[str, Any]:
        return {"url": url, "headers": [{"name": "X-Key", "value": value, "secret": True}]}

    async with app.state.db.transaction(workspace_id=workspace_id) as session:
        tool = await service.create_tool(
            session,
            actor,
            wrapper,
            ToolCreate(
                type="http", name="lookup", description="d", config=config("https://a.example.com/x", "key-a")
            ),
        )
        ref_a = tool.config["headers"][0]["secret_ref"]
        tool = await service.update_tool(
            session, actor, wrapper, tool.id, ToolUpdate(config=config("https://a.example.com/y", "key-a2"))
        )
        assert tool.config["headers"][0]["secret_ref"] == ref_a  # another path on the same host
        # The URL first and the key in a later save: the ref already moved with the URL.
        tool = await service.update_tool(
            session, actor, wrapper, tool.id, ToolUpdate(config=config("https://b.example.com/x", None))
        )
        moved = tool.config["headers"][0]["secret_ref"]
        assert await get_secret(session, wrapper, workspace_id, moved) == "key-a2"
        tool = await service.update_tool(
            session, actor, wrapper, tool.id, ToolUpdate(config=config("https://b.example.com/x", "key-b"))
        )
        ref_b = tool.config["headers"][0]["secret_ref"]
        assert ref_b == moved != ref_a
        assert await get_secret(session, wrapper, workspace_id, ref_a) == "key-a2"
        assert await get_secret(session, wrapper, workspace_id, ref_b) == "key-b"
        await service.delete_tool(session, actor, tool.id, force=False)
        assert not {ref_a, ref_b} & await _secret_names(session)

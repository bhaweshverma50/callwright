"""Publish (004 T036; US2, FR-027 to FR-029, data-model section 5)."""

from __future__ import annotations

import httpx
from fastapi import FastAPI

from app.agents import service as agents
from app.flows import service as flows
from tests.agent_helpers import save as save_agent
from tests.conftest import Account
from tests.flow_helpers import clinic, create_flow, save
from tests.runtime_support import owner_sql


async def test_publish_refuses_errors_and_stale_revisions(
    client: httpx.AsyncClient, account: Account
) -> None:
    flow = (await create_flow(client, account))["flow"]
    g = clinic()
    g["nodes"].append({**g["nodes"][0], "id": "n_start002"})
    saved = (await save(client, account, flow, g)).json()
    refused = await client.post(
        f"/v1/flows/{flow['id']}/publish", json={"expected_revision": 2}, headers=account.headers
    )
    assert refused.status_code == 422 and refused.json()["code"] == "flow_has_errors"
    assert any(i["code"] == "E_START_COUNT" for i in refused.json()["issues"])
    stale = await client.post(
        f"/v1/flows/{flow['id']}/publish", json={"expected_revision": 1}, headers=account.headers
    )
    assert stale.status_code == 409 and stale.json()["current_revision"] == saved["revision"]


async def test_publish_records_a_version_with_the_compiled_flow(
    client: httpx.AsyncClient, account: Account
) -> None:
    flow = (await create_flow(client, account))["flow"]
    g = clinic()
    g["nodes"].append(
        {"id": "n_island01", "type": "end", "label": "Island", "position": {"x": 0, "y": 900}, "config": {}}
    )
    assert (await save(client, account, flow, g)).status_code == 200
    response = await client.post(
        f"/v1/flows/{flow['id']}/publish",
        json={"expected_revision": 2, "release_notes": "First flow"},
        headers=account.headers,
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["warnings"] >= 1 and len(body["graph_hash"]) == 64
    version = (
        await client.get(
            f"/v1/agents/{flow['agent_id']}/versions/{body['agent_version_id']}", headers=account.headers
        )
    ).json()
    block = version["config"]["flow"]
    assert block["graph"]["nodes"] == g["nodes"] and block["graph_hash"] == body["graph_hash"]
    assert block["compiled"]["entry_node_id"] == "n_start001"
    agent = (await client.get(f"/v1/agents/{flow['agent_id']}", headers=account.headers)).json()
    assert agent["published_version"]["id"] == body["agent_version_id"]
    reloaded = (await client.get(f"/v1/flows/{flow['id']}", headers=account.headers)).json()
    assert reloaded["last_published_version_id"] == body["agent_version_id"]

    # Editing the draft afterwards leaves the published version untouched (FR-029).
    g["nodes"][1]["label"] = "Front door"
    assert (await save(client, account, reloaded, g)).status_code == 200
    again = (
        await client.get(
            f"/v1/agents/{flow['agent_id']}/versions/{body['agent_version_id']}", headers=account.headers
        )
    ).json()
    assert again["config"]["flow"]["graph"]["nodes"][1]["label"] == "Triage"


async def test_compile_preview(client: httpx.AsyncClient, account: Account) -> None:
    flow = (await create_flow(client, account))["flow"]
    preview = (await client.post(f"/v1/flows/{flow['id']}/compile", headers=account.headers)).json()
    assert preview["ok"] is True and preview["compiled"]["schema_version"] == 1
    validate = await client.post(
        f"/v1/flows/{flow['id']}/validate",
        json={"graph": {**clinic(), "nodes": clinic()["nodes"][1:]}},
        headers=account.headers,
    )
    assert validate.status_code == 200 and validate.json()["errors"] >= 1


async def _restored(
    client: httpx.AsyncClient,
    account: Account,
    flow: dict,
    version_id: str,
    **body: object,  # type: ignore[type-arg]
) -> dict:  # type: ignore[type-arg]
    agent = (await client.get(f"/v1/agents/{flow['agent_id']}", headers=account.headers)).json()
    response = await client.post(
        f"/v1/agents/{flow['agent_id']}/versions/{version_id}/restore",
        json=body,
        headers={**account.headers, "If-Match": f'"{agent["draft_revision"]}"'},
    )
    assert response.status_code == 200, response.text
    result: dict = response.json()  # type: ignore[type-arg]
    return result


async def _published(client: httpx.AsyncClient, account: Account, label: str) -> tuple[dict, str]:  # type: ignore[type-arg]
    """A flow published with ``label`` on its second node, then saved with another label."""
    flow = (await create_flow(client, account))["flow"]
    g = clinic()
    g["nodes"][1]["label"] = label
    saved = (await save(client, account, flow, g)).json()
    version = await client.post(
        f"/v1/flows/{flow['id']}/publish",
        json={"expected_revision": saved["revision"]},
        headers=account.headers,
    )
    assert version.status_code == 201, version.text
    g["nodes"][1]["label"] = "Changed later"
    changed = (await save(client, account, saved, g)).json()
    return changed, version.json()["agent_version_id"]


async def test_restoring_a_version_restores_the_canvas(client: httpx.AsyncClient, account: Account) -> None:
    flow, version_id = await _published(client, account, "First label")
    restored = await _restored(client, account, flow, version_id, publish=True)
    canvas = (await client.get(f"/v1/flows/{flow['id']}", headers=account.headers)).json()
    assert canvas["graph"]["nodes"][1]["label"] == "First label"
    assert canvas["revision"] == flow["revision"] + 1  # an open editor must not overwrite it
    assert canvas["last_published_version_id"] == restored["version"]["id"]


async def test_versions_after_a_restore_follow_the_canvas(
    client: httpx.AsyncClient, account: Account
) -> None:
    flow, version_id = await _published(client, account, "First label")
    agent = (await _restored(client, account, flow, version_id))["agent"]
    canvas = (await client.get(f"/v1/flows/{flow['id']}", headers=account.headers)).json()
    g = canvas["graph"]
    g["nodes"][1]["label"] = "After the restore"
    assert (await save(client, account, canvas, g)).status_code == 200
    changed = await save_agent(
        client, account, agent, {**agent["draft_config"], "call_behavior": {"max_duration_s": 1234}}
    )
    assert changed.status_code == 200, changed.text
    version = (
        await client.get(
            f"/v1/agents/{flow['agent_id']}/versions/{changed.json()['version']['id']}",
            headers=account.headers,
        )
    ).json()
    assert version["config"]["flow"]["graph"]["nodes"][1]["label"] == "After the restore"


async def test_duplicating_a_version_copies_its_canvas(client: httpx.AsyncClient, account: Account) -> None:
    flow, version_id = await _published(client, account, "First label")
    copied = await client.post(
        f"/v1/agents/{flow['agent_id']}/duplicate", json={"version_id": version_id}, headers=account.headers
    )
    assert copied.status_code == 201, copied.text
    agent_id = copied.json()["id"]
    canvas = (await client.get(f"/v1/agents/{agent_id}/flow", headers=account.headers)).json()
    assert canvas["graph"]["nodes"][1]["label"] == "First label"


async def test_test_calls_follow_the_canvas_on_agents_restored_before_the_fix(
    client: httpx.AsyncClient, account: Account, app: FastAPI
) -> None:
    """Older restores left a compiled flow in the draft, which hid later canvas edits."""
    flow, version_id = await _published(client, account, "First label")
    owner_sql(
        "update agents set draft_config = draft_config || jsonb_build_object('flow', "
        "(select config->'flow' from agent_versions where id = %s)) where id = %s",
        (version_id, flow["agent_id"]),
    )
    async with app.state.db.transaction(workspace_id=account.workspace_id) as session:
        version = await agents.snapshot_for_test(session, flow["agent_id"])
        assert version.config["flow"]["graph"]["nodes"][1]["label"] == "Changed later"


async def test_a_restored_http_webhook_is_valid_where_http_is_allowed(
    client: httpx.AsyncClient, account: Account, app: FastAPI
) -> None:
    flow = (await create_flow(client, account))["flow"]
    g = clinic()
    async with app.state.db.transaction(workspace_id=account.workspace_id) as session:
        agent = await agents.get_agent(session, flow["agent_id"])
        webhook = {"method": "POST", "url": "http://hooks.example.com/x"}
        g["nodes"].append(
            {
                "id": "n_webhook1",
                "type": "webhook",
                "label": "Hook",
                "position": {"x": 0, "y": 900},
                "config": {"request": webhook},
            }
        )
        codes = {}
        for allowed in (False, True):
            row = await flows.replace_graph(session, agent, g, user_id=None, allow_http_webhook=allowed)
            assert row is not None
            codes[allowed] = {i["code"] for i in row.last_validation["issues"]}
        assert codes[False] - codes[True], codes

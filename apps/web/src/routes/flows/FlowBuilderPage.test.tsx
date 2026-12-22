import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";
import { saveAgentDraft, type AgentDetail } from "../../api/agents";
import { api, unwrap } from "../../api/client";
import { fetchFlowByAgent } from "../../api/flows";
import { env } from "../../lib/env";
import { server } from "../../mocks/node";
import { renderApp, signInDemo } from "../../test/render";

describe("FlowBuilderPage", () => {
  it("shows the restored version's flow after a restore, ready to save", async () => {
    await signInDemo();
    const { items } = await unwrap(api.GET("/agents", { params: { query: { type: "flow" } } }));
    const id = items[0]!.id;
    const agent = (await unwrap(api.GET("/agents/{agent_id}", { params: { path: { agent_id: id } } }))) as AgentDetail;
    await saveAgentDraft(id, agent.draft_revision, { config: { ...agent.draft_config, prompt: "Second version." } });
    const flow = await fetchFlowByAgent(id);
    let restored = false;
    server.use(
      http.get(`${env.apiBaseUrl}/agents/${id}/flow`, () =>
        HttpResponse.json(restored ? { ...flow, name: "As it was", revision: flow.revision + 1 } : flow),
      ),
    );

    const user = userEvent.setup();
    renderApp(`/agents/${id}/flow?history=1`);
    await user.click((await screen.findAllByRole("button", { name: "Restore" }, { timeout: 8000 }))[0]!);
    restored = true;
    await user.click(within(await screen.findByRole("dialog", { name: /^Restore version/ })).getByRole("button", { name: "Restore to draft" }));
    await waitFor(() => expect(screen.getByDisplayValue("As it was")).toBeInTheDocument(), { timeout: 4000 });
  }, 20_000);
});

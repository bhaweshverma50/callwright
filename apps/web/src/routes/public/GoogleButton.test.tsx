import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";
import { env } from "../../lib/env";
import { server } from "../../mocks/node";
import { renderApp } from "../../test/render";

describe("Continue with Google button", () => {
  it.each(["/login", "/register"])("is shown on %s when the API has Google sign-in on", async (path) => {
    renderApp(path);
    const button = await screen.findByRole("button", { name: "Continue with Google" });
    await waitFor(() => expect(button).toBeEnabled());
  });

  it.each(["/login", "/register"])("is hidden on %s when the API has it off", async (path) => {
    server.use(http.get(`${env.apiBaseUrl}/auth/config`, () => HttpResponse.json({ google_signin: false })));
    renderApp(path);
    await screen.findByRole("heading", { level: 1 });
    await new Promise((r) => setTimeout(r, 50));
    expect(screen.queryByRole("button", { name: "Continue with Google" })).not.toBeInTheDocument();
  });

  it("says the server is unreachable and offers a retry when the config cannot load", async () => {
    server.use(http.get(`${env.apiBaseUrl}/auth/config`, () => HttpResponse.json({ title: "down" }, { status: 503 }), { once: true }));
    renderApp("/login");
    expect(await screen.findByText(/Can't reach Callwright right now/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Continue with Google" })).not.toBeInTheDocument();
    await userEvent.setup().click(screen.getByRole("button", { name: "Try again" }));
    const button = await screen.findByRole("button", { name: "Continue with Google" });
    await waitFor(() => expect(button).toBeEnabled());
    expect(screen.queryByText(/Can't reach Callwright right now/)).not.toBeInTheDocument();
  });
});

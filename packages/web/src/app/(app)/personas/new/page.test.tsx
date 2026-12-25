/** R9-432: the wizard keeps the description per account, so the page has to say whose it is. */
import { isValidElement } from "react";
import { expect, it, vi } from "vitest";

const DATA: Record<string, unknown> = {
  "/v1/tools": [],
  "/v1/skills": [],
  "/v1/mcp-catalog": { servers: [], capabilities: {} },
  "/v1/me/profile": { preferred_model: null },
};
vi.mock("@/auth/server", () => ({
  auth: () => Promise.resolve({ userId: "user_a" }),
}));
vi.mock("@/lib/api/server", () => ({
  serverApi: async () => ({
    GET: async (path: string) => ({ data: DATA[path] }),
  }),
}));

import { AuthorWizard } from "@/components/personas/author-wizard";
import NewPersonaPage from "./page";

it("tells the wizard whose description it keeps", async () => {
  const wizard = (await NewPersonaPage()).props.children;
  expect(isValidElement(wizard) && wizard.type).toBe(AuthorWizard);
  expect(wizard.props).toMatchObject({ accountId: "user_a" });
});

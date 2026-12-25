import { expect, type Page, test } from "@playwright/test";
import messages from "../src/i18n/messages/en.json" with { type: "json" };

/**
 * R9-368: the persona editor when the persona changes in another tab, in a real
 * browser: the real form, the real saver, real focus and two real tabs. The jsdom
 * tests (persona-editor-conflict.test.tsx) stub the form and the API.
 *
 * Runs against a community API and web pair, as playwright.community.config.ts
 * says. The API is used only to make the persona and to read what was stored.
 */

const API = process.env.E2E_COMMUNITY_API_URL ?? "http://localhost:8077";
const copy = messages.author;

const PERSONA_YAML = `schema_version: "1.0"
identity:
  name: Astrid
  role: assistant
  background: A careful helper.
  language_default: en
  constraints:
    - Do not fabricate information; say when you don't know.
tools: []
`;

async function makePersona(): Promise<string> {
  const res = await fetch(`${API}/v1/personas`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ yaml: PERSONA_YAML }),
  });
  if (!res.ok) throw new Error(`POST /v1/personas: ${res.status}`);
  return ((await res.json()) as { id: string }).id;
}

async function storedYaml(id: string): Promise<string> {
  const res = await fetch(`${API}/v1/personas/${id}`);
  if (!res.ok) throw new Error(`GET /v1/personas/${id}: ${res.status}`);
  return ((await res.json()) as { yaml: string }).yaml;
}

async function openEditor(page: Page, id: string) {
  await page.goto(`/personas/${id}`);
  await expect(nameField(page)).toBeVisible();
}

const saveStatus = (page: Page) => page.locator('[data-slot="save-status"]');
const nameField = (page: Page) =>
  page
    .getByRole("region", { name: "Identity" })
    .getByRole("textbox", { name: "Name", exact: true });
const toolCard = (page: Page, index: number) =>
  page.locator('[data-slot="tool-card"]').nth(index);

async function edited(page: Page, edit: () => Promise<void>) {
  await edit();
  // "Saved" is also the state before the edit, so wait for the save to start.
  await expect(saveStatus(page)).toHaveAttribute("data-status", "saving");
  await expect(saveStatus(page)).toHaveAttribute("data-status", "saved");
}

async function enableTool(page: Page, index: number) {
  const card = toolCard(page, index);
  await card.getByRole("button").first().click();
  await card.locator('[data-slot="tool-toggle"]').click();
}

test("a tool added in each of two tabs and a name edit are all kept", async ({
  context,
}) => {
  const id = await makePersona();
  const [here, there] = [await context.newPage(), await context.newPage()];
  await openEditor(here, id);
  await openEditor(there, id);
  const states = await here
    .locator('[data-slot="tool-card"]')
    .evaluateAll((cards) => cards.map((c) => c.getAttribute("data-state")));
  const [first, second] = states.flatMap((s, i) =>
    s === "available" ? [i] : [],
  );
  expect(second, "two tools that are not on yet").toBeDefined();

  await edited(there, () => enableTool(there, first));
  await edited(here, async () => {
    await enableTool(here, second);
    await nameField(here).fill("Astrid Renamed");
  });

  // The other tab's tool shows here too, without a reload and without a question.
  await expect(toolCard(here, first)).toHaveAttribute("data-state", "enabled");
  await expect(here.getByText(copy.conflictTitle)).toHaveCount(0);

  await here.reload();
  await expect(nameField(here)).toHaveValue("Astrid Renamed");
  for (const index of [first, second])
    await expect(toolCard(here, index)).toHaveAttribute(
      "data-state",
      "enabled",
    );
});

test("the same field changed in two tabs asks, writes nothing over, and an undo saves again", async ({
  context,
}) => {
  const id = await makePersona();
  const [here, there] = [await context.newPage(), await context.newPage()];
  await openEditor(here, id);
  await openEditor(there, id);

  await edited(there, () => nameField(there).fill("Astrid Elsewhere"));
  await nameField(here).fill("Astrid Here");

  const conflict = here
    .getByRole("alert")
    .filter({ hasText: copy.conflictTitle });
  await expect(conflict).toBeVisible();
  await expect(nameField(here)).toBeFocused();
  await expect(nameField(here)).toHaveValue("Astrid Here");
  await expect(saveStatus(here)).toHaveText(copy.conflictStatus);
  expect(await storedYaml(id)).toContain("Astrid Elsewhere");

  await nameField(here).fill("Astrid");
  await expect(conflict).toHaveCount(0);
  await expect(nameField(here)).toHaveValue("Astrid Elsewhere");
  expect(await storedYaml(id)).toContain("Astrid Elsewhere");
});

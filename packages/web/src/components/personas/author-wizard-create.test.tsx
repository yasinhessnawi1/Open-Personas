/**
 * R9-432: Create in the full editor. When the API refuses the persona or no answer comes,
 * the editor is there again as it was left, with the reason. This uses the real editor,
 * because the edits live inside it; `author-wizard.test.tsx` covers the rest of the wizard.
 */
import { act, fireEvent, render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { beforeEach, expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import { docToYaml, type PersonaDoc } from "@/lib/persona-draft";
import { PERSONA_EXAMPLE_CATEGORIES } from "@/lib/persona-examples";
import { AuthorWizard } from "./author-wizard";

const auth = vi.hoisted(() => ({ getToken: async () => null }));
vi.mock("@clerk/nextjs", () => ({ useAuth: () => auth }));
vi.mock("@/lib/voice/voices", () => ({
  fetchVoices: async () => ({ provider: null, voices: [] }),
}));
vi.mock("@/lib/specialities/specialities", () => ({
  fetchSpecialities: async () => [],
  recordSpecialityConsent: async () => ({}),
}));
vi.mock("@/lib/api/models-client", () => ({ getModels: async () => [] }));
vi.mock("@/components/chat/mic-dictation", () => ({
  MicDictation: () => null,
}));

const author = vi.fn();
vi.mock("@/lib/hooks/use-author", () => ({
  useAuthor: () => ({ author, refine: vi.fn() }),
}));
const createPersona = vi.fn();
vi.mock("@/lib/persona-actions", () => ({
  createPersona: (yaml: string) => createPersona(yaml),
}));

const copy = messages.author;
const DRAFT = PERSONA_EXAMPLE_CATEGORIES[0].examples[0];
const QUESTION = { section: "identity", question: "Where does it live?" };

const wizard = () => (
  <NextIntlClientProvider locale="en" messages={messages}>
    <AuthorWizard tools={[]} skills={[]} accountId="user_a" />
  </NextIntlClientProvider>
);
const description = () =>
  screen.getByPlaceholderText(copy.describePlaceholder) as HTMLTextAreaElement;

/** Draft a persona, rename it, leave an answer half typed, and press Create. */
async function editAndCreate() {
  const view = render(wizard());
  fireEvent.change(description(), { target: { value: "a storyteller" } });
  fireEvent.click(screen.getByRole("button", { name: copy.generate }));
  fireEvent.change(await screen.findByDisplayValue(DRAFT.name), {
    target: { value: "Old Oak" },
  });
  fireEvent.change(screen.getByPlaceholderText(copy.answerPlaceholder), {
    target: { value: "In the fo" },
  });
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: copy.save }));
  });
  return view;
}

function expectEditorAsItWasLeft() {
  expect(screen.queryByText(copy.creatingTitle)).toBeNull();
  expect(screen.getByDisplayValue("Old Oak")).toBeVisible();
  expect(screen.getByDisplayValue("In the fo")).toBeVisible();
}

/** What the browser gets when the server action goes on to another page. */
async function sentTo(path: string) {
  const { redirect } =
    await vi.importActual<typeof import("next/navigation")>("next/navigation");
  createPersona.mockImplementationOnce(async () => redirect(path));
}

beforeEach(() => {
  createPersona.mockReset();
  window.sessionStorage.clear();
  author.mockResolvedValue({
    yaml: docToYaml(DRAFT.structure as unknown as PersonaDoc),
    questions: [QUESTION],
  });
});

it("gives the editor back with every edit when the API refuses the persona", async () => {
  createPersona.mockResolvedValueOnce({ message: "That name is too long." });
  await editAndCreate();
  expect(screen.getByRole("alert")).toHaveTextContent("That name is too long.");
  expect(screen.getByRole("alert")).toHaveFocus(); // the button is far below it
  expectEditorAsItWasLeft();

  // Pressing Create again sends the edited persona, not the first draft.
  createPersona.mockReturnValueOnce(new Promise(() => {}));
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: copy.save }));
  });
  expect(createPersona).toHaveBeenCalledTimes(2);
  expect(createPersona.mock.lastCall?.[0]).toContain("name: Old Oak");
  // While it is being created the editor is out of sight, and so is the old reason.
  expect(screen.getByText(copy.creatingTitle)).toBeVisible();
  expect(screen.getByDisplayValue("Old Oak")).not.toBeVisible();
  expect(screen.queryByRole("alert")).toBeNull();
});

it("does the same when no answer comes, and says the persona may be there", async () => {
  createPersona.mockRejectedValueOnce(new TypeError("Failed to fetch"));
  await editAndCreate();
  expect(screen.getByRole("alert")).toHaveTextContent(copy.createUnknown);
  // Looking for it must not cost the edits either.
  const personas = screen.getByRole("link", {
    name: messages.refusal.personas,
  });
  expect(personas).toHaveAttribute("href", "/personas");
  expect(personas).toHaveAttribute("target", "_blank");
  expectEditorAsItWasLeft();
});

it("keeps waiting for the new persona's page, and the next description starts empty", async () => {
  await sentTo("/personas/p9");
  const view = await editAndCreate();
  expect(screen.getByText(copy.creatingTitle)).toBeVisible();
  expect(screen.queryByRole("alert")).toBeNull();
  view.unmount();
  render(wizard());
  expect(description()).toHaveValue("");
});

it("keeps the description when the browser is sent to sign in instead", async () => {
  await sentTo("/sign-in");
  const view = await editAndCreate();
  view.unmount();
  render(wizard());
  expect(description()).toHaveValue("a storyteller");
});

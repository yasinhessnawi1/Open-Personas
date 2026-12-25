/**
 * R9-438: a flowchart shows its words.
 *
 * jsdom cannot lay out a diagram, so mermaid is a stand-in that does the one thing this is
 * about: it draws a label the way the real one does for the setting it was started with, as
 * SVG text or as HTML in a foreignObject. The sanitizer is the real one.
 */
import { render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import { MermaidRenderer } from "./mermaid-renderer";

vi.mock("@/lib/hooks/use-authed-artifact-text", () => ({
  useAuthedArtifactText: () => ({
    text: "graph TD; Idea-->Build",
    loading: false,
    error: null,
  }),
}));

vi.mock("mermaid", () => {
  let config: { htmlLabels?: boolean; securityLevel?: string } = {};
  return {
    default: {
      initialize: (next: typeof config) => {
        config = next;
      },
      render: async () => {
        const label =
          config.htmlLabels === false
            ? "<text><tspan>Idea</tspan></text>"
            : "<foreignObject><div><span>Idea</span></div></foreignObject>";
        return {
          svg: `<svg data-security="${config.securityLevel}"><g class="node">${label}</g></svg>`,
        };
      },
    },
  };
});

it("keeps the words of a flowchart through the sanitizer", async () => {
  const { container } = render(
    <NextIntlClientProvider locale="en" messages={messages}>
      <MermaidRenderer
        personaId="p1"
        workspacePath="flow.mmd"
        mediaType="text/vnd.mermaid"
      />
    </NextIntlClientProvider>,
  );
  expect(await screen.findByText("Idea")).toBeInTheDocument();
  expect(container.querySelector("svg")).toHaveAttribute(
    "data-security",
    "strict",
  );
});

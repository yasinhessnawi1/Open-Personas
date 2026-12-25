import { fireEvent, render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { describe, expect, it, vi } from "vitest";
import en from "@/i18n/messages/en.json";
import { DocumentChip } from "./document-chip";

function renderWithIntl(ui: React.ReactNode) {
  return render(
    <NextIntlClientProvider locale="en" messages={en}>
      {ui}
    </NextIntlClientProvider>,
  );
}

describe("<DocumentChip>", () => {
  it("renders filename + format + size", () => {
    renderWithIntl(
      <DocumentChip
        docRef="r-1"
        filename="contract.pdf"
        format="pdf"
        sizeBytes={50_000}
      />,
    );
    expect(screen.getByText("contract.pdf")).toBeDefined();
    expect(screen.getByText(/PDF/)).toBeDefined();
    expect(screen.getByText(/49 KB/)).toBeDefined();
  });

  it("hides size when sizeBytes is null", () => {
    renderWithIntl(
      <DocumentChip
        docRef="r-2"
        filename="notes.md"
        format="md"
        sizeBytes={null}
      />,
    );
    const caption = screen.getByText(/MD/);
    expect(caption.textContent).toBe("MD");
  });

  it("says which pages have little or no text", () => {
    renderWithIntl(
      <DocumentChip
        docRef="r-3"
        filename="lease.pdf"
        format="pdf"
        sizeBytes={1_000_000}
        pagesWithoutText="2, 5-7"
      />,
    );
    expect(
      screen.getByText("Pages with little or no text: 2, 5-7"),
    ).toBeDefined();
  });

  it("says nothing about pages when all of them have text", () => {
    renderWithIntl(
      <DocumentChip
        docRef="r-4"
        filename="report.pdf"
        format="pdf"
        sizeBytes={20_000}
        pagesWithoutText={null}
      />,
    );
    expect(screen.queryByText(/little or no text/)).toBeNull();
  });

  it("calls onRemove with docRef when remove clicked", () => {
    const onRemove = vi.fn();
    renderWithIntl(
      <DocumentChip
        docRef="r-5"
        filename="r.pdf"
        format="pdf"
        sizeBytes={100}
        onRemove={onRemove}
      />,
    );
    fireEvent.click(screen.getByLabelText(en.chat.composer.attach.remove));
    expect(onRemove).toHaveBeenCalledWith("r-5");
  });

  it("hides remove button when onRemove is undefined (read-only chip)", () => {
    renderWithIntl(
      <DocumentChip
        docRef="r-6"
        filename="r.pdf"
        format="pdf"
        sizeBytes={100}
      />,
    );
    expect(screen.queryByLabelText(en.chat.composer.attach.remove)).toBeNull();
  });

  it("ARIA strings come from i18n keys, NOT raw English (T20 discipline)", () => {
    renderWithIntl(
      <DocumentChip
        docRef="r-7"
        filename="r.pdf"
        format="pdf"
        sizeBytes={100}
        onRemove={vi.fn()}
      />,
    );
    const remove = screen.getByLabelText(en.chat.composer.attach.remove);
    expect(remove.getAttribute("aria-label")).toBe(
      en.chat.composer.attach.remove,
    );
  });

  it("data-slot=document-chip enables aggregate selectors in the panel + e2e tests", () => {
    const { container } = renderWithIntl(
      <DocumentChip
        docRef="r-8"
        filename="r.pdf"
        format="pdf"
        sizeBytes={100}
      />,
    );
    const chip = container.querySelector("[data-slot='document-chip']");
    expect(chip).not.toBeNull();
    expect(chip?.getAttribute("data-format")).toBe("pdf");
  });
});

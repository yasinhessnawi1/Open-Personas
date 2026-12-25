/**
 * R9-430: a signed-in page that fails shows this instead of replacing the whole app.
 */
import { fireEvent, render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import AppError from "./error";

it("says the page could not be loaded and asks the server for it again", () => {
  const logged = vi.spyOn(console, "error").mockImplementation(() => {});
  const retry = vi.fn();
  const failure = new Error("API 500 (internal_error)");
  render(
    <NextIntlClientProvider locale="en" messages={messages}>
      <AppError error={failure} unstable_retry={retry} />
    </NextIntlClientProvider>,
  );

  expect(screen.getByRole("alert")).toHaveTextContent(messages.appError.title);
  expect(screen.getByRole("alert")).toHaveTextContent(messages.appError.body);
  expect(screen.queryByText(/API 500/)).toBeNull();
  expect(logged).toHaveBeenCalledWith("App page error boundary:", failure);
  logged.mockRestore();

  fireEvent.click(
    screen.getByRole("button", { name: messages.appError.retry }),
  );
  expect(retry).toHaveBeenCalledOnce();
});

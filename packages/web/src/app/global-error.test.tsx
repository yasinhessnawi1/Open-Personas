/**
 * R9-430: "Try again" on the last-resort page asks the server again.
 *
 * In a file of its own: the page draws its own <html>, so it is mounted on the document,
 * and React listens there only when no other root was mounted in it before.
 */
import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import GlobalError from "./global-error";

it("asks the server again from the last-resort page", () => {
  const logged = vi.spyOn(console, "error").mockImplementation(() => {});
  const retry = vi.fn();
  render(<GlobalError error={new Error("boom")} unstable_retry={retry} />, {
    container: document,
  });
  logged.mockRestore();
  fireEvent.click(screen.getByRole("button", { name: "Try again" }));
  expect(retry).toHaveBeenCalledOnce();
});

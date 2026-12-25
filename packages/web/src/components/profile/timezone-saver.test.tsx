/**
 * R9-422: the browser's time zone is saved once, and only when none is saved.
 *
 * The saved zone is what a time said in chat means, so the two mistakes to guard against are
 * saving nothing (every time is read in the server's default) and saving over the zone
 * somebody already has (a trip would move the times they say).
 */

import { render, waitFor } from "@testing-library/react";
import { StrictMode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TimezoneSaver } from "./timezone-saver";

vi.mock("@clerk/nextjs", () => ({
  useAuth: () => ({ getToken: () => Promise.resolve("jwt") }),
}));

const BROWSER_ZONE = "America/New_York";

interface Call {
  method: string;
  body: string;
}

/** Answers the profile read with `read`, and records every call to the profile route. */
function installFetch(read: () => Response): Call[] {
  const calls: Call[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: Request) => {
      expect(new URL(input.url).pathname).toBe("/v1/me/profile");
      calls.push({ method: input.method, body: await input.clone().text() });
      return input.method === "GET" ? read() : profile(BROWSER_ZONE);
    }),
  );
  return calls;
}

function profile(timezone: string | null): Response {
  return Response.json({
    id: "u1",
    timezone,
    created_at: "2026-07-02T00:00:00Z",
  });
}

function patches(calls: Call[]): unknown[] {
  return calls
    .filter(({ method }) => method === "PATCH")
    .map(({ body }) => JSON.parse(body));
}

/** Lets the mount effect finish its reads and writes. */
async function settled(calls: Call[]): Promise<void> {
  await waitFor(() => expect(calls.length).toBeGreaterThan(0));
  await new Promise((resolve) => setTimeout(resolve, 50));
}

describe("TimezoneSaver", () => {
  beforeEach(() => {
    const options = Intl.DateTimeFormat().resolvedOptions();
    vi.spyOn(Intl.DateTimeFormat.prototype, "resolvedOptions").mockReturnValue({
      ...options,
      timeZone: BROWSER_ZONE,
    });
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("saves the browser's zone, and nothing else, when none is saved", async () => {
    const calls = installFetch(() => profile(null));
    render(<TimezoneSaver />);
    await settled(calls);
    expect(patches(calls)).toEqual([{ timezone: BROWSER_ZONE }]);
  });

  it("never writes over a zone that is saved", async () => {
    const calls = installFetch(() => profile("Asia/Tokyo"));
    render(<TimezoneSaver />);
    await settled(calls);
    expect(patches(calls)).toEqual([]);
  });

  it("writes nothing when the read fails: a saved zone may be there", async () => {
    const calls = installFetch(
      () => new Response(JSON.stringify({ detail: "down" }), { status: 503 }),
    );
    render(<TimezoneSaver />);
    await settled(calls);
    expect(patches(calls)).toEqual([]);
  });

  it("saves once under StrictMode's double effects and on re-renders", async () => {
    const calls = installFetch(() => profile(null));
    const view = render(<TimezoneSaver />, { wrapper: StrictMode });
    view.rerender(<TimezoneSaver />);
    await settled(calls);
    expect(patches(calls)).toHaveLength(1);
  });
});

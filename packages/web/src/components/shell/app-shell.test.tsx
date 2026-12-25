/**
 * D-OWNER-12-10-b ruling 8: the app shell mounts the sensitive-data gate around every page,
 * enabled on the hosted service only.
 *
 * `AppShell` is an async server component, so it is called and its element tree inspected,
 * not rendered: what matters here is where the gate sits (around the routed pages, so the
 * composer inside them waits on it) and when it asks (cloud yes, community no). The gate's
 * behaviour has its own suite.
 *
 * R9-422: the shell also mounts the time zone saver, once, in both editions.
 */

import { isValidElement, type ReactElement, type ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";
import { SensitiveDataConsentGate } from "@/components/profile/sensitive-data-consent-gate";
import { TimezoneSaver } from "@/components/profile/timezone-saver";
import { NotificationProvider } from "@/components/providers/notification-provider";
import { InviteForwarder } from "@/components/sharing/invite-forwarder";

const build = vi.hoisted(() => ({ edition: "cloud" as "cloud" | "community" }));

vi.mock("@/auth/server", () => ({
  get EDITION() {
    return build.edition;
  },
  auth: () => Promise.resolve({ userId: "user_a" }),
}));

vi.mock("./sidebar-fetch", () => ({
  fetchSidebarData: () => Promise.resolve({}),
}));

import { AppShell } from "./app-shell";

/** Every element in a server-rendered tree, depth first, without rendering components. */
function elements(node: ReactNode): ReactElement[] {
  if (Array.isArray(node)) return node.flatMap(elements);
  if (!isValidElement(node)) return [];
  const props = node.props as { children?: ReactNode };
  return [node, ...elements(props.children)];
}

async function shell(): Promise<ReactElement[]> {
  const page = <p data-slot="routed-page" />;
  return elements(await AppShell({ children: page }));
}

function gates(tree: ReactElement[]): ReactElement[] {
  return tree.filter((el) => el.type === SensitiveDataConsentGate);
}

it("goes on to a waiting invite from whichever page the sign-in ended on", async () => {
  const mounted = (await shell()).filter((el) => el.type === InviteForwarder);
  expect(mounted).toHaveLength(1);
});

it("tells the bell whose it is, so another account does not get its notices (R9-435)", async () => {
  const bells = (await shell()).filter(
    (el) => el.type === NotificationProvider,
  );
  expect(bells).toHaveLength(1);
  expect(bells[0].props).toMatchObject({ accountId: "user_a" });
});

describe("app shell: the sensitive-data gate", () => {
  it.each([
    ["cloud", true],
    ["community", false],
  ] as const)("is mounted once and asks on %s: %s", async (edition, asks) => {
    build.edition = edition;
    try {
      const mounted = gates(await shell());
      expect(mounted).toHaveLength(1);
      expect((mounted[0].props as { enabled: boolean }).enabled).toBe(asks);
    } finally {
      build.edition = "cloud";
    }
  });

  it("wraps the routed page, so its composer waits on the answer", async () => {
    const [gate] = gates(await shell());
    const inside = elements((gate.props as { children: ReactNode }).children);
    expect(
      inside.some(
        (el) =>
          (el.props as { "data-slot"?: string })["data-slot"] === "routed-page",
      ),
    ).toBe(true);
  });
});

describe("app shell: the time zone saver", () => {
  it.each(["cloud", "community"] as const)(
    "is mounted once on %s",
    async (edition) => {
      build.edition = edition;
      try {
        const mounted = (await shell()).filter(
          (el) => el.type === TimezoneSaver,
        );
        expect(mounted).toHaveLength(1);
      } finally {
        build.edition = "cloud";
      }
    },
  );
});

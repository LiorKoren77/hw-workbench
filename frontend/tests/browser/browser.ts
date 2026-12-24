/// <reference lib="dom" />
// Starts the fake server and a browser page for one test. Build the page first (npm run build).
// The browser is the one that `npx playwright-core install --only-shell chromium` installs, or the
// executable in the environment variable CHROMIUM.
import { join } from "node:path";
import type { TestContext } from "node:test";
import { setTimeout as sleep } from "node:timers/promises";
import { chromium, type BrowserContextOptions } from "playwright-core";
import { FakeServer } from "./fake-server.ts";

export { sleep };

type Options = {
  /** Before the page loads. */
  setup?: (fake: FakeServer) => void;
  context?: BrowserContextOptions;
};

export async function open(t: TestContext, { setup, context }: Options = {}) {
  const fake = await new FakeServer(join(import.meta.dirname, "../../dist")).start();
  t.after(() => fake.stop());
  setup?.(fake);
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM || undefined });
  t.after(() => browser.close());
  const ctx = await browser.newContext(context ?? {});
  await ctx.addInitScript(() => localStorage.setItem("hwwb.helpSeen", "1"));
  const page = await ctx.newPage();
  page.setDefaultTimeout(10_000);
  await page.goto(fake.url);

  const chatInput = page.locator(".chat-pane input, .chat-pane textarea");
  const messages = page.locator(".chat-messages");
  const tools = page.locator(".left-bottom");
  const explorer = page.locator(".left-top");
  return {
    fake, page, ctx, chatInput, messages, tools, explorer,
    runButton: tools.getByRole("button", { name: /^▶ Run/ }),
    tool: (name: string) => tools.getByRole("button", { name }),
    folder: (name: string) => explorer.locator(".tree-dir-name", { hasText: name }),
    file: (name: string) => explorer.locator(".tree-file", { hasText: name }),
    /** Send a chat message; the test answers the returned request. */
    ask: async (text: string) => {
      await chatInput.fill(text);
      await chatInput.press("Enter");
      return fake.nextChat();
    },
    /** Click the chat's Stop, later than the second click of a double click on Send would come. */
    stopReply: async () => {
      await sleep(600);
      await page.locator(".chat-pane").getByRole("button", { name: "Stop" }).click();
    },
    /** Wait until the reply is over and the page takes the next message. */
    replyEnded: async () => {
      await page.getByRole("button", { name: "Send" }).waitFor();
      await sleep(50);
    },
  };
}

/** Whether check becomes true within ms. */
export async function becomes(check: () => Promise<boolean>, ms: number): Promise<boolean> {
  const end = Date.now() + ms;
  while (Date.now() < end) {
    if (await check()) return true;
    await sleep(50);
  }
  return check();
}

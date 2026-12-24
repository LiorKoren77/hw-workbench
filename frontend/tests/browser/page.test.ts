/// <reference lib="dom" />
// What the user sees in the built page, against the fake server (fake-server.ts). See browser.ts for
// the environment. The skipped tests describe behaviour that is not there yet: remove the mark
// together with the fix.
import assert from "node:assert/strict";
import { test } from "node:test";
import type { Locator } from "playwright-core";
import { becomes, open, sleep } from "./browser.ts";
import { TOOLS } from "./fake-server.ts";

const lintStarted = (runId: string) => [
  { type: "tool_start", step: 1, tool: "verilator_lint", args: {} },
  { type: "run_started", step: 1, tool: "verilator_lint", run_id: runId },
];

test("an error in one pane leaves the others, and the chat, as they are", async (t) => {
  const { fake, page, explorer, messages, ask, replyEnded } = await open(t, {
    setup: (f) => (f.schema = { status: 200, body: { name: "soc" } }), // never sent by the server
  });
  (await ask("my question")).end({ type: "message", text: "the answer" });
  await replyEnded();
  await page.getByRole("button", { name: "Schema" }).click();
  await explorer.getByText("The explorer stopped working").waitFor();
  assert.match(await messages.innerText(), /my question[^]*the answer/);
  fake.schema = { status: 200, body: { name: "soc", clocks: [], blocks: [] } };
  await page.getByRole("button", { name: "Open it again" }).click();
  await explorer.getByText("a.sv").or(explorer.getByText("rtl")).first().waitFor();
});

test("A5-3: the agent is told that an earlier reply was stopped or failed", { skip: "A5-3: not fixed yet" }, async (t) => {
  const plan = "I will correct rtl/a.sv and simulate it.";
  /** The request after a first reply that ended in the given way. */
  const requestAfter = async (how: "finished" | "stopped" | "failed" | "failed after an edit") => {
    const { page, ask, replyEnded, messages } = await open(t);
    const chat = await ask("Correct the counter.");
    if (how === "finished") chat.end({ type: "message", text: plan });
    else if (how === "failed after an edit") {
      chat.end(
        { type: "tool_start", step: 1, tool: "write_file", args: {} },
        { type: "tool_end", step: 1, tool: "write_file", result: { ok: true, path: "rtl/a.sv" } },
        { type: "error", error: "The model did not answer within 120 s" },
      );
    } else {
      chat.send({ type: "thinking", step: 1, text: plan });
      await becomes(async () => (await messages.innerText()).includes(plan), 2000);
      if (how === "stopped") await page.getByRole("button", { name: "Stop" }).click();
      else chat.end({ type: "error", error: "The model did not answer within 120 s" });
    }
    await replyEnded();
    return (await ask("Go on.")).body;
  };

  const finished = await requestAfter("finished");
  assert.notDeepEqual(await requestAfter("stopped"), finished, "a stopped reply is sent back as a finished one");
  assert.notDeepEqual(await requestAfter("failed"), finished, "a failed reply is sent back as a finished one");
  assert.notDeepEqual(
    (await requestAfter("failed after an edit")).messages.map((m) => m.content),
    ["Correct the counter.", "Go on."],
    "nothing says that the first reply changed a file and then failed",
  );
});

test("A5-4: a stopped reply says so, and none of its steps goes on running", { skip: "A5-4: not fixed yet" }, async (t) => {
  const { page, ask, messages, replyEnded } = await open(t);
  const chat = await ask("Check the design.");
  chat.send({ type: "thinking", step: 1, text: "Let me look at it." }, ...lintStarted("run9"));
  await becomes(async () => (await messages.innerText()).includes("verilator_lint"), 2000);
  await page.getByRole("button", { name: "Stop" }).click();
  await replyEnded();

  const reply = await messages.locator(".msg-agent").last().innerText();
  assert.match(reply, /stopped|cancel|interrupted/i);
  assert.ok(!reply.includes("⏳"), "a step still shows as running");
});

test("A5-5: a run in the Tools pane that writes a file updates the open file", { skip: "A5-5: not fixed yet" }, async (t) => {
  const { fake, folder, file, tool, runButton, tools, explorer } = await open(t, {
    setup: (f) => (f.files["rtl/soc_top.sv"] = "// one RAM\n"),
  });
  await folder("rtl").click();
  await file("soc_top.sv").click();
  await explorer.getByText("// one RAM").waitFor();
  await tool("SoC Generator").click();
  await runButton.click();
  const run = await fake.nextRun();
  fake.files["rtl/soc_top.sv"] = "// two RAMs\n";
  run.finish("passed", "Generated rtl/soc_top.sv");
  await tools.getByText("Generated rtl/soc_top.sv").waitFor();

  assert.ok(await becomes(async () => (await explorer.innerText()).includes("// two RAMs"), 3000), "the explorer still shows the old file");
});

test("A5-6: a refused run says which parameter is wrong", { skip: "A5-6: not fixed yet" }, async (t) => {
  const { tool, runButton, tools } = await open(t);
  await tool("Bluespec compiler").click();
  if (await runButton.isEnabled()) await runButton.click(); // or the page does not let it start
  await sleep(500);
  assert.match(await tools.innerText(), /\bfile\b/, "nothing names the missing parameter `file`");
});

test("A5-7: a file that cannot be shown leaves the explorer as it was, and says why", { skip: "A5-7: not fixed yet" }, async (t) => {
  const { fake, folder, file, explorer } = await open(t, { setup: (f) => (f.files["tb/dump.fst"] = "") });
  fake.answers["GET /api/workspace/file"] = ({ query }) =>
    query.get("path") === "tb/dump.fst"
      ? { status: 400, body: { detail: "Cannot read file 'tb/dump.fst': dump.fst: a binary file, not text" } }
      : undefined;
  await folder("rtl").click();
  await folder("tb").click();
  await file("a.sv").click();
  await explorer.getByText("module a;").waitFor();
  await file("dump.fst").click();
  await sleep(500);

  assert.ok(await file("b.sv").isVisible(), `the file tree is gone: ${(await explorer.innerText()).split("\n").at(-1)}`);
  assert.match(await explorer.innerText(), /binary/);
});

test("A5-8: a spec that is not valid is not reported as missing", { skip: "A5-8: not fixed yet" }, async (t) => {
  const { page, explorer } = await open(t, {
    setup: (f) => (f.schema = { status: 422, body: { detail: "spec/soc_spec.json is not valid JSON: Expecting ',' delimiter: line 9 column 5" } }),
  });
  await page.getByRole("button", { name: "Schema" }).click();
  await sleep(300);
  const shown = await explorer.innerText();
  assert.doesNotMatch(shown, /No spec\/soc_spec\.json found/);
  assert.match(shown, /not valid/);
});

test("A5-9: pasted code keeps its lines", { skip: "A5-9: not fixed yet" }, async (t) => {
  const { fake, page, ctx, chatInput } = await open(t);
  const code = "assign a = b; // was: c\nassign d = e;";
  await ctx.grantPermissions(["clipboard-read", "clipboard-write"], { origin: fake.url });
  await page.evaluate((s: string) => navigator.clipboard.writeText(s), code);
  await chatInput.focus();
  await page.keyboard.press("Control+V");
  await chatInput.press("Enter");
  const { messages } = (await fake.nextChat()).body;
  assert.equal(messages.at(-1)?.content, code);
});

test("A5-10: the log keeps the spaces of a line, so that marks stand below what they mark", { skip: "A5-10: not fixed yet" }, async (t) => {
  const { fake, page, tool, runButton, tools } = await open(t);
  const [source, mark] = ["    7 |   assign q = d;", "      |          ^"];
  await tool("Verilator Lint").click();
  await runButton.click();
  (await fake.nextRun()).log("%Warning-WIDTHTRUNC: rtl/a.sv:7:12: ...", source, mark);
  await tools.getByText("^").waitFor();
  const [q, caret] = await page.evaluate(() => {
    /** Where on the screen the first `char` of the log's line with `having` is. */
    const xOf = (char: string, having: string) => {
      const walk = document.createTreeWalker(document.querySelector(".log-console")!, NodeFilter.SHOW_TEXT);
      for (let n = walk.nextNode() as Text | null; n; n = walk.nextNode() as Text | null) {
        const at = n.data.indexOf(char, Math.max(0, n.data.indexOf(having)));
        if (!n.data.includes(having) || at < 0) continue;
        const range = document.createRange();
        range.setStart(n, at);
        range.setEnd(n, at + 1);
        return Math.round(range.getBoundingClientRect().x);
      }
      return -1;
    };
    return [xOf("q", "assign q"), xOf("^", "^")];
  });
  assert.equal(source.indexOf("q"), mark.indexOf("^"));
  assert.equal(caret, q, "the ^ is not below the q");
});

test("A5-11: a run that prints 60,000 lines shows its result soon after it ended", { skip: "A5-11: not fixed yet" }, async (t) => {
  const { fake, tool, runButton, tools } = await open(t);
  await tool("Verilator Lint").click();
  await runButton.click();
  const run = await fake.nextRun();
  await becomes(async () => run.viewerCount > 0, 2000);
  for (let i = 0; i < 60_000; i++) {
    run.log(`cycle ${i}: valid=1 ready=1 data=0xdeadbeef`);
    if (i % 500 === 499) await sleep(25); // ~20,000 lines a second, as a printing simulation
  }
  run.finish("passed", "all printed");
  await tools.getByText("all printed").waitFor({ timeout: 10_000 }).catch(() => assert.fail("no result 10 s after the run ended"));
});

for (const [width, height] of [[360, 640], [390, 844], [768, 1024], [959, 700], [960, 700]]) {
  test(`at ${width} x ${height}, the chat, the files and the tools can all be used`, async (t) => {
    const { fake, page, chatInput, tool, runButton, file, folder, explorer, tools, messages } = await open(t, {
      context: { viewport: { width, height }, isMobile: width < 900, hasTouch: true },
    });
    const show = async (name: string) => {
      const button = page.getByRole("button", { name, exact: true });
      if (await button.isVisible()) await button.click();
    };
    const inside = async (what: Locator) => {
      const box = await what.boundingBox();
      assert.ok(box && box.x >= 0 && box.y >= 0 && box.x + box.width <= width && box.y + box.height <= height,
        `${await what.innerText()} is at ${JSON.stringify(box)}`);
    };
    // click() also fails for a button that is covered or not visible.
    await chatInput.fill("hello");
    await inside(page.getByRole("button", { name: "Send" }));
    await page.getByRole("button", { name: "Send" }).click();
    (await fake.nextChat()).end(...lintStarted(fake.addRun("77aa77aa", "verilator_lint").id), { type: "message", text: "hi" });

    await show("Files and tools");
    for (const { display_name } of TOOLS) await inside(tool(display_name));
    await tool("Verilator Lint").click();
    await inside(runButton);
    await runButton.click();
    (await fake.nextRun()).finish("passed", "Lint clean");
    await tools.getByText("Lint clean").waitFor();
    await folder("rtl").click();
    await file("a.sv").click();
    await explorer.getByText("module a;").waitFor();

    // With the parameters open, the log and the result can still be reached.
    await tool("SymbiYosys formal check").click();
    await page.getByRole("button", { name: "Params" }).click();
    for (const [i, value] of ["formal/a.sv", "a"].entries()) await tools.locator("input").nth(i).fill(value);
    await runButton.click();
    const formal = await fake.nextRun();
    formal.log("step 1");
    formal.finish("failed", "Assertion failed in step 3");
    for (const text of ["step 1", "Assertion failed in step 3"]) {
      await tools.getByText(text).click();
      await inside(tools.getByText(text));
    }

    // The badge of a run leads to its output, also from the chat of a narrow screen.
    await show("Agent");
    await messages.getByText("#77aa77aa").click();
    fake.runs.get("77aa77aa")!.finish("failed", "3 errors");
    await tools.getByText("3 errors").click();
  });
}

test("the page survives a translation by the browser", async (t) => {
  const { fake, page, ask, tool, tools, runButton, replyEnded } = await open(t);
  // What Chrome's translation does to a page: each text goes into a <font> element.
  const translate = () =>
    page.evaluate(() => {
      const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
      const texts: Text[] = [];
      while (walk.nextNode()) texts.push(walk.currentNode as Text);
      for (const text of texts) {
        const parent = text.parentElement!;
        if (!parent.translate || parent.tagName === "FONT" || !text.data.trim()) continue;
        const font = document.createElement("font");
        text.replaceWith(font);
        font.append(text);
      }
    });
  (await ask("my question")).end({ type: "message", text: "the answer" });
  await replyEnded();
  await tool("Verilator Lint").click();
  await runButton.click();
  const run = await fake.nextRun();
  await sleep(200);
  await translate();
  run.finish("passed", "ok");
  await sleep(500);
  assert.equal(await page.locator("font").count(), 0, "the page lets the browser translate it");
  assert.match(await page.locator("body").innerText(), /my question/, "the page is blank");
  assert.match(await tools.innerText(), /PASSED: ok/);
});

test("A5-14: Enter that ends an IME composition does not send the message", { skip: "A5-14: not fixed yet" }, async (t) => {
  const { fake, chatInput } = await open(t);
  await chatInput.fill("カウンタ");
  await chatInput.evaluate((el: HTMLElement) =>
    el.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", isComposing: true, bubbles: true, cancelable: true })),
  );
  await sleep(300);
  assert.equal(fake.unreadChats, 0, "the message was sent while it was being composed");
  assert.equal(await chatInput.inputValue(), "カウンタ");
});

test("A5-15: a double click on Send does not stop the reply", { skip: "A5-15: not fixed yet" }, async (t) => {
  const { fake, page, chatInput } = await open(t);
  await chatInput.fill("run the simulation");
  await page.getByRole("button", { name: "Send" }).dblclick();
  const chat = await fake.nextChat();
  await sleep(300);
  assert.equal(chat.closed, false, "the second click stopped the request that the first one sent");
});

test("A5-16: what is typed as a parameter does not go to another tool", { skip: "A5-16: not fixed yet" }, async (t) => {
  const { fake, page, ask, tool, tools } = await open(t);
  await tool("SymbiYosys formal check").click();
  await tools.getByRole("button", { name: /Params/ }).click();
  const chat = await ask("lint it");
  await tools.getByLabel("files").click();
  await page.keyboard.type("rtl_gen/mk");
  const run = fake.addRun("agent1", "verilator_lint");
  chat.send(...lintStarted(run.id));
  await becomes(async () => run.viewerCount > 0, 2000);
  await sleep(100);
  await page.keyboard.type("GCD.v");
  await tool("Verilator Lint").click();
  assert.equal(await tools.getByLabel("files").inputValue(), "", "the lint got the end of the formal check's file name");
});

test("A5-17: picking an example does not delete a half-written message", { skip: "A5-17: not fixed yet" }, async (t) => {
  const { page, chatInput } = await open(t);
  await chatInput.fill("my half-written question");
  await page.getByRole("button", { name: /Help/ }).click();
  await page.locator(".help-prompt").first().click();
  await sleep(200);
  assert.match(await chatInput.inputValue(), /my half-written question/);
});

test("A5-18: scrolled up, the log and the chat stay where they are when more arrives", { skip: "A5-18: not fixed yet" }, async (t) => {
  const { fake, tool, runButton, page, ask, messages } = await open(t);
  await tool("Verilator Lint").click();
  await runButton.click();
  const run = await fake.nextRun();
  run.log(...Array.from({ length: 300 }, (_, i) => `line ${i}`));
  await page.getByText("line 299").waitFor();
  const log = page.locator(".log-output");
  await log.evaluate((el: HTMLElement) => (el.scrollTop = 0));
  run.log("one more");
  await sleep(300);
  assert.equal(await log.evaluate((el: HTMLElement) => el.scrollTop), 0, "the log jumped to its end");

  const chat = await ask("explain");
  chat.send({ type: "thinking", step: 1, text: "a line\n".repeat(200) });
  await sleep(1500); // the smooth scroll to the end
  await messages.evaluate((el: HTMLElement) => (el.scrollTop = 0));
  chat.send({ type: "tool_start", step: 2, tool: "read_file", args: {} });
  await sleep(1500);
  assert.equal(await messages.evaluate((el: HTMLElement) => el.scrollTop), 0, "the chat jumped to its end");
});

test("A5-20: the schema view shows only the blocks of the spec, also after two had the same id", { skip: "A5-20: not fixed yet" }, async (t) => {
  const block = (id: string, type: string) => ({ id, type, clock: "clk", role: "slave", bus: "axi", base_addr: null, size: null });
  const spec = (...blocks: object[]) => ({ status: 200, body: { name: "soc", clocks: [], blocks, connections: [] } });
  const { fake, page, explorer } = await open(t, { setup: (f) => (f.schema = spec(block("ram_0", "ram"), block("ram_0", "rom"))) });
  await page.getByRole("button", { name: "Schema" }).click();
  await explorer.getByText("(rom)").waitFor();
  fake.schema = spec(block("dma_0", "dma"));
  await page.getByRole("button", { name: /Refresh/ }).click();
  await explorer.getByText("dma_0").waitFor();
  assert.doesNotMatch(await explorer.innerText(), /ram_0/, "a block that is no longer in the spec is still shown");
});

test("A5-21: the file tree can be reached with the keyboard", { skip: "A5-21: not fixed yet" }, async (t) => {
  const { page, folder } = await open(t);
  await folder("rtl").waitFor();
  let reached = false;
  for (let i = 0; i < 30 && !reached; i++) {
    await page.keyboard.press("Tab");
    reached = await page.evaluate(() => Boolean(document.activeElement?.closest(".explorer-tree")));
  }
  assert.ok(reached, "30 times Tab, and never in the file tree");
});

test("A5-22: after a reply, the user can type the next message at once", { skip: "A5-22: not fixed yet" }, async (t) => {
  const { page, ask, chatInput, replyEnded } = await open(t);
  (await ask("first")).end({ type: "message", text: "done" });
  await replyEnded();
  await page.keyboard.type("second");
  assert.equal(await chatInput.inputValue(), "second");
});

test("A5-23: the Tools pane recovers from one failed request for the list of tools", { skip: "A5-23: not fixed yet" }, async (t) => {
  let asked = 0;
  const { fake, ask, tools } = await open(t, {
    setup: (f) => (f.answers["GET /api/tools"] = () => (asked++ ? undefined : { status: 502, body: {} })),
  });
  const run = fake.addRun("agent1", "verilator_lint");
  run.finish("failed", "2 errors");
  (await ask("lint it")).send(...lintStarted(run.id));
  const again = tools.getByRole("button", { name: /retry|reload|try again/i });
  if (await again.isVisible()) await again.click();
  assert.ok(await becomes(async () => /2 errors/.test(await tools.innerText()), 8000), `after 8 s: ${(await tools.innerText()).split("\n").at(-1)}`);
});

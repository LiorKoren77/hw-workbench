/// <reference lib="dom" />
// What the user sees in the built page, against the fake server (fake-server.ts). See browser.ts for
// the environment.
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

test("the agent is told that an earlier reply was stopped or failed", async (t) => {
  const plan = "I will correct rtl/a.sv and simulate it.";
  /** The request after a first reply that ended in the given way. */
  const requestAfter = async (how: "finished" | "stopped" | "failed" | "failed after an edit") => {
    const { ask, stopReply, replyEnded, messages } = await open(t);
    const chat = await ask("Correct the counter.");
    if (how === "finished") chat.end({ type: "message", text: plan });
    else if (how === "failed after an edit") {
      chat.end(
        { type: "tool_start", step: 1, tool: "write_file", args: { path: "rtl/a.sv", content: "module a;" } },
        { type: "tool_end", step: 1, tool: "write_file", result: { ok: true, path: "rtl/a.sv" } },
        { type: "error", error: "The model did not answer within 120 s" },
      );
    } else {
      chat.send({ type: "thinking", step: 1, text: plan });
      await becomes(async () => (await messages.innerText()).includes(plan), 2000);
      if (how === "stopped") await stopReply();
      else chat.end({ type: "error", error: "The model did not answer within 120 s" });
    }
    await replyEnded();
    return (await ask("Go on.")).body;
  };

  /** What the agent gets of its first reply. */
  const replyAfter = async (how: Parameters<typeof requestAfter>[0]) => {
    const { messages } = await requestAfter(how);
    assert.deepEqual(messages.map((m) => m.role), ["user", "assistant", "user"]);
    return messages[1].content;
  };
  assert.equal(await replyAfter("finished"), plan);
  const stopped = await replyAfter("stopped");
  assert.ok(stopped.startsWith(plan) && /user stopped this reply/.test(stopped), stopped);
  assert.match(await replyAfter("failed"), /this reply failed before its end\. The page saw no tool call\./);
  assert.match(await replyAfter("failed after an edit"), /write_file "rtl\/a\.sv" \(done\)/);
});

test("a reply whose connection ends without an answer is not shown as a finished one", async (t) => {
  const { ask, messages, replyEnded } = await open(t);
  for (const how of ["closed", "lost"]) {
    const chat = await ask(`Check it (${how}).`);
    chat.send({ type: "tool_start", step: 1, tool: "read_file", args: {} });
    await messages.getByText("⏳").waitFor();
    if (how === "closed") chat.end();
    else chat.drop();
    await replyEnded();
    const reply = await messages.locator(".msg-agent").last().innerText();
    assert.match(reply, /Error: /, how);
    assert.match(reply, /read_file\s*— not finished/, how);
  }
  const { messages: sent } = (await ask("Go on.")).body;
  const replies = sent.filter((m) => m.role === "assistant").map((m) => m.content);
  assert.equal(replies.length, 2);
  for (const reply of replies) assert.match(reply, /this reply failed before its end.*read_file \(unfinished\)/);
});

test("a stopped reply says so, and none of its steps goes on running", async (t) => {
  const { ask, stopReply, messages, replyEnded } = await open(t);
  const chat = await ask("Check the design.");
  chat.send({ type: "thinking", step: 1, text: "Let me look at it." }, ...lintStarted("run9"));
  await becomes(async () => (await messages.innerText()).includes("verilator_lint"), 2000);
  await stopReply();
  await replyEnded();

  const reply = await messages.locator(".msg-agent").last().innerText();
  assert.match(reply, /stopped|cancel|interrupted/i);
  assert.ok(!reply.includes("⏳"), "a step still shows as running");
});

test("a run in the Tools pane that writes a file updates the open file", async (t) => {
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

test("a run of the agent that ends after the reply was stopped updates the explorer", async (t) => {
  const { fake, ask, stopReply, replyEnded, explorer, folder, file } = await open(t);
  await folder("rtl").click();
  const run = fake.addRun("agent1", "verilator_lint");
  (await ask("lint it")).send(...lintStarted(run.id));
  await becomes(async () => run.viewerCount > 0, 2000);
  await stopReply();
  await replyEnded();
  await sleep(500); // the page has asked for the files, before the server has ended the run
  fake.files["rtl/left.sv"] = "// written at the end\n";
  assert.equal(await file("left.sv").count(), 0);
  run.finish("failed", "Run cancelled");
  await explorer.getByText("left.sv").waitFor({ timeout: 3000 });
});

test("a refused run says which parameter is wrong", async (t) => {
  const { fake, tool, runButton, tools } = await open(t);
  await runButton.click(); // the first tool, as a first visitor would
  await tools.getByText("file: Field required").waitFor();
  await tools.getByLabel("file *").fill("bh/GCD.bs"); // the parameters are shown now
  await runButton.click();
  assert.deepEqual((await fake.nextRun()).params, { file: "bh/GCD.bs" });

  // The server's words also for how the values go together, and for a list in a list.
  await tool("Verilator Lint").click();
  fake.answers["POST /api/runs"] = () => ({
    status: 422,
    body: { detail: [{ type: "value_error", loc: [], msg: "Value error, abc_pdr needs prove" }, { type: "x", loc: ["files", 0], msg: "Bad name" }] },
  });
  await runButton.click();
  await tools.getByText("Value error, abc_pdr needs prove; files.0: Bad name").waitFor();
  fake.answers["POST /api/runs"] = () => ({ status: 502, body: "" });
  await runButton.click();
  await tools.getByText("Failed to start run: 502").waitFor();
});

test("a parameter with fixed values is chosen from them", async (t) => {
  const { fake, page, tool, runButton, tools } = await open(t);
  await tool("SymbiYosys formal check").click();
  await page.getByRole("button", { name: "Params" }).click();
  const mode = tools.getByLabel("mode");
  assert.deepEqual(await mode.locator("option").allInnerTexts(), ["bmc (default)", "bmc", "prove", "cover"]);
  await tools.getByLabel("files *").fill("formal/a.sv, formal/b.sv");
  await tools.getByLabel("top *").fill("a");
  await runButton.click();
  const first = await fake.nextRun();
  assert.deepEqual(first.params, { files: ["formal/a.sv", "formal/b.sv"], top: "a" });
  first.finish("passed", "Holds");
  await tools.getByText("Holds").waitFor();
  await mode.selectOption("prove");
  await runButton.click();
  assert.equal((await fake.nextRun()).params.mode, "prove");
});

test("a file that cannot be shown leaves the explorer as it was, and says why", async (t) => {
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
  assert.match(await explorer.innerText(), /module a;/, "the open file stays");
  await file("b.sv").click();
  await explorer.getByText("module b;").waitFor();
  assert.doesNotMatch(await explorer.innerText(), /binary/);
});

test("a refresh that fails says so, and keeps the tree, the open file and the spec", async (t) => {
  const { fake, page, folder, file, explorer } = await open(t);
  await folder("rtl").click();
  await file("a.sv").click();
  await explorer.getByText("module a;").waitFor();
  for (const what of ["tree", "schema", "file"]) fake.answers[`GET /api/workspace/${what}`] = () => ({ status: 502, body: "" });
  await page.getByRole("button", { name: /Refresh/ }).click();
  await explorer.getByText("Failed to load the workspace tree: 502").waitFor();
  assert.ok(await file("b.sv").isVisible());
  assert.match(await explorer.innerText(), /module a;/);
  await page.getByRole("button", { name: "Schema" }).click();
  await explorer.getByText("Failed to load spec/soc_spec.json: 502. Below is the spec that was loaded before.").waitFor();
  await explorer.getByText("SoC: soc").waitFor();
  fake.answers = {};
  await page.getByRole("button", { name: /Refresh/ }).click();
  assert.ok(await becomes(async () => !/Failed/.test(await explorer.innerText()), 3000));
});

test("text that reorders the characters around it cannot pass as code in the explorer", async (t) => {
  // Without the marks it reads: /* check only in reset */ if (1'b0) {. In the file it is one long comment.
  const line = "/* check \u202e } \u2066if (1'b0)\u2069 \u2066 only in reset */";
  const { folder, file, explorer, page } = await open(t, {
    setup: (f) => Object.assign(f.files, { "rtl/a.sv": `${line}\n  assert (ok);\n// \u200e\u200f\u061c\n`, "rtl/c\u202evs.txt": "plain\n" }),
  });
  await folder("rtl").click();
  await file("a.sv").click();
  await explorer.getByText("assert (ok);").waitFor();
  const shown = (await page.locator(".code-text").textContent()) ?? "";
  assert.ok(shown.startsWith("/* check ⟨U+202E⟩ } ⟨U+2066⟩if (1'b0)⟨U+2069⟩ ⟨U+2066⟩ only in reset */"), shown);
  assert.ok(shown.includes("// ⟨U+200E⟩⟨U+200F⟩⟨U+061C⟩"), shown);
  await explorer.getByText("hidden characters").waitFor();
  await file("c⟨U+202E⟩vs.txt").click(); // the server still gets its real name
  await explorer.getByText("plain").waitFor();
  assert.equal(await explorer.getByText("hidden characters").count(), 0);
  assert.doesNotMatch((await explorer.textContent()) ?? "", /[\u202a-\u202e\u2066-\u2069]/);
});

test("a spec that is not valid is not reported as missing", async (t) => {
  const { page, explorer } = await open(t, {
    setup: (f) => (f.schema = { status: 422, body: { detail: "spec/soc_spec.json is not valid JSON: Expecting ',' delimiter: line 9 column 5" } }),
  });
  await page.getByRole("button", { name: "Schema" }).click();
  await sleep(300);
  const shown = await explorer.innerText();
  assert.doesNotMatch(shown, /No spec\/soc_spec\.json found/);
  assert.match(shown, /not valid JSON.*line 9 column 5/);
});

test("pasted code keeps its lines", async (t) => {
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

test("Shift+Enter starts a new line, and the first line keeps its indentation", async (t) => {
  const { fake, page, chatInput } = await open(t);
  await chatInput.focus();
  for (const key of ["Shift+Enter", "Space", "Space", "a", "Shift+Enter", "b", "Shift+Enter"]) await page.keyboard.press(key);
  assert.equal(fake.unreadChats, 0);
  await page.keyboard.press("Enter");
  assert.equal((await fake.nextChat()).body.messages.at(-1)?.content, "  a\nb");
  assert.equal(await chatInput.inputValue(), "");
});

test("the log keeps the spaces of a line, so that marks stand below what they mark", async (t) => {
  const { fake, page, tool, runButton, tools } = await open(t);
  const [source, mark] = ["    7 |   assign q = d;", "      |          ^"];
  // Wider than the pane.
  const long = `    9 |   assign p = ${"d + ".repeat(80)}r;`;
  const below = `      |${"~".padStart(long.indexOf("r;") - 6)}`;
  await tool("Verilator Lint").click();
  await runButton.click();
  (await fake.nextRun()).log("%Warning-WIDTHTRUNC: rtl/a.sv:7:12: ...", source, mark, long, below);
  await tools.getByText("~").waitFor();
  const [q, caret, r, tilde] = await page.evaluate(() => {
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
    return [xOf("q", "assign q"), xOf("^", "^"), xOf("r", "r;"), xOf("~", "~")];
  });
  assert.equal(source.indexOf("q"), mark.indexOf("^"));
  assert.equal(caret, q, "the ^ is not below the q");
  assert.equal(long.indexOf("r;"), below.indexOf("~"));
  assert.equal(tilde, r, "in a line wider than the pane, the ~ is not below the r");
  const message = tools.locator(".log-output > div").first();
  assert.ok(await message.evaluate((el: HTMLElement) => getComputedStyle(el).whiteSpace !== "pre"), "a message wraps");
});

test("a run that prints 60,000 lines shows its result soon after it ended", async (t) => {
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
  const log = (await tools.locator(".log-output").innerText()).trim().split("\n");
  assert.equal(log[0], "[... 54000 earlier lines are not shown ...]");
  assert.deepEqual([log.length, log[1], log.at(-1)].map((x) => String(x).split(":")[0]), ["6001", "cycle 54000", "cycle 59999"]);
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

test("Enter that ends an IME composition does not send the message", async (t) => {
  const { fake, chatInput } = await open(t);
  await chatInput.fill("カウンタ");
  await chatInput.evaluate((el: HTMLElement) => {
    const enter = { key: "Enter", bubbles: true, cancelable: true };
    el.dispatchEvent(new KeyboardEvent("keydown", { ...enter, isComposing: true }));
    el.dispatchEvent(new KeyboardEvent("keydown", { ...enter, keyCode: 229 })); // Safari, after the composition
  });
  await sleep(300);
  assert.equal(fake.unreadChats, 0, "the message was sent while it was being composed");
  assert.equal(await chatInput.inputValue(), "カウンタ");
});

test("a double click on Send does not stop the reply", async (t) => {
  const { fake, page, chatInput, stopReply } = await open(t);
  await chatInput.fill("run the simulation");
  await page.getByRole("button", { name: "Send" }).dblclick();
  const chat = await fake.nextChat();
  await sleep(300);
  assert.equal(chat.closed, false, "the second click stopped the request that the first one sent");
  await stopReply();
  assert.ok(await becomes(async () => chat.closed, 2000), "a later click stops it");
});

test("what is typed as a parameter does not go to another tool", async (t) => {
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
  await tool("SymbiYosys formal check").click();
  assert.equal(await tools.getByLabel("files").inputValue(), "rtl_gen/mkGCD.v");
});

test("the Tools pane shows the tool that the agent runs, while the user is not at work in it", async (t) => {
  const { fake, ask, tool, tools } = await open(t);
  await tool("SymbiYosys formal check").click();
  const chat = await ask("lint it");
  chat.send(...lintStarted(fake.addRun("agent1", "verilator_lint").id));
  await tools.getByRole("button", { name: "Verilator Lint", pressed: true }).waitFor();
  await tools.getByRole("button", { name: "Agent's run #agent1: running", pressed: true }).waitFor();
});

test("picking an example does not delete a half-written message", async (t) => {
  const { page, chatInput } = await open(t);
  await chatInput.fill("my half-written question");
  const examples = page.locator(".help-prompt");
  const pick = async (i: number) => {
    await page.getByRole("button", { name: /Help/ }).click();
    const text = (await examples.nth(i).innerText()).replace(/^“|”$/g, "");
    await examples.nth(i).click();
    await sleep(200);
    return text;
  };
  const first = await pick(0);
  assert.equal(await chatInput.inputValue(), `my half-written question\n\n${first}`);
  await chatInput.fill("");
  await pick(0);
  const second = await pick(1);
  assert.equal(await chatInput.inputValue(), second, "only the last one, if the user wrote nothing");
});

test("scrolled up, the log and the chat stay where they are when more arrives", async (t) => {
  const { fake, tool, runButton, page, ask, messages, replyEnded } = await open(t);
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
  const atEnd = (what: Locator) => what.evaluate((el: HTMLElement) => el.scrollHeight - el.scrollTop - el.clientHeight < 2);
  await log.evaluate((el: HTMLElement) => (el.scrollTop = el.scrollHeight));
  await sleep(100);
  run.log(...Array.from({ length: 50 }, (_, i) => `more ${i}`));
  await page.getByText("more 49").waitFor();
  assert.ok(await atEnd(log), "at the end again, and it does not follow");
  await log.evaluate((el: HTMLElement) => (el.scrollTop = 0));
  await sleep(100);
  run.finish("passed", "ok");
  await runButton.click();
  const next = await fake.nextRun();
  next.log(...Array.from({ length: 300 }, (_, i) => `next ${i}`));
  await page.getByText("next 299").waitFor();
  assert.ok(await atEnd(log), "a new run is not followed");

  const chat = await ask("explain");
  chat.send({ type: "thinking", step: 1, text: "a line\n".repeat(200) });
  await sleep(1500); // the smooth scroll to the end
  await messages.evaluate((el: HTMLElement) => (el.scrollTop = 0));
  chat.send({ type: "tool_start", step: 2, tool: "read_file", args: {} });
  await sleep(1500);
  assert.equal(await messages.evaluate((el: HTMLElement) => el.scrollTop), 0, "the chat jumped to its end");
  chat.end({ type: "message", text: "done" });
  await replyEnded();
  await ask("and now?");
  assert.ok(await becomes(() => atEnd(messages), 1000), "the user's own message is not in view");
});

for (const [what, text] of [["changes", "x"], ["gets lower", "x\ny\nz"], ["gets lower without a render", ""]]) {
  test(`the chat does not jump back when it ${what} in the moment after the user scrolled up`, async (t) => {
    const { page, ask, messages } = await open(t);
    const chat = await ask("explain");
    chat.send({ type: "thinking", step: 1, text: "a line\n".repeat(200) });
    await page.getByText("a line").first().waitFor();
    await sleep(300);
    // Both in one frame: the browser tells of the scrolling only with the next one.
    const [before, after] = await messages.evaluate((el: HTMLElement, text) => {
      const from = el.scrollTop;
      requestAnimationFrame(() => {
        el.scrollTop = 0;
        const input = document.querySelector<HTMLTextAreaElement>(".chat-input-row textarea")!;
        if (!text) return (input.style.minHeight = "200px");
        Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(input, text);
        input.dispatchEvent(new Event("input", { bubbles: true }));
      });
      return new Promise<number[]>((done) => setTimeout(() => done([from, el.scrollTop]), 200));
    }, text);
    assert.ok(before > 1000, "the chat was not at its end before");
    assert.equal(after, 0, "the chat jumped to its end");
  });
}

test("the user's own message is shown when they send it in the moment after they scrolled up", async (t) => {
  const { fake, ask, messages, replyEnded, chatInput } = await open(t);
  const chat = await ask("explain");
  chat.end({ type: "message", text: "a line\n".repeat(200) });
  await replyEnded();
  await chatInput.fill("and now?");
  await sleep(300);
  const fromEnd = await messages.evaluate((el: HTMLElement) => {
    el.scrollTop = 0;
    const input = document.querySelector<HTMLTextAreaElement>(".chat-input-row textarea")!;
    input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true }));
    return new Promise<number>((done) => setTimeout(() => done(el.scrollHeight - el.scrollTop - el.clientHeight), 200));
  });
  await fake.nextChat();
  assert.ok(fromEnd < 2, `the message is ${fromEnd} px below what the user sees`);
});

/** How far the end of what is in the element is below what the user sees. */
const below = (what: Locator) => what.evaluate((el: HTMLElement) => el.scrollHeight - el.scrollTop - el.clientHeight);

test("turning a phone leaves the chat at its end, and it goes on following", async (t) => {
  const { page, ask, messages, replyEnded } = await open(t, { context: { viewport: { width: 390, height: 844 } } });
  // Its lines wrap in other places when the phone is turned, above what the user sees.
  (await ask("first")).end({ type: "message", text: "words that fill more than a line on a phone ".repeat(150) });
  await replyEnded();
  const chat = await ask("explain");
  chat.send({ type: "thinking", step: 1, text: "short\n".repeat(80) });
  await page.getByText("short").first().waitFor();
  for (const [width, height] of [[844, 390], [390, 844]]) {
    await page.setViewportSize({ width, height });
    await sleep(200);
    assert.ok((await below(messages)) < 2, `not at its end at ${width} x ${height}`);
    chat.send({ type: "thinking", step: 2, text: `wide ${width}\n`.repeat(20) });
    await page.getByText(`wide ${width}`).first().waitFor();
    assert.ok((await below(messages)) < 2, `does not follow at ${width} x ${height}`);
  }
});

test("content that gets shorter, and longer again, is still followed", async (t) => {
  const { page, ask, messages } = await open(t);
  const chat = await ask("explain");
  chat.send({ type: "thinking", step: 1, text: "a line\n".repeat(200) });
  await page.getByText("a line").first().waitFor();
  await sleep(200);
  // All before the browser's next frame, so before any scroll event.
  await messages.evaluate(async (el: HTMLElement) => {
    const input = document.querySelector<HTMLTextAreaElement>(".chat-input-row textarea")!;
    const render = async (text: string) => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(input, text);
      input.dispatchEvent(new Event("input", { bubbles: true }));
      await Promise.resolve();
    };
    const [question, reply] = [...el.children].slice(-2) as HTMLElement[];
    question.style.height = "2000px";
    await render("x");
    reply.style.height = "1000px";
    reply.style.overflow = "hidden";
    await render("xy");
    reply.style.height = "";
    await render("xyz");
  });
  assert.ok((await below(messages)) < 2, "it stopped following");
});

test("Safari's elastic scrolling past an edge does not count as scrolling up", async (t) => {
  const { fake, page, ask, messages, replyEnded, chatInput } = await open(t);
  const chat = await ask("explain");
  chat.send({ type: "thinking", step: 1, text: "a line\n".repeat(200) });
  await page.getByText("a line").first().waitFor();
  await sleep(200);
  // There, scrollTop goes beyond the edges for a moment. Chromium's does not: it is made to say so.
  const beyond = (...px: number[]) =>
    messages.evaluate((el: HTMLElement, px) => {
      const real = Object.getOwnPropertyDescriptor(Element.prototype, "scrollTop")!;
      let extra = 0;
      Object.defineProperty(el, "scrollTop", {
        configurable: true,
        get: () => real.get!.call(el) + extra,
        set: (top) => ((extra = 0), real.set!.call(el, top)),
      });
      for (extra of px.slice(0, -1)) el.dispatchEvent(new Event("scroll"));
      extra = px.at(-1)!;
    }, px);
  await beyond(60, 20); // on its way back, and the event for 20 is still to come
  chat.end({ type: "message", text: "more\n".repeat(20) });
  await replyEnded();
  assert.ok((await below(messages)) < 2, "it stopped following after the end");
  await chatInput.fill("and now?");
  await messages.evaluate((el: HTMLElement) => (el.scrollTop = 0));
  await sleep(200);
  await beyond(-40);
  await chatInput.press("Enter");
  await fake.nextChat();
  assert.ok((await below(messages)) < 2, "the user's own message is not in view");
});

for (const phone of [false, true]) {
  test(`scrolled up, the log stays where it is when its first lines are dropped${phone ? ", on a phone held sideways" : ""}`, async (t) => {
    const { fake, tool, runButton, page, tools } = await open(t, {
      context: phone ? { viewport: { width: 568, height: 320 }, isMobile: true, hasTouch: true } : {},
    });
    if (phone) await page.getByRole("button", { name: "Files and tools" }).click();
    await tool("Verilator Lint").click();
    await runButton.click();
    const run = await fake.nextRun();
    run.log(...Array.from({ length: 6000 }, (_, i) => `line ${i}.`));
    await page.getByText("line 5999.").waitFor();
    const line = page.getByText("line 3000.");
    const log = page.locator(".log-output");
    await log.evaluate((el: HTMLElement) => (el.scrollTop = el.children[3000].getBoundingClientRect().top - el.children[0].getBoundingClientRect().top));
    // On the phone, the pane too is scrolled: the upper edge of the log is not in view.
    await tools.evaluate((el: HTMLElement) => (el.scrollTop = el.scrollHeight));
    await sleep(200);
    const edgeInView = await log.evaluate((el: HTMLElement) => {
      const { left, top } = el.getBoundingClientRect();
      return el.contains(document.elementFromPoint(left + 12, top + 12));
    });
    assert.equal(edgeInView, !phone);
    // Setting the place where it already is would end a flick on a phone.
    await log.evaluate((el: HTMLElement) => {
      const { get, set } = Object.getOwnPropertyDescriptor(Element.prototype, "scrollTop")!;
      el.dataset.set = "0";
      Object.defineProperty(el, "scrollTop", {
        get,
        set(value) {
          this.dataset.set = String(Number(this.dataset.set) + 1);
          set!.call(this, value);
        },
      });
    });
    let before = (await line.boundingBox())?.y ?? NaN;
    for (const part of [1, 2, 3]) {
      if (part === 3) {
        // The user scrolls up by 30 px, and lines are dropped before the page hears of it.
        await log.evaluate((el: HTMLElement) => {
          window.addEventListener("scroll", (e) => e.stopImmediatePropagation(), { capture: true });
          el.scrollTop -= 30;
        });
        before += 30;
      }
      run.log(...Array.from({ length: 700 }, (_, i) => `part ${part}, ${i}.`));
      await page.getByText(`[... ${part * 700} earlier lines`).waitFor({ state: "attached" });
      await sleep(200);
      const now = (await line.boundingBox())?.y;
      assert.ok(Math.abs((now ?? NaN) - before) < 2, `the line moved from ${before} to ${now}`);
    }
    const times = await log.getAttribute("data-set");
    run.finish("passed", "ok"); // renders, but moves nothing in the log
    await tools.getByText("PASSED:").waitFor();
    assert.equal(await log.getAttribute("data-set"), times);
  });
}

test("the schema view shows only the blocks of the spec, also after two had the same id", async (t) => {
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

test("the file tree can be reached with the keyboard", async (t) => {
  const { page, folder, file, explorer } = await open(t);
  await folder("rtl").waitFor();
  let reached = false;
  for (let i = 0; i < 30 && !reached; i++) {
    await page.keyboard.press("Tab");
    reached = await page.evaluate(() => Boolean(document.activeElement?.closest(".explorer-tree")));
  }
  assert.ok(reached, "30 times Tab, and never in the file tree");
  await folder("rtl").focus();
  await page.keyboard.press("Enter");
  await page.keyboard.press("Tab");
  await page.keyboard.press("Enter");
  await explorer.getByText("module a;").waitFor();
  assert.equal(await file("a.sv").getAttribute("aria-current"), "true");
});

test("the keyboard stays in the Help dialog, and then goes back to where it was", async (t) => {
  const { page, chatInput } = await open(t);
  const help = page.getByRole("button", { name: /Help/ }).first();
  const focusIn = (selector: string) => page.evaluate((s: string) => Boolean(document.activeElement?.closest(s)), selector);
  await help.focus();
  await page.keyboard.press("Enter");
  await page.getByRole("dialog").waitFor();
  for (let i = 0; i < 40; i++) {
    await page.keyboard.press("Tab");
    assert.ok(!(await focusIn(".app-shell")), `after ${i + 1} times Tab the focus is behind the dialog`);
  }
  await page.keyboard.press("Escape");
  await page.getByRole("dialog").waitFor({ state: "detached" });
  assert.ok(await focusIn(".top-bar-link"), "the focus is lost");
  await page.keyboard.press("Enter");
  await page.locator(".help-prompt").first().click();
  assert.ok(await chatInput.evaluate((el: HTMLElement) => el === document.activeElement), "an example is ready to be sent");
});

test("after a reply, the user can type the next message at once", async (t) => {
  const { fake, page, ask, chatInput, replyEnded } = await open(t);
  (await ask("first")).end({ type: "message", text: "done" });
  await replyEnded();
  await page.keyboard.type("second");
  assert.equal(await chatInput.inputValue(), "second");
  // The button that has the focus after a click on it is gone while the reply runs.
  await page.getByRole("button", { name: "Send" }).click();
  (await fake.nextChat()).end({ type: "message", text: "done" });
  await replyEnded();
  await page.keyboard.type("third");
  assert.equal(await chatInput.inputValue(), "third");
});

test("the next message can be written while a reply runs, and Enter does not send or lose it", async (t) => {
  const { fake, page, ask, chatInput, replyEnded } = await open(t);
  const chat = await ask("first");
  await page.keyboard.type("second");
  await page.keyboard.press("Enter");
  await sleep(200);
  assert.equal(fake.unreadChats, 0);
  chat.end({ type: "message", text: "done" });
  await replyEnded();
  assert.equal(await chatInput.inputValue(), "second");
  await page.getByRole("button", { name: "Send" }).click();
  assert.equal((await fake.nextChat()).body.messages.at(-1)?.content, "second");
});

test("the Tools pane recovers from one failed request for the list of tools", async (t) => {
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
  await tools.getByRole("button", { name: "Verilator Lint" }).waitFor({ timeout: 8000 });
});

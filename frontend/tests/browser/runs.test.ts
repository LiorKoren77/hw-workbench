/// <reference lib="dom" />
// Runs in the Tools pane: whose run is shown, and what is shown when its connection is lost.
import assert from "node:assert/strict";
import { test } from "node:test";
import { becomes, open, sleep } from "./browser.ts";

const lintStarted = (runId: string) => [
  { type: "tool_start", step: 1, tool: "verilator_lint", args: {} },
  { type: "run_started", step: 1, tool: "verilator_lint", run_id: runId },
];

test("the user's own run is not replaced by another run of the same tool", async (t) => {
  const { fake, tool, runButton, tools, ask } = await open(t);
  await tool("Verilator Lint").click();
  await runButton.click();
  const mine = await fake.nextRun();
  mine.log("%Error: rtl/a.sv:3: syntax error");

  const chat = await ask("lint rtl/b.sv");
  const other = fake.addRun("77aa77aa", "verilator_lint");
  chat.send(...lintStarted(other.id));
  await becomes(async () => other.viewerCount > 0, 2000);
  other.log("checking rtl/b.sv");
  other.finish("passed", "No problems found");
  mine.finish("failed", "2 errors in rtl/a.sv");
  await sleep(500);

  // The user sees their own result, or at least which run the shown one is of.
  const shown = await tools.innerText();
  assert.ok(shown.includes("2 errors in rtl/a.sv") || shown.includes(other.id), `the user's failed run shows: ${shown.split("\n").at(-1)}`);
});

test("a lost connection does not make a run look ended without a result", async (t) => {
  const { fake, tool, runButton, tools } = await open(t);
  const resultOrReason = () => becomes(async () => /3 errors|connection|disconnect|lost|not known/i.test(await tools.innerText()), 8000);

  await tool("Verilator Lint").click();
  await runButton.click();
  const cut = await fake.nextRun();
  cut.log("line 1");
  await becomes(async () => (await tools.innerText()).includes("line 1"), 2000);
  cut.drop();
  await sleep(200);
  cut.finish("failed", "3 errors");
  assert.ok(await resultOrReason(), `connection lost, the pane shows: ${(await tools.innerText()).split("\n").slice(-2).join(" / ")}`);
});

test("the user's run and the agent's run of a tool are both there, each with its name", async (t) => {
  const { fake, tool, runButton, tools, ask } = await open(t);
  await tool("Verilator Lint").click();
  await runButton.click();
  const mine = await fake.nextRun();
  mine.finish("failed", "2 errors in rtl/a.sv");
  await tools.getByText("2 errors in rtl/a.sv").waitFor();

  // The user's run has ended: the agent's new one is shown, and says that it is the agent's.
  const other = fake.addRun("77aa77aa", "verilator_lint");
  (await ask("lint rtl/b.sv")).send(...lintStarted(other.id));
  other.finish("passed", "Lint clean");
  await tools.getByText("Lint clean").waitFor();
  assert.ok(!(await tools.innerText()).includes("2 errors in rtl/a.sv"));
  await tools.getByRole("button", { name: "Agent's run #77aa77aa: passed", pressed: true }).waitFor();

  await tools.getByRole("button", { name: `Your run #${mine.id}: failed`, pressed: false }).click();
  await tools.getByText("2 errors in rtl/a.sv").waitFor();
  assert.ok(!(await tools.innerText()).includes("Lint clean"));
});

test("a click on a badge shows that run while the user's own goes on", async (t) => {
  const { fake, tool, runButton, tools, messages, ask, replyEnded } = await open(t);
  const other = fake.addRun("77aa77aa", "verilator_lint");
  other.finish("passed", "Lint clean");
  (await ask("lint rtl/b.sv")).end(...lintStarted(other.id), { type: "message", text: "Clean." });
  await replyEnded();
  await tool("Verilator Lint").click();
  await runButton.click();
  const mine = await fake.nextRun();
  mine.log("my line");
  await tools.getByText("my line").waitFor();

  await messages.getByText("#77aa77aa").click();
  await tools.getByText("Lint clean").waitFor();
  assert.ok(await tools.getByRole("button", { name: "Running..." }).isDisabled(), "the user's run still goes on");
  mine.finish("failed", "2 errors");
  await tools.getByRole("button", { name: `Your run #${mine.id}: failed` }).click();
  await tools.getByText("my line").waitFor();
});

test("a refused run is not mixed with the agent's run that starts meanwhile", async (t) => {
  const { fake, tool, runButton, tools, ask } = await open(t);
  let refuse = () => {};
  const refused = new Promise<void>((done) => (refuse = done));
  fake.answers["POST /api/runs"] = async () => {
    await refused;
    return { status: 429, body: { detail: "Nothing was started: 4 runs are running" } };
  };
  await tool("Verilator Lint").click();
  await runButton.click();
  const other = fake.addRun("77aa77aa", "verilator_lint");
  (await ask("lint")).send(...lintStarted(other.id));
  other.finish("passed", "Lint clean");
  await tools.getByRole("button", { name: "Agent's run #77aa77aa: passed" }).waitFor();
  refuse();
  await tools.getByText("Nothing was started").waitFor();
  assert.doesNotMatch(await tools.innerText(), /PASSED|Lint clean/);
  assert.match(await tools.innerText(), /Your run: not started/);
});

test("a run is shown to its end where no live connection opens at all", async (t) => {
  const { fake, tool, runButton, tools } = await open(t, { setup: (f) => (f.refuseSockets = true) });
  await tool("Verilator Lint").click();
  await runButton.click();
  const run = await fake.nextRun();
  run.log("line 1");
  await tools.getByText("line 1").waitFor();
  assert.match(await tools.innerText(), /No live connection/);
  assert.ok(await tools.getByRole("button", { name: "Running..." }).isVisible());
  run.log("line 2");
  run.finish("failed", "3 errors");
  await tools.getByText("3 errors").waitFor();
  assert.match(await tools.innerText(), /line 1\s+line 2/);
  assert.doesNotMatch(await tools.innerText(), /No live connection/);
});

test("while the server does not answer, the page says so, and gets the result when it does", async (t) => {
  const { fake, tool, runButton, tools } = await open(t);
  await tool("Verilator Lint").click();
  await runButton.click();
  const run = await fake.nextRun();
  run.log("line 1");
  await tools.getByText("line 1").waitFor();
  fake.answers[`GET /api/runs/${run.id}`] = () => ({ status: 502, body: {} });
  run.drop();
  await tools.getByText("The connection to the server is lost").waitFor();
  assert.match(await tools.innerText(), /line 1/);
  assert.match(await tools.innerText(), new RegExp(`Your run #${run.id}: no result`));
  assert.ok(await runButton.isEnabled(), "the user can start it again");
  run.finish("passed", "Lint clean");
  delete fake.answers[`GET /api/runs/${run.id}`];
  await tools.getByText("Lint clean").waitFor();
  assert.doesNotMatch(await tools.innerText(), /connection/);
});

test("a new run takes the place of a lost one, whose late result is not shown", async (t) => {
  const { fake, tool, runButton, tools } = await open(t);
  await tool("Verilator Lint").click();
  await runButton.click();
  const lost = await fake.nextRun();
  lost.log("line 1");
  await tools.getByText("line 1").waitFor();
  fake.answers[`GET /api/runs/${lost.id}`] = () => ({ status: 502, body: {} });
  lost.drop();
  await tools.getByText("The connection to the server is lost").waitFor();
  await runButton.click();
  const next = await fake.nextRun();
  lost.finish("passed", "Lint clean");
  delete fake.answers[`GET /api/runs/${lost.id}`];
  await sleep(3000);
  assert.doesNotMatch(await tools.innerText(), /Lint clean|PASSED/);
  next.finish("failed", "2 errors");
  await tools.getByText("2 errors").waitFor();
});

test("a run that the server no longer has is not shown as `No output yet`", async (t) => {
  const { fake, messages, ask, tools, replyEnded } = await open(t);
  const run = fake.addRun("0ld0ld00", "verilator_lint");
  run.finish("failed", "2 errors");
  (await ask("lint it")).end(
    ...lintStarted(run.id),
    { type: "tool_end", step: 1, tool: "verilator_lint", result: { ok: false, summary: "2 errors" } },
    { type: "message", text: "It has two errors." },
  );
  await replyEnded();
  fake.runs.delete(run.id); // the server was restarted, or dropped the run
  await messages.getByText(`#${run.id}`).click();
  await sleep(500);
  assert.doesNotMatch(await tools.innerText(), /No output yet/);
});

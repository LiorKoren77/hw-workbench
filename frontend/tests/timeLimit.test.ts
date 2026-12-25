import assert from "node:assert/strict";
import { test } from "node:test";
import { timeLimit } from "../src/services/timeLimit.ts";

test("a request ends after 20 s without its answer, and says why", (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const signal = timeLimit(new AbortController().signal);
  t.mock.timers.tick(19_999);
  assert.equal(signal.aborted, false);
  t.mock.timers.tick(1);
  assert.match(String(signal.reason), /did not answer within 20 s/);
});

test("a request ends with the signal it was given", (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const given = new AbortController();
  const signal = timeLimit(given.signal);
  assert.equal(signal.aborted, false);
  given.abort();
  assert.ok(signal.aborted);
  assert.ok(timeLimit(given.signal).aborted, "one that had ended before");
});

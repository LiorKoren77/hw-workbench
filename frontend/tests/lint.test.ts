import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";

const FRONTEND = join(import.meta.dirname, "..");

test("the lint step fails for an effect that does not see its values change", () => {
  // Inside this folder, for its .oxlintrc.json.
  const dir = mkdtempSync(join(FRONTEND, "lint-sample-"));
  try {
    writeFileSync(
      join(dir, "sample.tsx"),
      `import { useEffect, useState } from "react";
export function Sample({ id }: { id: string }) {
  const [text, setText] = useState("");
  useEffect(() => { void fetch(id).then((r) => r.text()).then(setText); }, []);
  return <p>{text}</p>;
}
`,
    );
    const { scripts } = JSON.parse(readFileSync(join(FRONTEND, "package.json"), "utf8"));
    const command = (scripts.lint as string).replace(/\bsrc\b/, dir);
    const { status, stdout } = spawnSync(`npx ${command}`, { cwd: FRONTEND, shell: true, encoding: "utf8" });
    assert.match(stdout, /exhaustive-deps/);
    assert.notEqual(status, 0, "`npm run lint` prints the problem and ends with 0");
  } finally {
    rmSync(dir, { recursive: true });
  }
});

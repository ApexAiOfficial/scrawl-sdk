// Every JavaScript and TypeScript example in the README and the guides runs against the fake ApexAPI, importing
// "@apexaiofficial/scrawl" exactly as an application would.

import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, before, test } from "node:test";

import { REPO, startFakeApi } from "./helpers.js";

const GUIDES = ["README.md", "docs/quickstart.md", "docs/typescript.md", "typescript/README.md"];
// Values the guides' prose leaves to the reader.
const GIVEN = { datasetId: "ds-1", jobId: "job-1" };

let fake;
let project;
before(async () => {
  fake = await startFakeApi();
  project = mkdtempSync(join(tmpdir(), "scrawl-guides-"));
  mkdirSync(join(project, "node_modules", "@apexaiofficial"), { recursive: true });
  symlinkSync(join(REPO, "typescript"), join(project, "node_modules", "@apexaiofficial", "scrawl"), "junction");
});
after(() => {
  fake?.stop();
  if (project) rmSync(project, { recursive: true, force: true });
});

/** Each js or ts block of a guide, made a whole module: a snippet gets the open client the guide says it uses. */
function modules(guide) {
  const text = readFileSync(join(REPO, guide), "utf8");
  return [...text.matchAll(/^```(?:js|ts)\n(.*?)^```$/gms)].map(({ index, 1: code }) => {
    const given = Object.entries(GIVEN).filter(([name]) => code.includes(name) && !code.includes(`const ${name}`))
      .map(([name, value]) => `const ${name} = ${JSON.stringify(value)};\n`).join("");
    const client = code.includes("new Scrawl(") ? ""
      : 'import { Scrawl as Client } from "@apexaiofficial/scrawl";\nconst client = new Client();\n';
    return { line: text.slice(0, index).split("\n").length, source: client + given + code };
  });
}

for (const guide of GUIDES) {
  test(`the examples of ${guide} run against the fake API`, async () => {
    const env = Object.fromEntries(Object.entries(process.env).filter(([key]) => !key.startsWith("SCRAWL_")));
    Object.assign(env, { SCRAWL_BASE_URL: fake.baseUrl, SCRAWL_API_KEY: "sk_test_fake" });
    const before = (await fake.problems()).length;
    const blocks = modules(guide);
    assert.ok(blocks.length, `${guide} has no example`);
    for (const { line, source } of blocks) {
      const file = join(project, `line-${line}.mjs`);
      writeFileSync(file, source);
      const result = spawnSync(process.execPath, [file], { cwd: project, env, encoding: "utf8", timeout: 60_000 });
      assert.equal(result.status, 0, `${guide}:${line}\n${result.stderr}`);
    }
    assert.deepEqual((await fake.problems()).slice(before), []);
  });
}

// API calls never follow a redirect: fetch would re-send the request body and headers to wherever it points.

import assert from "node:assert/strict";
import { createServer } from "node:http";
import { test } from "node:test";
import { inspect } from "node:util";

import { Scrawl, ScrawlError } from "../src/index.js";
import { makeClient } from "./helpers.js";

const REDIRECT_STATUSES = [301, 302, 303, 307, 308];
const TARGET = "https://elsewhere.example:8443/leak/path?token=QUERY_SECRET#FRAGMENT_SECRET";
const SECRETS = ["sk_test_key", "QUERY_SECRET", "FRAGMENT_SECRET", "/leak/path", "BODY_SECRET"];

/** Everything an error can show a log: message, string form, inspection and JSON. */
function shown(error) {
  return [error.message, String(error), inspect(error), JSON.stringify(error)].join("\n");
}

function assertNoSecrets(error) {
  const text = shown(error);
  for (const secret of SECRETS) assert.ok(!text.includes(secret), `${secret} must not appear in: ${text}`);
}

function redirectTo(status, location = TARGET) {
  return () => new Response(null, { status, headers: { Location: location } });
}

for (const status of REDIRECT_STATUSES) {
  test(`a ${status} is refused at once: manual redirect, one request, no retry, no secret in the error`, async () => {
    for (const call of [
      (client) => client.getJob("j1"),                                                    // a GET retries by default
      (client) => client.scrape("https://e.example/BODY_SECRET", { idempotencyKey: "k1" }), // a keyed submit retries too
    ]) {
      const { client, fetch, sleeps } = makeClient([redirectTo(status)], { maxRetries: 5 });
      const error = await call(client).catch((exc) => exc);
      assert.ok(error instanceof ScrawlError, String(error));
      assert.equal(error.code, "redirect_refused");
      assert.equal(error.status, status);
      assert.match(error.message, new RegExp(`\\b${status}\\b`));
      assert.match(error.message, /https:\/\/elsewhere\.example:8443(?![/\w])/);
      assert.deepEqual(error.details, { origin: "https://elsewhere.example:8443" });
      assertNoSecrets(error);
      assert.equal(fetch.calls.length, 1, "a redirect is never retried");
      assert.equal(fetch.calls[0].redirect, "manual");
      assert.deepEqual(sleeps, []);
    }
  });
}

test("every API call asks fetch not to follow redirects", async () => {
  const { client, fetch } = makeClient([{ body: { job_id: "j1", status: "completed" } }]);
  await client.getJob("j1");
  await client.scrape("https://e.example", { waitSeconds: 0 });
  await client.cancelJob("j1");
  assert.equal(fetch.calls.length, 3);
  assert.deepEqual(fetch.calls.map((call) => call.redirect), ["manual", "manual", "manual"]);
});

test("a redirect's body is closed unread", async () => {
  let cancelled = false;
  const unread = () => { throw new Error("the body of a redirect must not be read"); };
  const response = {
    status: 307, type: "basic", headers: new Headers({ Location: TARGET }),
    body: { cancel: async () => { cancelled = true; } },
    text: unread, arrayBuffer: unread, json: unread,
  };
  const { client } = makeClient([() => response]);
  const error = await client.getJob("j1").catch((exc) => exc);
  assert.equal(error.code, "redirect_refused");
  assert.ok(cancelled, "the body was cancelled");
});

test("a browser's opaque redirect is refused, with nothing to name", async () => {
  const unread = () => { throw new Error("an opaque redirect has no body to read"); };
  let cancelled = false;
  const opaque = { type: "opaqueredirect", status: 0, headers: new Headers(), body: { cancel: async () => { cancelled = true; } },
    text: unread, arrayBuffer: unread };
  const { client, fetch, sleeps } = makeClient([() => opaque], { maxRetries: 5 });
  const error = await client.getJob("j1").catch((exc) => exc);
  assert.ok(error instanceof ScrawlError, String(error));
  assert.equal(error.code, "redirect_refused");
  assert.equal(error.status, null);
  assert.equal(error.details, null);
  assert.match(error.message, /redirect/i);
  assertNoSecrets(error);
  assert.equal(fetch.calls.length, 1);
  assert.equal(fetch.calls[0].redirect, "manual");
  assert.deepEqual(sleeps, []);
  assert.ok(cancelled);
});

test("a relative Location names this API's own origin; an unusable one names nothing", async () => {
  const relative = makeClient([redirectTo(308, "/v2/jobs/j1?token=QUERY_SECRET")]);
  const moved = await relative.client.getJob("j1").catch((exc) => exc);
  assert.equal(moved.code, "redirect_refused");
  assert.deepEqual(moved.details, { origin: "https://api.test" });
  assertNoSecrets(moved);
  for (const location of ["javascript:alert('QUERY_SECRET')", "http://e.test:99999/QUERY_SECRET", ""]) {
    const { client, fetch } = makeClient([redirectTo(302, location)]);
    const error = await client.getJob("j1").catch((exc) => exc);
    assert.equal(error.code, "redirect_refused", location);
    assert.equal(error.details, null);
    assert.ok(!shown(error).includes("QUERY_SECRET"), shown(error));
    assert.equal(fetch.calls.length, 1);
  }
});

test("a 304 is passed through as before", async () => {
  const { client, fetch, sleeps } = makeClient([() => new Response(null, { status: 304 })]);
  assert.equal(await client.getJob("j1"), null);
  assert.equal(fetch.calls.length, 1);
  assert.equal(fetch.calls[0].redirect, "manual");
  assert.deepEqual(sleeps, []);
});

// -- real fetch over two loopback servers ----------------------------------------------------------------------------
function listen(handler) {
  const server = createServer(handler);
  return new Promise((resolve) => server.listen(0, "127.0.0.1", () => resolve(server)));
}

function stop(server) {
  server.closeAllConnections();
  return new Promise((resolve) => server.close(resolve));
}

test("with Node's own fetch, the target of a redirect receives nothing", async () => {
  const hits = [];
  const target = await listen((req, res) => {
    const chunks = [];
    req.on("data", (chunk) => chunks.push(chunk));
    req.on("end", () => {
      hits.push({ method: req.method, url: req.url, headers: req.headers, body: Buffer.concat(chunks).toString() });
      res.writeHead(200, { "Content-Type": "application/json" }).end("{}");
    });
  });
  const targetUrl = `http://127.0.0.1:${target.address().port}/landing?token=QUERY_SECRET`;
  let status = 307;
  const asked = [];
  const origin = await listen((req, res) => {
    asked.push({ method: req.method, url: req.url });
    req.resume();
    res.writeHead(status, { Location: targetUrl }).end();
  });
  const base = `http://127.0.0.1:${origin.address().port}`;
  try {
    // The control: fetch's own default does carry a body and its headers to the target of a 307, so the loopback
    // setup below would show a leak if the client allowed one.
    const control = await fetch(`${base}/v1/control`, { method: "POST", headers: { "Idempotency-Key": "k-control" },
      body: JSON.stringify({ url: "https://e.example/BODY_SECRET" }) });
    assert.equal(control.status, 200);
    assert.equal(hits.length, 1);
    assert.match(hits[0].body, /BODY_SECRET/);
    hits.length = 0;
    asked.length = 0;

    const client = new Scrawl({ apiKey: "sk_test_key", baseUrl: base, maxRetries: 3 });
    client._sleep = async () => {};
    for (status of REDIRECT_STATUSES) {
      const error = await client.scrape("https://e.example/BODY_SECRET", { waitSeconds: 0, idempotencyKey: "k1" })
        .catch((exc) => exc);
      assert.ok(error instanceof ScrawlError, `${status}: ${error}`);
      assert.equal(error.code, "redirect_refused", String(error));
      assert.equal(error.status, status);
      assert.deepEqual(error.details, { origin: new URL(targetUrl).origin });
      assertNoSecrets(error);
      const getError = await client.getJob("j1").catch((exc) => exc);
      assert.equal(getError.code, "redirect_refused", String(getError));
    }
    assert.deepEqual(hits, [], "the redirect's target received a request");
    assert.equal(asked.length, REDIRECT_STATUSES.length * 2, "each call reached the API once, with no retry");
  } finally {
    await stop(origin);
    await stop(target);
  }
});

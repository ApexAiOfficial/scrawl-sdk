// A proxy password or an AI provider key you send never comes back in an error: a server's validation error can repeat
// the request it refused. Everything here is synthetic.

import assert from "node:assert/strict";
import { test } from "node:test";
import { inspect } from "node:util";

import { APIConnectionError, ScrawlError } from "../src/index.js";
import { KeyScrubber, urlSecrets } from "../src/scrub.js";
import { makeClient } from "./helpers.js";

const PASSWORD = 'pw/x+"é&9\\z-MARKER';                             // each of these is written differently somewhere
const AI_KEY = "sk-ai/MARKER+echoed-0123456789";
const PROXY_URL = ["http", "://proxy-user:", encodeURIComponent(PASSWORD), "@", "proxy.example:8000"].join("");

const asciiJson = (text) => JSON.stringify(text).replace(/[\x7f-\uffff]/g,
  (char) => `\\u${char.charCodeAt(0).toString(16).padStart(4, "0")}`);

/** SECRET as a server may write it back. */
function shapes(secret) {
  const html = secret.replaceAll("&", "&amp;").replaceAll('"', "&quot;");
  return [secret, secret.toUpperCase(), encodeURIComponent(secret), encodeURI(secret), encodeURIComponent(encodeURIComponent(secret)),
    JSON.stringify(secret), asciiJson(secret), encodeURIComponent(asciiJson(secret)), secret.replaceAll("/", "\\/"), html,
    html.replaceAll("&quot;", "&#34;"), `${secret.slice(0, 5)}\x1b${secret.slice(5)}`,
    `${secret.slice(0, 5)}\u200b${secret.slice(5)}`];
}

/** An answer that says TEXT, in each form an error arrives in. */
function refusals(text) {
  return [
    { status: 422, body: { error: { code: "invalid_request", message: text, details: { input: text } } } },
    { status: 422, body: { detail: [{ loc: ["body", "url"], msg: "Value error", input: text }] } },
    { status: 403, body: { detail: text } },
    { status: 400, body: text },                                     // not JSON
    { status: 502, body: "x".repeat(490) + text },                   // cut in the middle of the secret
    new TypeError(`fetch failed: ${text}`),
  ];
}

/** Neither SECRET nor a recognisable piece of it, in any letter case. */
function assertHidden(secret, text) {
  assert.ok(!/marker/i.test(text) && !text.toLowerCase().includes(secret.slice(0, 6).toLowerCase()), text);
}

for (const [name, secret, call] of [
  ["setProxy with a URL", PASSWORD, (c) => c.setProxy({ url: PROXY_URL })],
  ["setProxy with a password", PASSWORD,
    (c) => c.setProxy({ scheme: "http", host: "proxy.example", port: 8000, username: "u", password: PASSWORD })],
  ["addProxyPoolEntry", PASSWORD, (c) => c.addProxyPoolEntry({ url: PROXY_URL })],
  ["setAiProvider", AI_KEY, (c) => c.setAiProvider("p", { provider: "example", apiKey: AI_KEY })],
]) {
  test(`${name}: an error never repeats the credential its request sent`, async () => {
    for (const shape of shapes(secret)) {
      for (const refusal of refusals(`cannot use ${shape} here`)) {
        const error = await call(makeClient([refusal]).client).catch((exc) => exc);
        assert.ok(error instanceof ScrawlError || error instanceof APIConnectionError);
        for (const text of [String(error), JSON.stringify(error), inspect(error, { depth: 9 })]) assertHidden(secret, text);
      }
    }
    const { client } = makeClient([{ status: 400, body: "no", headers: { "X-Request-ID": encodeURIComponent(secret) } }]);
    assert.equal((await call(client).catch((exc) => exc)).requestId, "***");
  });
}

test("what is secret in a proxy address", () => {
  for (const [address, secrets] of [
    ["proxy.example:8000", []], ["", []], ["[2001:db8::1]:8000", []], ["proxy.example:8000/path?q=1", []],
    ["user:secret@proxy.example:8000", ["secret"]],
    ["token-only@proxy.example:8000", ["token-only"]], ["token-only:@proxy.example:8000", ["token-only"]],
    ["user:a%40b@proxy.example:8000", ["a%40b", "a@b"]],
    ["user:one@two@proxy.example:8000", ["one@two", "one", "two"]],
    ["user:one/two@proxy.example:8000", ["one/two", "one", "two"]],
    ["proxy.example:8000:user:secret", ["proxy.example:8000:user:secret", "proxy.example", "8000", "user", "secret"]],
  ]) {
    assert.deepEqual(urlSecrets(address), secrets);
    assert.deepEqual(urlSecrets(`socks5h${"://"}${address}`), secrets);
  }
  assert.deepEqual(urlSecrets(undefined, undefined, "given"), ["given"]);
  assert.deepEqual(urlSecrets(undefined, 12345678), ["12345678"]);    // a number is sent as one; it is still a secret
});

test("a short secret is masked only where it stands alone", () => {
  const scrubber = new KeyScrubber(null).withSecrets(["ab"]);
  assert.equal(scrubber.text("about ab, tab ab: user:ab@host user%3Aab%40host"),
    "about ***, tab ***: user:***@host user%3A***%40host");
  assert.deepEqual(scrubber.errors({ error: "ab", markdown: "ab", data: { error: "ab" } }),
    { error: "***", markdown: "ab", data: { error: "ab" } });
  assert.equal(new KeyScrubber(null).withSecrets([]).text("ab"), "ab");
});

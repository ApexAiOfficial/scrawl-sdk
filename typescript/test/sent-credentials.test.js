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

const refused = (text) => ({ status: 422, body: { error: { code: "invalid_request", message: text, details: { input: text } } } });
const setPassword = (client, password) => client.setProxy({ scheme: "http", host: "proxy.example", port: 8000, username: "u",
  password }).catch((exc) => exc);

test("a credential that starts with another is masked whole", async () => {
  const longer = "sk_test_key-AND-MORE";                                // the client's API key is "sk_test_key"
  const error = await setPassword(makeClient([refused(`cannot use ${longer} here`)]).client, longer);
  assert.equal(error.message, "cannot use *** here");
  assert.deepEqual(error.details, { input: "cannot use *** here" });
  for (const [first, second] of [["abcdefgh", "abcdefghXYZ"], ["abcdefghXYZ", "abcdefgh"]]) {
    const scrubber = new KeyScrubber(first).withSecrets([second]);
    assert.equal(scrubber.text("abcdefghXYZ, abcdefgh"), "***, ***");
    assert.deepEqual(scrubber.errors({ error: "abcdefghXYZ" }), { error: "***" });
  }
});

test("a secret of three characters is masked inside words too", async () => {
  for (const secret of ["a+b", "abc", "p\u00e9z"]) {
    const error = await setPassword(makeClient([refused(`cannot use X${secret}Y or ${secret}`)]).client, secret);
    assert.equal(error.message, "cannot use X***Y or ***");
    assert.ok(!inspect(error, { depth: 9 }).split("\n    at ")[0].includes(secret) && !JSON.stringify(error).includes(secret));
  }
});

test("a short secret leaves an error's code and shape alone", async () => {
  for (const secret of ["err", "age", "ode", "req"]) {
    for (const body of [{ error: { code: "invalid_request", message: "no such host" } },
      { code: "invalid_request", detail: "no such host" }]) {
      const error = await setPassword(makeClient([{ status: 422, body }]).client, secret);
      assert.deepEqual([error.code, error.message], ["invalid_request", "no such host"]);
    }
    const later = await setPassword(makeClient([{ status: 422, body: { code: `bad_${secret}`, detail: "x" } }]).client, secret);
    assert.equal(later.code, "bad_***");                                // only the catalogue's own codes are left alone
  }
});

test("masking the names of fields loses none", () => {
  const scrubber = new KeyScrubber(null).withSecrets(["abcdefgh"]);
  const fields = { abcdefgh: 1, "***": 2, ABCDEFGH: 3, "*** (2)": 4, x: { "abcdefgh-id": 5, "***-id": 6 } };
  const shown = { "*** (3)": 1, "***": 2, "*** (4)": 3, "*** (2)": 4, x: { "***-id (2)": 5, "***-id": 6 } };
  assert.deepEqual(scrubber.all(fields), shown);
  assert.deepEqual(scrubber.errors({ details: fields, data: fields }), { details: shown, data: fields });
});

test("credentials that overlap leave no rest", () => {
  for (const [key, password, echoed] of [
    ["abc%40def", "abc@defX", "abc%40defX"],                            // the key covers more of the text than its length says
    ["abcdefgh", "efghXYZ", "abcdefghXYZ"],                             // the one ends inside the other
    ["efghXYZ1", "abcdefgh", "abcdefghXYZ1"],
    ["abcdefgh", "aba", "abababa"],                                     // a credential that overlaps itself
  ]) {
    const scrubber = new KeyScrubber(key).withSecrets([password]);
    assert.equal(scrubber.text(`refused ${echoed} here`), "refused *** here");
    assert.deepEqual(scrubber.errors({ error: `${echoed}, ${echoed}` }), { error: "***, ***" });
  }
});

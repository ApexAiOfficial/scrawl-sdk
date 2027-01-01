// Keep the configured API key, and a proxy password or AI provider key you send, out of what an answer can show you: a
// server, or whatever answers in its place, can repeat what it was sent. The Python SDK's _scrub.py follows the same
// rules.

const MASK = "***";
/** What an API key may contain: visible ASCII. Any other key is refused before a request is sent. */
export const KEY_CHARS = /^[\x21-\x7e]+$/;
/** The fields of a successful answer that say what happened, as text or as details. */
const ERROR_FIELDS = new Set(["error", "errors", "error_code", "error_kind", "last_error", "index_error", "reason",
  "failure_reason", "partial_reason", "block_reason", "skip_reason", "stop_reason", "message", "detail", "details",
  "warning", "warnings", "hint", "notes"]);
/** The fields that hold your own or a page's data: nothing in them is ever changed. */
const CONTENT_FIELDS = new Set(["json", "data", "record", "records", "metadata", "value", "source", "input",
  "examples", "top", "provenance", "parameters"]);
/** In a successful answer a shorter key (a dummy such as "test") is left alone; errors mask a key of any length. */
const MIN_LENGTH = 8;
/**
 * A secret you send is masked wherever it appears, inside a longer word too. One of one or two characters is masked only
 * where no letter or digit touches it: "a" is a password too, but masking it in every word would leave no message to
 * read, and a letter inside an ordinary word gives nothing away.
 */
const MIN_SECRET_INSIDE_WORDS = 3;
const INVISIBLE = "[\\x00-\\x1f\\x7f-\\x9f\\u00ad\\u200b-\\u200f\\u2060\\ufeff]";
/** What may sit between two characters of a key without hiding it from a reader: control and zero-width characters. */
const BETWEEN = `${INVISIBLE}*`;
const BACKSLASH = "(?:\\\\|%(?:25)*5c)";
const HTML_NAMES = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&apos;" };
const HOST_AND_PORT = /^(?:\[[0-9a-f:.]+\]|[^:/?#\s]*)(?::\d*)?(?:[/?#][^]*)?$/i;

/** CHAR as itself, percent-encoded or backslash-escaped (JSON). */
function character(char) {
  if (/[0-9a-z]/i.test(char)) return char;
  const code = char.charCodeAt(0).toString(16).padStart(2, "0");
  return `(?:\\\\?\\x${code}|%${code})`;
}

const hex = (code, width) => code.toString(16).padStart(width, "0");

/** CHAR, in either letter case, as itself or as a URL (encoded once or more), a JSON string or an HTML page writes it. */
function secretCharacter(char) {
  if (/^[0-9a-z]$/i.test(char)) return char;
  const forms = [];
  for (const form of new Set([char, char.toLowerCase(), char.toUpperCase()])) {
    if ([...form].length !== 1) continue;                            // an upper case of two letters
    const units = Array.from({ length: form.length }, (_, at) => hex(form.charCodeAt(at), 4));
    const code = form.codePointAt(0);
    forms.push(units.map((unit) => `\\u${unit}`).join(""),
      Array.from(new TextEncoder().encode(form), (byte) => `%(?:25)*${hex(byte, 2)}`).join(""),
      units.map((unit) => `${BACKSLASH}u${unit}`).join(""), `&#0*${code};`, `&#x0*${code.toString(16)};`);
  }
  if (HTML_NAMES[char]) forms.push(HTML_NAMES[char]);
  if (char === " ") forms.push("\\+");
  return `${char === "\\" ? "" : `${BACKSLASH}?`}(?:${forms.join("|")})`;
}

function secretPattern(secret) {
  const pattern = [...secret].map(secretCharacter).join(BETWEEN);
  if ([...secret].length >= MIN_SECRET_INSIDE_WORDS) return pattern;
  return `(?:(?<![A-Za-z0-9])|(?<=%[0-9A-Fa-f]{2}))${pattern}(?![A-Za-z0-9])`;
}

/** TEXT with its percent-escapes read; an escape that is not valid UTF-8 stays as it is. */
function unquote(text) {
  return text.replace(/(?:%[0-9a-f]{2})+/gi, (escapes) => {
    try {
      return decodeURIComponent(escapes);
    } catch {
      return escapes;
    }
  });
}

/**
 * What no message may repeat of a URL with credentials: its password, or its user name when it has no password. MORE
 * holds credentials given on their own. A URL without credentials has none. Text that is no such URL (a provider's
 * `host:port:user:pass` line) is secret as a whole and in each of its parts: any of them may be the password.
 */
export function urlSecrets(url, ...more) {
  const rest = String(url ?? "").trim().replace(/^[a-z][a-z0-9+.-]*:\/{1,2}/i, "");
  const found = more.filter(Boolean).map(String);
  for (const address of [rest.split(/[/?#]/, 1)[0], rest]) {      // a password may hold an unescaped "@", "/", "?" or "#"
    const at = address.lastIndexOf("@");
    if (at < 0) continue;
    const userinfo = address.slice(0, at);
    const colon = userinfo.indexOf(":");
    const secret = (colon < 0 ? "" : userinfo.slice(colon + 1)) || (colon < 0 ? userinfo : userinfo.slice(0, colon));
    found.push(secret, ...secret.split(/[/?#@]/));
  }
  if (!rest.includes("@") && !HOST_AND_PORT.test(rest)) found.push(rest, ...rest.split(/[:\s]+/));
  return [...new Set(found.flatMap((secret) => [secret, unquote(secret)]))].filter(Boolean);
}

/** Each of NAMES with its masked form, no two alike: where "***" is taken, the next is "*** (2)", so no field is lost. */
function maskedNames(names, mask) {
  const masked = new Map(names.map((name) => [name, mask(name)]));
  const taken = new Set(names.filter((name) => masked.get(name) === name));
  const count = new Map();
  for (const [name, shown] of masked) {
    if (shown === name) continue;
    let unique = shown;
    while (taken.has(unique)) {
      count.set(shown, (count.get(shown) ?? 1) + 1);
      unique = `${shown} (${count.get(shown)})`;
    }
    taken.add(unique);
    masked.set(name, unique);
  }
  return masked;
}

/**
 * Replaces one API key, in any letter case, also percent-encoded, JSON-escaped or split by invisible characters.
 * `withSecrets` adds what one request sends (a proxy password, an AI provider key): masked at any length
 * (`MIN_SECRET_INSIDE_WORDS` says where). Where one credential starts another, the longer one is masked.
 */
export class KeyScrubber {
  #key = null;
  #keyInOutput = false;
  #secrets = [];
  #pattern = null;
  #outputPattern = null;

  constructor(apiKey, secrets = []) {
    if (apiKey && KEY_CHARS.test(apiKey)) {
      this.#key = apiKey;
      this.#keyInOutput = apiKey.length >= MIN_LENGTH;
    }
    this.#secrets = secrets;
    const key = this.#key ? [[this.#key.length, [...this.#key].map(character).join(BETWEEN)]] : [];
    const forms = new Set(secrets.flatMap((secret) => [secret, secret.replaceAll("\\", "\\\\")]));
    const patterns = [...forms].map((form) => [form.length, secretPattern(form)]);
    const longestFirst = (sources) => [...sources].sort(([a], [b]) => b - a).map(([, source]) => source);
    const either = (sources) => (sources.length > 0 ? new RegExp(longestFirst(sources).join("|"), "gi") : null);
    this.#pattern = either([...key, ...patterns]);
    this.#outputPattern = either([...(this.#keyInOutput ? key : []), ...patterns]);
  }

  /** A scrubber that masks SECRETS too. */
  withSecrets(secrets) {
    const added = secrets.map((secret) => String(secret).replace(new RegExp(INVISIBLE, "g"), "").trim()).filter(Boolean);
    return added.length > 0 ? new KeyScrubber(this.#key, [...new Set([...this.#secrets, ...added])]) : this;
  }

  text(value) {
    return this.#pattern ? value.replace(this.#pattern, MASK) : value;
  }

  /** VALUE with every string in it scrubbed, an object's keys included. */
  all(value) {
    return this.#pattern ? this.#walk(value, this.#pattern, true) : value;
  }

  /** A successful answer with only its error texts scrubbed (`ERROR_FIELDS`, never inside `CONTENT_FIELDS`). */
  errors(value) {
    return this.#outputPattern ? this.#walk(value, this.#outputPattern, false) : value;
  }

  /** A scrubbed copy of ROOT. A list of what is left, not recursion: a hostile answer can nest without limit. */
  #walk(root, pattern, everything) {
    const left = [];
    const mask = (text) => text.replace(pattern, MASK);
    const copy = (item, scrub) => {
      if (typeof item === "string") return scrub ? mask(item) : item;
      if (!item || typeof item !== "object") return item;
      const target = Array.isArray(item) ? [] : {};
      left.push([item, target, scrub]);
      return target;
    };
    const result = copy(root, everything);
    while (left.length > 0) {
      const [source, target, scrub] = left.pop();
      if (Array.isArray(source)) {
        for (const item of source) target.push(copy(item, scrub));
        continue;
      }
      const names = scrub ? maskedNames(Object.keys(source), mask) : null;
      for (const [key, item] of Object.entries(source)) {
        const name = names ? names.get(key) : key;
        const value = !scrub && CONTENT_FIELDS.has(key) ? item : copy(item, scrub || ERROR_FIELDS.has(key));
        // Defined, not assigned: an answer's "__proto__" is a field like any other.
        Object.defineProperty(target, name, { value, writable: true, enumerable: true, configurable: true });
      }
    }
    return result;
  }
}

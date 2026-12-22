// Keep the configured API key out of everything an answer can put in front of you: a server, or whatever answers in its
// place, can repeat the key it was sent. The Python SDK's _scrub.py follows the same rules.

const MASK = "***";
/** What an API key may contain: visible ASCII. Any other key is refused before a request is sent. */
export const KEY_CHARS = /^[\x21-\x7e]+$/;
/** The fields of a successful answer that say what happened, as text or as details. */
const ERROR_FIELDS = new Set(["error", "errors", "error_code", "error_kind", "last_error", "index_error", "reason",
  "failure_reason", "partial_reason", "block_reason", "skip_reason", "stop_reason", "message", "detail", "details",
  "warning", "warnings", "hint", "notes"]);
/** The fields that hold your own or a page's data: nothing in them is ever changed. */
const CONTENT_FIELDS = new Set(["json", "data", "record", "records", "metadata", "value", "source", "input"]);
/** In a successful answer a shorter key (a dummy such as "test") is left alone; errors mask a key of any length. */
const MIN_LENGTH = 8;
const MAX_DEPTH = 60;           // deeper than any real answer; keeps a hostile one from exhausting the stack
const CONTROL = "[\\x00-\\x1f\\x7f-\\x9f]*";

const literal = (text) => text.replace(/[.*+?^${}()|[\]\\/-]/g, "\\$&");

/** Replaces one API key, in any letter case, also percent-encoded, JSON-escaped or split by control characters. */
export class KeyScrubber {
  #pattern = null;
  #masksOutput = false;

  constructor(apiKey) {
    if (!apiKey || !KEY_CHARS.test(apiKey)) return;
    const escaped = JSON.stringify(apiKey).slice(1, -1);
    const forms = [...new Set([apiKey, encodeURIComponent(apiKey), escaped, escaped.replaceAll("/", "\\/")])]
      .sort((a, b) => b.length - a.length);
    this.#pattern = new RegExp(forms.map((form) => [...form].map(literal).join(CONTROL)).join("|"), "gi");
    this.#masksOutput = apiKey.length >= MIN_LENGTH;
  }

  text(value) {
    return this.#pattern ? value.replace(this.#pattern, MASK) : value;
  }

  /** VALUE with every string in it scrubbed, an object's keys included. Beyond the depth limit: `***`. */
  all(value, depth = 0) {
    if (typeof value === "string") return this.text(value);
    if (!this.#pattern || !value || typeof value !== "object") return value;
    if (depth >= MAX_DEPTH) return MASK;
    if (Array.isArray(value)) return value.map((item) => this.all(item, depth + 1));
    return Object.fromEntries(Object.entries(value).map(([key, item]) => [this.text(key), this.all(item, depth + 1)]));
  }

  /** A successful answer with only its error texts scrubbed (`ERROR_FIELDS`, never inside `CONTENT_FIELDS`). */
  errors(value, depth = 0) {
    if (!this.#masksOutput || depth >= MAX_DEPTH || !value || typeof value !== "object") return value;
    if (Array.isArray(value)) return value.map((item) => this.errors(item, depth + 1));
    return Object.fromEntries(Object.entries(value).map(([key, item]) => {
      if (CONTENT_FIELDS.has(key)) return [key, item];
      return [key, ERROR_FIELDS.has(key) ? this.all(item) : this.errors(item, depth + 1)];
    }));
  }
}

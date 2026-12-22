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
const CONTENT_FIELDS = new Set(["json", "data", "record", "records", "metadata", "value", "source", "input",
  "examples", "top", "provenance", "parameters"]);
/** In a successful answer a shorter key (a dummy such as "test") is left alone; errors mask a key of any length. */
const MIN_LENGTH = 8;
/** What may sit between two characters of a key without hiding it from a reader: control and zero-width characters. */
const BETWEEN = "[\\x00-\\x1f\\x7f-\\x9f\\u00ad\\u200b-\\u200f\\u2060\\ufeff]*";

/** CHAR as itself, percent-encoded or backslash-escaped (JSON). */
function character(char) {
  if (/[0-9a-z]/i.test(char)) return char;
  const code = char.charCodeAt(0).toString(16).padStart(2, "0");
  return `(?:\\\\?\\x${code}|%${code})`;
}

/** Replaces one API key, in any letter case, also percent-encoded, JSON-escaped or split by invisible characters. */
export class KeyScrubber {
  #pattern = null;
  #masksOutput = false;

  constructor(apiKey) {
    if (!apiKey || !KEY_CHARS.test(apiKey)) return;
    this.#pattern = new RegExp([...apiKey].map(character).join(BETWEEN), "gi");
    this.#masksOutput = apiKey.length >= MIN_LENGTH;
  }

  text(value) {
    return this.#pattern ? value.replace(this.#pattern, MASK) : value;
  }

  /** VALUE with every string in it scrubbed, an object's keys included. */
  all(value) {
    return this.#pattern ? this.#walk(value, true) : value;
  }

  /** A successful answer with only its error texts scrubbed (`ERROR_FIELDS`, never inside `CONTENT_FIELDS`). */
  errors(value) {
    return this.#masksOutput ? this.#walk(value, false) : value;
  }

  /** A scrubbed copy of ROOT. A list of what is left, not recursion: a hostile answer can nest without limit. */
  #walk(root, everything) {
    const left = [];
    const copy = (item, scrub) => {
      if (typeof item === "string") return scrub ? this.text(item) : item;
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
      for (const [key, item] of Object.entries(source)) {
        const name = scrub ? this.text(key) : key;
        const value = !scrub && CONTENT_FIELDS.has(key) ? item : copy(item, scrub || ERROR_FIELDS.has(key));
        // Defined, not assigned: an answer's "__proto__" is a field like any other.
        Object.defineProperty(target, name, { value, writable: true, enumerable: true, configurable: true });
      }
    }
    return result;
  }
}

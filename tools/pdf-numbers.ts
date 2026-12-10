// A second number check for the text a PDF shows.
//
// The vendored validator reads a number only when no letter, digit, dot or comma
// comes right before it (its NUMBER lookbehind), so "EC2" and "S3" are left to the
// skills check. In a PDF that gap is an attack: a white letter in front of 120 makes
// the page read "120" while the extractor returns "x120", and a white comma makes
// "1,20" for a page that reads "120". The validator skips both.
//
// Here every digit run is checked, with no lookbehind. A run the validator already
// reads (it is the number itself, or follows a separator inside one) is left to it.
// Every other run must sit in a token the career document (or job description)
// contains whole: "EC2" is fine when the document says EC2, "x120" is not.

import type { Finding } from "./validate";

// The validator's own NUMBER, without the suffix part: the digit runs it reads.
const READ_BY_VALIDATOR = /(?<![A-Za-z0-9.,])(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)/g;
const TOKEN_CHAR = /[A-Za-z0-9.,]/;

const fold = (s: string) => s.normalize("NFKC").toLowerCase();
const escapeRegex = (s: string) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

/** Digit runs in `text` that the validator skips and that are not part of a token the sources contain. */
export function gluedNumberFindings(text: string, sources: string[]): Finding[] {
  const corpus = sources.map(fold).join("\n");
  const covered: [number, number][] = [];
  for (const m of text.matchAll(READ_BY_VALIDATOR)) covered.push([m.index, m.index + m[0].length]);
  const isCovered = (a: number, b: number) => covered.some(([s, e]) => a >= s && b <= e);

  const lineStarts = [0];
  for (const m of text.matchAll(/\n/g)) lineStarts.push(m.index + 1);
  const lineOf = (i: number) => {
    let lo = 0;
    for (let k = 0; k < lineStarts.length; k++) if (lineStarts[k] <= i) lo = k;
    return lo;
  };

  const findings: Finding[] = [];
  const seen = new Set<string>();
  for (const run of text.matchAll(/\d+/g)) {
    const a = run.index;
    const b = a + run[0].length;
    if (isCovered(a, b)) continue;
    let from = a;
    let to = b;
    while (from > 0 && TOKEN_CHAR.test(text[from - 1])) from--;
    while (to < text.length && TOKEN_CHAR.test(text[to])) to++;
    // Trailing or leading separators are punctuation ("x120, 3"), not part of the token.
    let token = text.slice(from, to);
    token = token.replace(/^[.,]+/, "").replace(/[.,]+$/, "");
    if (!token || seen.has(token)) continue;
    const backed = new RegExp(`(?<![a-z0-9.,])${escapeRegex(fold(token))}(?![a-z0-9])`).test(corpus);
    if (backed) continue;
    seen.add(token);
    const line = lineOf(a);
    findings.push({
      kind: "number",
      token,
      line: line + 1,
      context: text.slice(lineStarts[line], lineStarts[line + 1] ?? text.length).trim().slice(0, 160),
    });
  }
  return findings;
}

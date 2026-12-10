// Look inside a PDF that pdflatex just wrote, without trusting it.
//
// Two jobs, both done by parsing the file rather than grepping its bytes (a
// grep misses names written as /Java#53cript and anything inside a compressed
// object stream, and false-hits font subset tags like /AABCDE+Charter):
//
//   scanPdfActions  names of actions that run or fetch something when the file
//                   is opened (JavaScript, Launch, OpenAction, AA, ...) and
//                   links to anything but http, https, mailto or tel.
//   extractPdfText  a small text extractor used when `pdftotext` is not
//                   installed, so the validator can still read what the PDF shows.
//   scanTextHazards things that make the extracted text differ from the page: text
//                   painted white, invisible or tiny, /ActualText, Type3 fonts, and
//                   a ToUnicode map that turns a digit into something else.
//
// Objects are parsed strictly: an object is exactly one value (a dictionary whose
// keys are names, an array, a number, ...), and `stream` may only follow that one
// dictionary. A `stream` keyword inside a dictionary used to hide bytes from the
// scan (a hyperref key such as pdfpagemode wrote it there).
//
// Anything this parser cannot decode is reported, never skipped: callers treat
// a non-empty result as a refusal.

import { inflateSync } from "node:zlib";

const MAX_PDF_BYTES = 16 * 1024 * 1024;
const MAX_INFLATED = 64 * 1024 * 1024;

export type Tok =
  | { t: "name"; v: string }
  | { t: "str"; v: string }
  | { t: "num"; v: number }
  | { t: "kw"; v: string }
  | { t: "dopen" | "dclose" | "aopen" | "aclose" };

const WS = new Set([0, 9, 10, 12, 13, 32]);
const DELIM = new Set("()<>[]{}/%".split("").map((c) => c.charCodeAt(0)));
const isReg = (c: number) => !WS.has(c) && !DELIM.has(c);

export class Lexer {
  pos = 0;
  constructor(readonly s: string) {}

  next(): Tok | null {
    const s = this.s;
    for (;;) {
      while (this.pos < s.length && WS.has(s.charCodeAt(this.pos))) this.pos++;
      if (this.pos >= s.length) return null;
      if (s[this.pos] === "%") {
        while (this.pos < s.length && s[this.pos] !== "\n" && s[this.pos] !== "\r") this.pos++;
        continue;
      }
      break;
    }
    const c = s[this.pos];
    if (c === "/") {
      let j = this.pos + 1;
      while (j < s.length && isReg(s.charCodeAt(j))) j++;
      const raw = s.slice(this.pos + 1, j);
      this.pos = j;
      return { t: "name", v: raw.replace(/#([0-9A-Fa-f]{2})/g, (_, h) => String.fromCharCode(parseInt(h, 16))) };
    }
    if (c === "(") return this.literal();
    if (c === "<") {
      if (s[this.pos + 1] === "<") {
        this.pos += 2;
        return { t: "dopen" };
      }
      const end = s.indexOf(">", this.pos);
      const hex = s.slice(this.pos + 1, end < 0 ? s.length : end).replace(/\s+/g, "");
      this.pos = end < 0 ? s.length : end + 1;
      let out = "";
      for (let i = 0; i < hex.length; i += 2) out += String.fromCharCode(parseInt(hex.slice(i, i + 2).padEnd(2, "0"), 16) || 0);
      return { t: "str", v: out };
    }
    if (c === ">") {
      if (s[this.pos + 1] === ">") {
        this.pos += 2;
        return { t: "dclose" };
      }
      this.pos++;
      return { t: "kw", v: ">" };
    }
    if (c === "[") {
      this.pos++;
      return { t: "aopen" };
    }
    if (c === "]") {
      this.pos++;
      return { t: "aclose" };
    }
    if (DELIM.has(s.charCodeAt(this.pos))) {
      this.pos++;
      return { t: "kw", v: c };
    }
    let j = this.pos;
    while (j < s.length && isReg(s.charCodeAt(j))) j++;
    const word = s.slice(this.pos, j);
    this.pos = j;
    return /^[+-]?(\d+\.?\d*|\.\d+)$/.test(word) ? { t: "num", v: parseFloat(word) } : { t: "kw", v: word };
  }

  private literal(): Tok {
    const s = this.s;
    let depth = 0;
    let out = "";
    let i = this.pos;
    for (; i < s.length; i++) {
      const ch = s[i];
      if (ch === "\\") {
        const n = s[++i];
        if (n === undefined) break;
        if (n === "n") out += "\n";
        else if (n === "r") out += "\r";
        else if (n === "t") out += "\t";
        else if (n === "b") out += "\b";
        else if (n === "f") out += "\f";
        else if (/[0-7]/.test(n)) {
          let oct = n;
          while (oct.length < 3 && /[0-7]/.test(s[i + 1] ?? "")) oct += s[++i];
          out += String.fromCharCode(parseInt(oct, 8) & 255);
        } else if (n === "\r") {
          if (s[i + 1] === "\n") i++;
        } else if (n !== "\n") out += n;
        continue;
      }
      if (ch === "(") {
        if (depth++ > 0) out += ch;
      } else if (ch === ")") {
        if (--depth === 0) {
          i++;
          break;
        }
        out += ch;
      } else out += ch;
    }
    this.pos = i;
    return { t: "str", v: out };
  }
}

export interface PdfObj {
  num: number;
  tokens: Tok[];
  stream?: Buffer;
}
export interface ParsedPdf {
  objects: PdfObj[];
  /** Tokens outside any object: the trailer dictionary, for one. */
  loose: Tok[];
  errors: string[];
}

const nameVal = (tokens: Tok[], key: string): Tok | undefined => {
  const i = tokens.findIndex((t) => t.t === "name" && t.v === key);
  return i < 0 ? undefined : tokens[i + 1];
};
const hasName = (tokens: Tok[], v: string) => tokens.some((t) => t.t === "name" && t.v === v);

function filtersOf(tokens: Tok[]): string[] {
  const i = tokens.findIndex((t) => t.t === "name" && t.v === "Filter");
  if (i < 0) return [];
  const first = tokens[i + 1];
  if (first?.t === "name") return [first.v];
  if (first?.t === "aopen") {
    const out: string[] = [];
    for (let j = i + 2; tokens[j] && tokens[j].t !== "aclose"; j++) if (tokens[j].t === "name") out.push((tokens[j] as { v: string }).v);
    return out;
  }
  return [];
}

/** Decoded stream bytes, or an error string. Only Flate is supported. */
export function decodeStream(obj: PdfObj): { data?: Buffer; error?: string } {
  if (!obj.stream) return { error: "no stream" };
  const filters = filtersOf(obj.tokens);
  let data = obj.stream;
  for (const f of filters) {
    if (f !== "FlateDecode" && f !== "Fl") return { error: `object ${obj.num}: unsupported filter /${f}` };
    const predictor = nameVal(obj.tokens, "Predictor");
    if (hasName(obj.tokens, "Predictor") && !(predictor?.t === "num" && predictor.v === 1)) {
      return { error: `object ${obj.num}: predictor not supported` };
    }
    try {
      data = inflateSync(data, { maxOutputLength: MAX_INFLATED, finishFlush: 2 /* Z_SYNC_FLUSH */ });
    } catch (err) {
      return { error: `object ${obj.num}: cannot inflate (${(err as Error).message})` };
    }
  }
  return { data };
}

/** End index of the PDF value that starts at t[i], or -1 if it is not a well-formed value. */
function valueEnd(t: Tok[], i: number, depth = 0): number {
  const x = t[i];
  if (!x || depth > 64) return -1;
  switch (x.t) {
    case "name":
    case "str":
      return i + 1;
    case "num":
      return t[i + 1]?.t === "num" && t[i + 2]?.t === "kw" && (t[i + 2] as { v: string }).v === "R" ? i + 3 : i + 1;
    case "kw":
      return /^(?:true|false|null)$/.test(x.v) ? i + 1 : -1;
    case "aopen": {
      let j = i + 1;
      while (t[j] && t[j].t !== "aclose") {
        j = valueEnd(t, j, depth + 1);
        if (j < 0) return -1;
      }
      return t[j] ? j + 1 : -1;
    }
    case "dopen": {
      let j = i + 1;
      while (t[j] && t[j].t !== "dclose") {
        if (t[j].t !== "name") return -1; // a dictionary key is always a name
        j = valueEnd(t, j + 1, depth + 1);
        if (j < 0) return -1;
      }
      return t[j] ? j + 1 : -1;
    }
    default:
      return -1;
  }
}

/** The tokens are exactly one well-formed value (an empty object counts as null). */
export const wellFormed = (t: Tok[]): boolean => t.length === 0 || valueEnd(t, 0) === t.length;
const isSingleDictionary = (t: Tok[]): boolean => t[0]?.t === "dopen" && valueEnd(t, 0) === t.length;

export function parsePdf(bytes: Buffer): ParsedPdf {
  const errors: string[] = [];
  const objects: PdfObj[] = [];
  const loose: Tok[] = [];
  if (bytes.length > MAX_PDF_BYTES) return { objects, loose, errors: [`PDF is larger than ${MAX_PDF_BYTES} bytes`] };
  const s = bytes.toString("latin1");
  if (!s.startsWith("%PDF-")) errors.push("not a PDF (no %PDF- header)");
  const lx = new Lexer(s);
  const recent: Tok[] = [];
  for (let tok = lx.next(); tok; tok = lx.next()) {
    if (tok.t === "kw" && tok.v === "obj" && recent.length >= 2 && recent[recent.length - 1].t === "num" && recent[recent.length - 2].t === "num") {
      const num = (recent[recent.length - 2] as { v: number }).v;
      loose.length = Math.max(0, loose.length - 2);
      const obj: PdfObj = { num, tokens: [] };
      let closed = false;
      let afterStream = false;
      for (let t = lx.next(); t; t = lx.next()) {
        if (t.t === "kw" && t.v === "endobj") {
          closed = true;
          break;
        }
        if (afterStream) {
          errors.push(`object ${num}: content after the stream`);
          afterStream = false;
        }
        if (t.t === "kw" && t.v === "stream") {
          if (!isSingleDictionary(obj.tokens)) {
            errors.push(`object ${num}: stream keyword is not directly after the object's one dictionary`);
            obj.tokens.push(t);
            continue;
          }
          let start = lx.pos;
          if (s[start] === "\r" && s[start + 1] === "\n") start += 2;
          else if (s[start] === "\n" || s[start] === "\r") start += 1;
          let end = -1;
          const lenTok = nameVal(obj.tokens, "Length");
          const i = obj.tokens.findIndex((x) => x.t === "name" && x.v === "Length");
          const indirect = i >= 0 && obj.tokens[i + 2]?.t === "num" && obj.tokens[i + 3]?.t === "kw";
          if (lenTok?.t === "num" && !indirect) {
            const e = start + lenTok.v;
            if (/^\s*endstream/.test(s.slice(e, e + 12))) end = e;
          }
          if (end < 0) end = s.indexOf("endstream", start);
          if (end < 0) {
            errors.push(`object ${num}: stream without endstream`);
            lx.pos = s.length;
            break;
          }
          obj.stream = Buffer.from(s.slice(start, end), "latin1");
          lx.pos = s.indexOf("endstream", end) + "endstream".length;
          afterStream = true;
          continue;
        }
        obj.tokens.push(t);
      }
      if (!closed) errors.push(`object ${num}: no endobj`);
      if (!wellFormed(obj.tokens)) errors.push(`object ${num}: not one well-formed PDF value (stray keyword or non-name dictionary key)`);
      objects.push(obj);
      recent.length = 0;
      continue;
    }
    recent.push(tok);
    if (recent.length > 3) recent.shift();
    loose.push(tok);
  }
  return { objects, loose, errors };
}

/** Objects with the members of every object stream expanded in place. */
export function expandObjects(pdf: ParsedPdf): { objects: PdfObj[]; errors: string[] } {
  const out: PdfObj[] = [];
  const errors = [...pdf.errors];
  for (const o of pdf.objects) {
    out.push(o);
    const type = nameVal(o.tokens, "Type");
    if (!(type?.t === "name" && type.v === "ObjStm")) continue;
    const dec = decodeStream(o);
    if (!dec.data) {
      errors.push(dec.error ?? `object ${o.num}: unreadable object stream`);
      continue;
    }
    const n = nameVal(o.tokens, "N");
    const first = nameVal(o.tokens, "First");
    if (n?.t !== "num" || first?.t !== "num") {
      errors.push(`object ${o.num}: object stream without /N and /First`);
      continue;
    }
    const text = dec.data.toString("latin1");
    const head = new Lexer(text.slice(0, first.v));
    const entries: { num: number; off: number }[] = [];
    for (let i = 0; i < n.v; i++) {
      const a = head.next();
      const b = head.next();
      if (a?.t !== "num" || b?.t !== "num") {
        errors.push(`object ${o.num}: bad object stream header`);
        break;
      }
      entries.push({ num: a.v, off: b.v });
    }
    entries.forEach((e, i) => {
      const body = text.slice(first.v + e.off, i + 1 < entries.length ? first.v + entries[i + 1].off : text.length);
      const lx = new Lexer(body);
      const tokens: Tok[] = [];
      for (let t = lx.next(); t; t = lx.next()) tokens.push(t);
      if (!wellFormed(tokens)) errors.push(`object ${e.num} (in object stream ${o.num}): not one well-formed PDF value`);
      out.push({ num: e.num, tokens });
    });
  }
  return { objects: out, errors };
}

// ---------------------------------------------------------------- actions

// Names that start something, fetch something, hide a payload or ask for input.
const DENIED_NAMES = new Set([
  "JavaScript", "JS", "Launch", "OpenAction", "AA", "EmbeddedFile", "EmbeddedFiles", "SubmitForm", "ImportData", "ResetForm",
  "GoToR", "GoToE", "Rendition", "Movie", "Sound", "RichMedia", "3D", "XFA", "AcroForm", "FileAttachment", "Filespec", "EF",
  "Encrypt", "Thread", "SetOCGState", "Hide", "GoTo3DView", "Screen", "Widget",
]);
const URI_SCHEMES = /^(?:https?|mailto|tel):/i;

/** Reasons to refuse the PDF; empty means no action, script, attachment or odd link was found. */
export function scanPdfActions(bytes: Buffer): string[] {
  const parsed = parsePdf(bytes);
  const { objects, errors } = expandObjects(parsed);
  const found: string[] = errors.map((e) => `PDF could not be fully read: ${e}`);
  const byNum = new Map(objects.map((o) => [o.num, o]));
  // /OpenAction is how a PDF starts a script, but hyperref also uses it to set the
  // opening view: a destination array such as [page /Fit], direct or by reference.
  const plain = (x: Tok, extra = /^$/) =>
    x.t === "aopen" || x.t === "aclose" || x.t === "num" || (x.t === "kw" && x.v === "R") ||
    (x.t === "name" && (/^(?:Fit|FitH|FitV|FitB|FitBH|FitBV|FitR|XYZ)$/.test(x.v) || extra.test(x.v)));
  // [page /Fit], or the internal jump << /S /GoTo /D [page /Fit] >> that hyperref writes.
  const isDestination = (tokens: Tok[]): boolean =>
    tokens[0]?.t === "aopen"
      ? tokens.every((x) => plain(x))
      : tokens[0]?.t === "dopen" && tokens[tokens.length - 1]?.t === "dclose" &&
        tokens.slice(1, -1).every((x) => plain(x, /^(?:S|GoTo|D)$/)) &&
        tokens.some((x, j) => x.t === "name" && x.v === "S" && (tokens[j + 1] as { v?: string })?.v === "GoTo");
  const openActionIsView = (tokens: Tok[], i: number): boolean => {
    const next = tokens[i + 1];
    if (next?.t === "aopen") {
      const end = tokens.findIndex((x, j) => j > i && x.t === "aclose");
      return end > 0 && isDestination(tokens.slice(i + 1, end + 1));
    }
    if (next?.t === "num" && tokens[i + 2]?.t === "num" && (tokens[i + 3] as { v?: string })?.v === "R") {
      const target = byNum.get(next.v);
      return !!target && !target.stream && isDestination(target.tokens);
    }
    return false;
  };
  const look = (label: string, tokens: Tok[]) => {
    const isLink = hasName(tokens, "Annot") && hasName(tokens, "Link");
    tokens.forEach((t, i) => {
      if (t.t !== "name") return;
      if (t.v === "OpenAction" && openActionIsView(tokens, i)) return;
      if (t.v === "URI" && tokens[i - 1]?.t === "name" && (tokens[i - 1] as { v: string }).v === "S") return; // the action type; the target key follows
      if (DENIED_NAMES.has(t.v)) {
        found.push(`${label}: /${t.v}`);
      } else if (t.v === "URI") {
        const next = tokens[i + 1];
        if (!isLink) found.push(`${label}: /URI outside a link annotation`);
        else if (next?.t !== "str" || !URI_SCHEMES.test(next.v.trim())) {
          found.push(`${label}: link target is not http, https, mailto or tel${next?.t === "str" ? ` (${next.v.slice(0, 40)})` : ""}`);
        }
      }
    });
  };
  for (const o of objects) look(`object ${o.num}`, o.tokens);
  look("trailer", parsed.loose);
  return [...new Set(found)];
}

// ---------------------------------------------------------------- text

function parseCMap(text: string): Map<number, string> {
  const map = new Map<number, string>();
  const uni = (hex: string) => {
    let s = "";
    for (let i = 0; i + 3 < hex.length + 1; i += 4) s += String.fromCharCode(parseInt(hex.slice(i, i + 4).padEnd(4, "0"), 16));
    return s;
  };
  for (const block of text.matchAll(/beginbfchar([\s\S]*?)endbfchar/g)) {
    for (const m of block[1].matchAll(/<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>/g)) map.set(parseInt(m[1], 16), uni(m[2]));
  }
  for (const block of text.matchAll(/beginbfrange([\s\S]*?)endbfrange/g)) {
    for (const m of block[1].matchAll(/<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*(<[0-9A-Fa-f]+>|\[[^\]]*\])/g)) {
      const lo = parseInt(m[1], 16);
      const hi = parseInt(m[2], 16);
      if (m[3].startsWith("[")) {
        [...m[3].matchAll(/<([0-9A-Fa-f]+)>/g)].forEach((d, i) => map.set(lo + i, uni(d[1])));
      } else {
        const base = m[3].slice(1, -1);
        for (let c = lo; c <= hi && c - lo < 65536; c++) {
          const cp = parseInt(base.slice(-4), 16) + (c - lo);
          map.set(c, uni(base.slice(0, -4)) + String.fromCharCode(cp));
        }
      }
    }
  }
  return map;
}

export interface TextResult {
  text: string;
  errors: string[];
}

/** Text shown by the PDF's content streams, via each font's /ToUnicode map where there is one. */
export function extractPdfText(bytes: Buffer): TextResult {
  const parsed = parsePdf(bytes);
  const { objects, errors } = expandObjects(parsed);
  const byNum = new Map(objects.map((o) => [o.num, o]));
  const ref = (tokens: Tok[], key: string): number | undefined => {
    const i = tokens.findIndex((t) => t.t === "name" && t.v === key);
    return i >= 0 && tokens[i + 1]?.t === "num" && tokens[i + 2]?.t === "num" && (tokens[i + 3] as { v?: string })?.v === "R"
      ? (tokens[i + 1] as { v: number }).v
      : undefined;
  };
  // Resource name -> font object. pdfTeX numbers fonts document-wide (/F8 is one font everywhere).
  const fontByName = new Map<string, number>();
  for (const o of objects) {
    const t = o.tokens;
    for (let i = 0; i < t.length; i++) {
      if (!(t[i].t === "name" && (t[i] as { v: string }).v === "Font" && t[i + 1]?.t === "dopen")) continue;
      for (let j = i + 2; t[j] && t[j].t !== "dclose"; j++) {
        if (t[j].t === "name" && t[j + 1]?.t === "num" && t[j + 2]?.t === "num" && (t[j + 3] as { v?: string })?.v === "R") {
          fontByName.set((t[j] as { v: string }).v, (t[j + 1] as { v: number }).v);
          j += 3;
        }
      }
    }
  }
  const cmapOf = new Map<number, Map<number, string>>();
  const cmapFor = (fontNum: number) => {
    if (cmapOf.has(fontNum)) return cmapOf.get(fontNum);
    const font = byNum.get(fontNum);
    const tu = font && ref(font.tokens, "ToUnicode");
    const stream = tu !== undefined ? byNum.get(tu) : undefined;
    let map: Map<number, string> | undefined;
    if (stream) {
      const dec = decodeStream(stream);
      if (dec.data) map = parseCMap(dec.data.toString("latin1"));
      else errors.push(dec.error ?? "unreadable ToUnicode map");
    }
    cmapOf.set(fontNum, map as Map<number, string>);
    return map;
  };

  const pieces: string[] = [];
  for (const o of objects) {
    if (!o.stream) continue;
    const t = o.tokens;
    if (hasName(t, "Length1") || hasName(t, "Length2") || hasName(t, "FontFile") || hasName(t, "ObjStm")) continue;
    const sub = nameVal(t, "Subtype");
    const type = nameVal(t, "Type");
    if ((sub?.t === "name" && sub.v === "Image") || (type?.t === "name" && (type.v === "XRef" || type.v === "ObjStm" || type.v === "Metadata"))) continue;
    if (hasName(t, "FunctionType") || (hasName(t, "N") && hasName(t, "Alternate"))) continue;
    const dec = decodeStream(o);
    if (!dec.data) {
      errors.push(dec.error ?? `object ${o.num}: unreadable stream`);
      continue;
    }
    const content = dec.data.toString("latin1");
    if (!/\bBT\b/.test(content)) continue;
    let font: Map<number, string> | undefined;
    let size = 10;
    let y = 0; // current line's vertical position
    let shownY: number | undefined; // where text was last shown
    let sep = ""; // what to put before the next text: a space, a line break or a blank line
    let operands: Tok[] = [];
    const num = (i: number) => {
      const t = operands[i];
      return t?.t === "num" ? t.v : 0;
    };
    // A move to a new line: a wide vertical gap is a paragraph break (the validator's
    // letter-date rule needs the blank lines pdftotext produces).
    const moveTo = (newY: number, horizontalOnly: boolean) => {
      if (shownY === undefined) sep = "";
      else if (horizontalOnly || newY === shownY) sep = " ";
      else sep = shownY - newY > 1.7 * size ? "\n\n" : "\n";
      y = newY;
    };
    const show = (str: string) => {
      let line = "";
      for (const ch of str) {
        const code = ch.charCodeAt(0);
        line += font ? (font.get(code) ?? "\uFFFD") : ch;
      }
      if (sep) pieces.push(sep);
      sep = "";
      pieces.push(line);
      shownY = y;
    };
    const lx = new Lexer(content);
    for (let tok = lx.next(); tok; tok = lx.next()) {
      if (tok.t !== "kw") {
        operands.push(tok);
        continue;
      }
      const op = tok.v;
      if (op === "BT") {
        y = 0;
      } else if (op === "Tf") {
        const name = operands.find((x) => x.t === "name") as { v: string } | undefined;
        const fontNum = name && fontByName.get(name.v);
        font = fontNum !== undefined ? cmapFor(fontNum) : undefined;
        const sz = operands.find((x) => x.t === "num") as { v: number } | undefined;
        if (sz && sz.v > 0) size = sz.v;
      } else if (op === "Tj" || op === "'" || op === '"') {
        if (op !== "Tj") moveTo(y - 1.2 * size, false);
        const str = [...operands].reverse().find((x) => x.t === "str") as { v: string } | undefined;
        if (str) show(str.v);
      } else if (op === "TJ") {
        for (const x of operands) {
          if (x.t === "str") show(x.v);
          else if (x.t === "num" && x.v <= -200 && shownY !== undefined && !sep) sep = " ";
        }
      } else if (op === "Td" || op === "TD") {
        moveTo(y + num(1), num(1) === 0);
      } else if (op === "Tm") {
        moveTo(num(5), false);
      } else if (op === "T*") {
        moveTo(y - 1.2 * size, false);
      }
      operands = [];
    }
    pieces.push("\n");
  }
  const text = pieces.join("").replace(/[ \t]+/g, " ").replace(/ ?\n ?/g, "\n").replace(/\n{2,}/g, "\n\n");
  return { text, errors };
}

// ---------------------------------------------------------------- text hazards

// Every colour the templates paint with has a component below 0.7 (the lightest, accentLine, is
// rgb 0.63 0.43 0.04), so any fill with all components at or above it is white or a tint of it.
const LIGHT = 0.7;
const MIN_POINTS = 4; // the smallest size pdfTeX's \tiny gives is 5pt; below 4pt nobody reads it
// Operators that change the fill colour or alpha through something this scan does not model.
const UNMODELLED = new Set(["gs", "sh", "cs", "sc", "scn"]);

/**
 * Ways the text a PDF extractor returns can differ from what a reader sees.
 * Empty means none of them was found. Reasons are specific enough to show the user.
 *
 *  - text painted white or any light tint of it (g, rg, k; a 0.97 grey is as invisible as white),
 *    drawn with a render mode other than fill, or smaller than 4pt:
 *    the reader does not see it, so the extractor's text is not the page's.
 *    (A white letter glued to "120" extracts as "x120" and shows as "120".)
 *  - /ActualText: the PDF says what the text "really" is, and pdftotext believes it.
 *  - a Type3 font: its glyphs are drawings, so the text codes say nothing about the shapes.
 *  - a /ToUnicode map that sends a digit code to anything but that digit, or another code to a digit.
 *
 * Not covered: form XObjects drawn with `Do` (pdfTeX writes one only for \pdfxform, which
 * tex-guard blocks), glyph shapes that differ from their font's encoding (needs a font
 * program; the font commands are blocked), and text hidden under a white rectangle.
 */
export function scanTextHazards(bytes: Buffer): string[] {
  const parsed = parsePdf(bytes);
  const { objects, errors } = expandObjects(parsed);
  const found: string[] = errors.map((e) => `PDF could not be fully read: ${e}`);
  const byNum = new Map(objects.map((o) => [o.num, o]));
  const toUnicodeSeen = new Set<number>();

  for (const o of objects) {
    const t = o.tokens;
    const sub = nameVal(t, "Subtype");
    if (sub?.t === "name" && sub.v === "Type3") found.push(`object ${o.num}: Type3 font (its glyphs are drawings, not the characters the text codes name)`);
    if (hasName(t, "ActualText")) found.push(`object ${o.num}: /ActualText (it replaces the extracted text)`);
    const i = t.findIndex((x) => x.t === "name" && x.v === "ToUnicode");
    if (i >= 0 && t[i + 1]?.t === "num" && t[i + 2]?.t === "num" && (t[i + 3] as { v?: string })?.v === "R") {
      const n = (t[i + 1] as { v: number }).v;
      if (toUnicodeSeen.has(n)) continue;
      toUnicodeSeen.add(n);
      const cm = byNum.get(n);
      const dec = cm && decodeStream(cm);
      if (!dec?.data) {
        found.push(`object ${o.num}: unreadable ToUnicode map${dec?.error ? ` (${dec.error})` : ""}`);
        continue;
      }
      // Only codes the font can show: an icon font maps its whole encoding, digits included.
      const first = nameVal(t, "FirstChar");
      const last = nameVal(t, "LastChar");
      const lo = first?.t === "num" ? first.v : 0;
      const hi = last?.t === "num" ? last.v : 0xffff;
      for (const [code, str] of parseCMap(dec.data.toString("latin1"))) {
        if (code < lo || code > hi) continue;
        const isDigitCode = code >= 0x30 && code <= 0x39;
        if (isDigitCode ? str !== String.fromCharCode(code) : /\p{Nd}/u.test(str)) {
          found.push(`object ${o.num}: ToUnicode maps code ${code.toString(16)} to ${JSON.stringify(str)}; digits must map to themselves and nothing else may map to a digit`);
          break;
        }
      }
    }
  }

  for (const o of objects) {
    if (!o.stream) continue;
    const t = o.tokens;
    if (hasName(t, "Length1") || hasName(t, "Length2") || hasName(t, "FontFile") || hasName(t, "ObjStm")) continue;
    const sub = nameVal(t, "Subtype");
    const type = nameVal(t, "Type");
    if ((sub?.t === "name" && sub.v === "Image") || (type?.t === "name" && (type.v === "XRef" || type.v === "ObjStm" || type.v === "Metadata"))) continue;
    if (hasName(t, "FunctionType") || (hasName(t, "N") && hasName(t, "Alternate"))) continue;
    const dec = decodeStream(o);
    if (!dec.data) {
      found.push(`PDF could not be fully read: ${dec.error ?? `object ${o.num}: unreadable stream`}`);
      continue;
    }
    const content = dec.data.toString("latin1");
    if (!/\bBT\b/.test(content)) continue;
    found.push(...contentStreamHazards(o.num, content));
  }
  return [...new Set(found)];
}

function contentStreamHazards(objNum: number, content: string): string[] {
  const found: string[] = [];
  const where = `object ${objNum}`;
  interface GState { light: boolean; mode: number; ctm: number }
  let gs: GState = { light: false, mode: 0, ctm: 1 };
  const stack: GState[] = [];
  let fontSize = 10;
  let tm = 1;
  let operands: Tok[] = [];
  const n = (i: number) => {
    const x = operands[i];
    return x?.t === "num" ? x.v : NaN;
  };
  const allNums = () => operands.length > 0 && operands.every((x) => x.t === "num");
  const vals = () => operands.map((x) => (x as { v: number }).v);
  const lx = new Lexer(content);
  for (let tok = lx.next(); tok; tok = lx.next()) {
    if (tok.t === "name" && tok.v === "ActualText") found.push(`${where}: /ActualText in the page content (it replaces the extracted text)`);
    if (tok.t !== "kw") {
      operands.push(tok);
      continue;
    }
    const op = tok.v;
    if (op === "q") stack.push({ ...gs });
    else if (op === "Q") gs = stack.pop() ?? gs;
    else if (op === "cm") gs.ctm *= Math.hypot(n(2), n(3)) || 1;
    else if (op === "BT") tm = 1;
    else if (op === "Tm") tm = Math.hypot(n(2), n(3)) || 1;
    else if (op === "Tf") {
      const sz = operands.find((x) => x.t === "num") as { v: number } | undefined;
      if (sz) fontSize = Math.abs(sz.v);
    } else if (op === "Tr") gs.mode = n(0);
    else if (op === "g" && allNums()) gs.light = n(0) >= LIGHT;
    else if (op === "rg" && allNums() && operands.length === 3) gs.light = vals().every((v) => v >= LIGHT);
    else if (op === "k" && allNums() && operands.length === 4) gs.light = vals().every((v) => v <= 1 - LIGHT);
    else if (UNMODELLED.has(op)) found.push(`${where}: fill colour or transparency operator "${op}" is not modelled, so hidden text cannot be ruled out`);
    else if (op === "Tj" || op === "TJ" || op === "'" || op === '"') {
      const size = fontSize * tm * gs.ctm;
      if (gs.light) found.push(`${where}: text painted white or near white`);
      if (gs.mode !== 0) found.push(`${where}: text drawn with render mode ${gs.mode} (only 0, plain fill, is shown as written)`);
      if (size < MIN_POINTS) found.push(`${where}: text smaller than ${MIN_POINTS}pt (${size.toFixed(2)}pt)`);
    }
    operands = [];
  }
  return found;
}

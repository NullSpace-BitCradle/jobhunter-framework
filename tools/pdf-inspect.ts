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
      for (let t = lx.next(); t; t = lx.next()) {
        if (t.t === "kw" && t.v === "endobj") {
          closed = true;
          break;
        }
        if (t.t === "kw" && t.v === "stream") {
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
          continue;
        }
        obj.tokens.push(t);
      }
      if (!closed) errors.push(`object ${num}: no endobj`);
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

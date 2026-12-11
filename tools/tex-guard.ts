#!/usr/bin/env bun
// Cheap first pass over generated TeX source. This is a speed bump, not the
// security boundary: a regex cannot track category codes or macro expansion.
// The real gates are in tools/safe-compile.ts: the recorder file (what TeX
// read and wrote), a scan of the finished PDF for actions and hidden text, and
// the validator run on the text the PDF actually shows. The list stays broad so
// obvious attempts fail before pdflatex starts.
//
// Blocked, by what they would let a resume do:
//   read or write files        \input \openin \read \write \openout \filecontents ...
//   build tokens or catcodes   \catcode \csname \scantokens \makeatletter \uppercase ^^ ...
//   print a number or letter   \number \the \char \numexpr \romannumeral \setcounter ...
//     that is not in the source (the zero-fabrication check reads source text)
//   write raw PDF objects      every \pdf... primitive except \pdfgentounicode, \special,
//     and the hyperref and bookmark keys that write them (\hypersetup, \bookmark, ...)
//   load or define fonts       \font \newfont \DeclareFontShape ... (MiKTeX would start
//     font-generation helper programs that the recorder cannot see)
//   hide or recolour text      \textcolor and \color with any colour but the template's,
//     \colorbox \pagecolor \phantom \tiny \fontsize: a reader must see the text the
//     extractor returns
//   define macros in the body  \def \newcommand \let ...: a claim hidden in a macro never
//     reaches the validator, which reads the body text
//
// The preamble is not screened token by token. checkPreamble requires it to be
// the template's, byte for byte, so nothing between \documentclass and
// \begin{document} can define a macro or set a PDF key.

import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { normalizeEol } from "./latex";

const blocked = new Set([
  // files
  "input", "include", "openin", "read", "readline", "write", "openout", "filecontents", "verb", "InputIfFileExists",
  "lstinputlisting", "verbatiminput", "pdfobj", "pdffiledump", "pdfmdfivesum", "pdffilesize",
  // tokens, catcodes, expansion tricks
  "catcode", "lccode", "uccode", "sfcode", "mathcode", "delcode", "makeatletter", "csname", "scantokens", "UseName",
  "uppercase", "lowercase", "detokenize", "string", "meaning", "jobname", "fontname",
  "ExplSyntaxOn", "ProvidesExplFile", "ProvidesExplPackage", "ProvidesExplClass", "directlua", "luaexec",
  // printing a character or number computed by TeX
  "number", "the", "char", "chardef", "mathchar", "mathchardef", "symbol", "numexpr", "dimexpr", "glueexpr", "muexpr",
  "romannumeral", "fpeval", "inteval", "arabic", "roman", "Roman", "alph", "Alph", "fnsymbol", "value",
  "setcounter", "addtocounter", "stepcounter", "refstepcounter", "year", "month", "day", "time",
  // raw PDF and DVI-style specials, and the package keys that write raw PDF (an action, a page mode,
  // a base URL): every one of them is a way to put bytes into a PDF object
  "special", "hypersetup", "hyperbaseurl", "bookmark", "bookmarksetup", "bookmarkdefinestyle", "DocumentMetadata",
  // fonts
  "font", "newfont", "usefont", "DeclareFontShape", "DeclareFontFamily", "DeclareFixedFont", "DeclareFontEncoding",
  "DeclareSymbolFont", "DeclareMathAlphabet", "SetSymbolFont", "DeclareTextSymbol",
  // text a reader cannot see, or that covers other text
  "phantom", "hphantom", "vphantom", "tiny", "fontsize", "colorbox", "fcolorbox", "pagecolor", "nopagecolor", "mathcolor",
  // xcolor commands that define or redefine a colour the whitelist below trusts (cvblue is undefined in the
  // resume template, so \providecolor{cvblue}{gray}{0.97} would make "cvblue" near-white), or shift every colour
  "providecolor", "providecolorlet", "providecolorset", "definecolorset", "DefineNamedColor", "blendcolors", "maskcolors",
  "preparecolor", "selectcolormodel", "XC@mcolor",
]);

// Only after \begin{document}. The template's preamble defines its own macros and colours;
// the body may not add any, and may not load anything.
const bodyBlocked = new Set([
  "def", "gdef", "edef", "xdef", "let", "futurelet", "newcommand", "renewcommand", "providecommand", "DeclareRobustCommand",
  "newenvironment", "renewenvironment", "NewDocumentCommand", "RenewDocumentCommand", "ProvideDocumentCommand",
  "DeclareDocumentCommand", "NewDocumentEnvironment", "RenewDocumentEnvironment", "NewCommandCopy", "RenewCommandCopy",
  "newcounter", "newcount", "newtoks", "newif", "newlength", "newsavebox", "newbox", "definecolor", "colorlet",
  // box registers: \setbox0\hbox{Google} then \headingBf{\box0}{} would carry a claim the validator never reads
  "setbox", "sbox", "savebox", "usebox", "box", "copy", "unhbox", "unhcopy", "unvbox", "unvcopy", "lrbox",
  "usepackage", "RequirePackage", "documentclass", "LoadClass", "AtBeginDocument", "AtEndDocument", "AtBeginShipout",
  "AtBeginShipoutNext", "AddToHook", "AtEndPreamble",
]);

// Only this \pdf... primitive is used by the templates (searchable text for ATS portals).
const PDF_ALLOWED = new Set(["pdfgentounicode"]);

// The colours the templates define (or xcolor's black). Anything else, white above all,
// can hide a letter that the extractor returns and the page does not show.
const COLOR_ALLOWED = /^\s*\{\s*(?:accentTitle|accentText|accentLine|cvteal|cvblue|black)\s*\}/;

const BEGIN_DOCUMENT = /\\begin\s*\{\s*document\s*\}/g;

/** True when index `i` of `s` is after an unescaped % on its line. */
function inComment(s: string, i: number): boolean {
  const start = s.lastIndexOf("\n", i - 1) + 1;
  for (let k = start; k < i; k++) {
    if (s[k] === "\\") k++;
    else if (s[k] === "%") return true;
  }
  return false;
}

/** Offsets of every \begin{document} that is not in a comment: [start, end). */
function documentStarts(s: string): [number, number][] {
  return [...s.matchAll(BEGIN_DOCUMENT)].filter((m) => !inComment(s, m.index)).map((m) => [m.index, m.index + m[0].length]);
}

export function findUnsafeTex(source: string): { token: string; line: number }[] {
  const tex = normalizeEol(source);
  const findings: { token: string; line: number }[] = [];
  const bodyStart = documentStarts(tex)[0]?.[1] ?? Infinity;
  let lineStart = 0;
  tex.split("\n").forEach((line, i) => {
    const base = lineStart;
    lineStart += line.length + 1;
    // Consume control symbols so escaped percent signs and backslashes are
    // interpreted before comments. TeX's ^^ notation can encode tokens.
    for (const match of line.matchAll(/\\([A-Za-z]+)|\\(?!\^\^)[^\n]|%[^\n]*|\^\^|`/g)) {
      const [token, command] = match;
      if (token === "^^") {
        findings.push({ token, line: i + 1 });
        continue;
      }
      if (token === "`") {
        // LaTeX quotes (`` and `x') are text. A backtick is a character-code
        // constant (\number`\x is 120) when a control sequence follows a single
        // one, or when it follows "=".
        const before = line.slice(0, match.index);
        const after = line.slice(match.index + 1);
        const single = !before.endsWith("`") && !after.startsWith("`");
        if ((single && after.startsWith("\\")) || /=\s*$/.test(before)) findings.push({ token, line: i + 1 });
        continue;
      }
      if (command === undefined) continue;
      const rest = () => tex.slice(base + match.index + token.length);
      // \begin{filecontents*}: the environment name is not a control sequence.
      if (command === "begin" && /^[ \t]*\{[ \t]*filecontents/.test(line.slice(match.index + token.length))) {
        findings.push({ token: "\\begin{filecontents}", line: i + 1 });
        continue;
      }
      if (command.startsWith("pdf") && !PDF_ALLOWED.has(command)) {
        findings.push({ token, line: i + 1 });
        continue;
      }
      if (command === "color" || command === "textcolor") {
        if (!COLOR_ALLOWED.test(rest())) findings.push({ token: token + (/^\s*(?:\[[^\]\n]*\])?\s*(?:\{[^}\n]*\})?/.exec(rest())?.[0] ?? "").replace(/\s+(?=[\[{])/g, ""), line: i + 1 });
        continue;
      }
      // \href[pdfnewwindow=...,page=...]{url}{text}: options write raw dictionary entries.
      if (command === "href" && /^\s*\[/.test(rest())) {
        findings.push({ token: "\\href[", line: i + 1 });
        continue;
      }
      if (bodyBlocked.has(command) && base + match.index >= bodyStart) {
        findings.push({ token, line: i + 1 });
        continue;
      }
      if (!blocked.has(command)) continue;
      if (command === "input" && /^[ \t]*\{glyphtounicode\}/.test(line.slice(match.index + token.length))) continue;
      findings.push({ token, line: i + 1 });
    }
  });
  return findings;
}

// ---------------------------------------------------------------- preamble lock

const TEMPLATES = ["resume-template.tex", "cover-letter-template.tex"];
const canonical = (s: string) =>
  normalizeEol(s).replace(/^﻿/, "").split("\n").map((l) => l.replace(/[ \t]+$/, "")).join("\n").trim();

let templatePreambles: string[] | undefined;
function loadTemplatePreambles(): string[] {
  if (!templatePreambles) {
    templatePreambles = TEMPLATES.map((name) => {
      const path = join(import.meta.dir, "..", "templates", name);
      if (!existsSync(path)) throw new Error(`template missing: ${path}`);
      const tex = normalizeEol(readFileSync(path, "utf8"));
      const start = documentStarts(tex)[0];
      if (!start) throw new Error(`${name} has no \\begin{document}`);
      return canonical(tex.slice(0, start[0]));
    });
  }
  return templatePreambles;
}

/**
 * The text before \begin{document} must be the preamble of resume-template.tex or of
 * cover-letter-template.tex, byte for byte (line endings and trailing spaces aside), and
 * \begin{document} may appear once, with nothing after \end{document} but whitespace and comments.
 * Nothing in the preamble can then define a macro, load a package or set a PDF key.
 */
export function checkPreamble(source: string): { token: string; line: number }[] {
  const tex = normalizeEol(source);
  const starts = documentStarts(tex);
  if (!starts.length) return [{ token: "no \\begin{document}", line: 1 }];
  const lineAt = (i: number) => tex.slice(0, i).split("\n").length;
  if (starts.length > 1) return [{ token: "more than one \\begin{document}", line: lineAt(starts[1][0]) }];

  const findings: { token: string; line: number }[] = [];
  const mine = canonical(tex.slice(0, starts[0][0]));
  let templates: string[];
  try {
    templates = loadTemplatePreambles();
  } catch (err) {
    return [{ token: (err as Error).message, line: 1 }];
  }
  if (!templates.includes(mine)) {
    // Point at the first line that differs from the closer template.
    const mineLines = mine.split("\n");
    const best = templates.map((t) => {
      const tl = t.split("\n");
      let k = 0;
      while (k < mineLines.length && k < tl.length && mineLines[k] === tl[k]) k++;
      return k;
    });
    findings.push({ token: "preamble is not the template's (copy it verbatim)", line: Math.max(...best) + 1 });
  }

  const end = [...tex.matchAll(/\\end\s*\{\s*document\s*\}/g)].filter((m) => !inComment(tex, m.index));
  if (end.length !== 1) {
    findings.push({ token: "\\end{document} must appear exactly once", line: end[1] ? lineAt(end[1].index) : lineAt(tex.length) });
  } else {
    const after = tex.slice(end[0].index + end[0][0].length).replace(/%[^\n]*/g, "");
    if (after.trim()) findings.push({ token: "text after \\end{document}", line: lineAt(end[0].index) + 1 });
  }
  return findings;
}

/** Everything the source-level guard checks: the token screen and the preamble lock. */
export const guardTex = (tex: string) => [...findUnsafeTex(tex), ...checkPreamble(tex)];

if (import.meta.main) {
  const paths = process.argv.slice(2);
  if (!paths.length) {
    console.error("Usage: bun tools/tex-guard.ts <file.tex> [file.tex ...]");
    process.exit(2);
  }

  let failed = false;
  for (const path of paths) {
    let tex: string;
    try {
      tex = readFileSync(path, "utf8");
    } catch (err) {
      console.error(`Cannot read ${path}: ${(err as Error).message}`);
      process.exit(2);
    }
    for (const { token, line } of guardTex(tex)) {
      console.error(`${path}:${line}: disallowed TeX token ${token}`);
      failed = true;
    }
  }
  process.exit(failed ? 1 : 0);
}

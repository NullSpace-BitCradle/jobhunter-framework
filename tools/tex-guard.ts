#!/usr/bin/env bun
// Cheap first pass over generated TeX source. This is a speed bump, not the
// security boundary: a regex cannot track category codes or macro expansion.
// The real gates are in tools/safe-compile.ts: the recorder file (what TeX
// read and wrote), a scan of the finished PDF for actions, and the validator
// run on the text the PDF actually shows. The list stays broad so obvious
// attempts fail before pdflatex starts.
//
// Blocked, by what they would let a resume do:
//   read or write files        \input \openin \read \write \openout \filecontents ...
//   build tokens or catcodes   \catcode \csname \scantokens \makeatletter \uppercase ^^ ...
//   print a number or letter   \number \the \char \numexpr \romannumeral \setcounter ...
//     that is not in the source (the zero-fabrication check reads source text)
//   write raw PDF objects      every \pdf... primitive except \pdfgentounicode, \special
//   load or define fonts       \font \newfont \DeclareFontShape ... (MiKTeX would start
//     font-generation helper programs that the recorder cannot see)

import { readFileSync } from "node:fs";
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
  // raw PDF and DVI-style specials
  "special",
  // fonts
  "font", "newfont", "usefont", "DeclareFontShape", "DeclareFontFamily", "DeclareFixedFont", "DeclareFontEncoding",
  "DeclareSymbolFont", "DeclareMathAlphabet", "SetSymbolFont", "DeclareTextSymbol",
]);

// Only this \pdf... primitive is used by the templates (searchable text for ATS portals).
const PDF_ALLOWED = new Set(["pdfgentounicode"]);

export function findUnsafeTex(tex: string): { token: string; line: number }[] {
  const findings: { token: string; line: number }[] = [];
  normalizeEol(tex).split("\n").forEach((line, i) => {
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
      // \begin{filecontents*}: the environment name is not a control sequence.
      if (command === "begin" && /^[ \t]*\{[ \t]*filecontents/.test(line.slice(match.index + token.length))) {
        findings.push({ token: "\\begin{filecontents}", line: i + 1 });
        continue;
      }
      if (command.startsWith("pdf") && !PDF_ALLOWED.has(command)) {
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
    for (const { token, line } of findUnsafeTex(tex)) {
      console.error(`${path}:${line}: disallowed TeX token ${token}`);
      failed = true;
    }
  }
  process.exit(failed ? 1 : 0);
}

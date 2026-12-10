#!/usr/bin/env bun
// Cheap first pass over generated TeX source: direct file I/O, catcode and
// token-building primitives. This is a speed bump, not the security boundary:
// a regex cannot track category codes, so tools/safe-compile.ts compiles in an
// empty temp dir and checks the recorder file. The list stays broad anyway so
// obvious attempts fail before pdflatex starts.

import { readFileSync } from "node:fs";
import { normalizeEol } from "./latex";

const blocked = new Set([
  "input", "include", "openin", "read", "readline", "write", "openout", "catcode",
  "filecontents", "verb", "makeatletter", "csname", "scantokens", "pdfobj", "pdffiledump", "pdfmdfivesum",
  "pdffilesize", "InputIfFileExists", "lstinputlisting", "verbatiminput", "UseName",
]);

export function findUnsafeTex(tex: string): { token: string; line: number }[] {
  const findings: { token: string; line: number }[] = [];
  normalizeEol(tex).split("\n").forEach((line, i) => {
    // Consume control symbols so escaped percent signs and backslashes are
    // interpreted before comments. TeX's ^^ notation can encode tokens.
    for (const match of line.matchAll(/\\([A-Za-z]+)|\\(?!\^\^)[^\n]|%[^\n]*|\^\^/g)) {
      const [token, command] = match;
      if (token === "^^") {
        findings.push({ token, line: i + 1 });
        continue;
      }
      // \begin{filecontents*}: the environment name is not a control sequence.
      if (command === "begin" && /^[ \t]*\{[ \t]*filecontents/.test(line.slice(match.index + token.length))) {
        findings.push({ token: "\\begin{filecontents}", line: i + 1 });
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

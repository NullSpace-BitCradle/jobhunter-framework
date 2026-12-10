import { expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { findUnsafeTex } from "./tex-guard";

test.each([
  [String.raw`\input{other}`, "\\input"],
  [String.raw`\include{other}`, "\\include"],
  [String.raw`\openin0`, "\\openin"],
  [String.raw`\read0`, "\\read"],
  [String.raw`\readline0`, "\\readline"],
  [String.raw`\write18`, "\\write"],
  ["\\immediate% comment\n\\write0", "\\write"],
  [String.raw`\openout0`, "\\openout"],
  [String.raw`\catcode`, "\\catcode"],
  [String.raw`\input{./glyphtounicode}`, "\\input"],
  [String.raw`\input glyphtounicode`, "\\input"],
  ["^^", "^^"],
])("flags disallowed source in %s", (tex, token) => {
  expect(findUnsafeTex(`${tex}\n\\begin{document}`)).toEqual([{ token, line: tex.split("\n").length }]);
});

test("skips comments and matches complete control sequence names", () => {
  const tex = String.raw`% \input{other}
\\% \write18
\% \openin0
\includegraphics{photo}
\input{glyphtounicode}`;
  expect(findUnsafeTex(tex.replaceAll("\n", "\r\n"))).toEqual([{ token: "\\openin", line: 3 }]);
});

test.each(["resume-template.tex", "cover-letter-template.tex"])("accepts %s", (name) => {
  const tex = readFileSync(join(import.meta.dir, "..", "templates", name), "utf8");
  expect(findUnsafeTex(tex)).toEqual([]);
});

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
  [String.raw`\csname input\endcsname{x}`, "\\csname"],
  [String.raw`\UseName{input}{x}`, "\\UseName"],
  [String.raw`\InputIfFileExists{x}{}{}`, "\\InputIfFileExists"],
  [String.raw`\makeatletter\@@input x`, "\\makeatletter"],
  [String.raw`\scantokens{x}`, "\\scantokens"],
  [String.raw`\immediate\pdfobj stream file {x}`, "\\pdfobj"],
  [String.raw`\pdffiledump offset 0 length 8 {x}`, "\\pdffiledump"],
  [String.raw`\pdfmdfivesum file {x}`, "\\pdfmdfivesum"],
  [String.raw`\pdffilesize{x}`, "\\pdffilesize"],
  [String.raw`\lstinputlisting{x}`, "\\lstinputlisting"],
  [String.raw`\verbatiminput{x}`, "\\verbatiminput"],
  [String.raw`\verb|%|\input{x}`, "\\verb"],
  [String.raw`\filecontents{x}{y}`, "\\filecontents"],
  [String.raw`\begin{filecontents*}[overwrite]{x}`, "\\begin{filecontents}"],
  [String.raw`\begin {filecontents}{x}`, "\\begin{filecontents}"],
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

// Printing a number, letter or object the source never spells out.
test.each([
  [String.raw`\number`+"`"+String.raw`\x`, "\\number"],
  [String.raw`\the\count0`, "\\the"],
  [String.raw`\char49`, "\\char"],
  [String.raw`\chardef\x=49 \x`, "\\chardef"],
  [String.raw`\symbol{49}`, "\\symbol"],
  [String.raw`\numexpr 60+60\relax`, "\\numexpr"],
  [String.raw`\romannumeral 120`, "\\romannumeral"],
  [String.raw`\uppercase{x}`, "\\uppercase"],
  [String.raw`\lowercase{x}`, "\\lowercase"],
  [String.raw`\lccode`+"`"+String.raw`a=`+"`"+"1", "\\lccode"],
  [String.raw`\setcounter{page}{120}\thepage`, "\\setcounter"],
  [String.raw`\addtocounter{page}{9}`, "\\addtocounter"],
  [String.raw`\arabic{page}`, "\\arabic"],
  [String.raw`\ExplSyntaxOn`, "\\ExplSyntaxOn"],
  ["\\count0=`\\x", "`"],
  ["\\ifnum`a=97 x\\fi %\n\\count1=`a", "`"],
])("flags a computed number or character: %s", (tex, token) => {
  const found = findUnsafeTex(`${tex}\n`);
  expect(found.map((f) => f.token)).toContain(token);
});

// Raw PDF objects and actions, specials, fonts.
test.each([
  String.raw`\pdfcatalog{/OpenAction}`, String.raw`\pdfannot{/Subtype /Link}`, String.raw`\pdfstartlink`, String.raw`\pdfnames{}`,
  String.raw`\pdfliteral{q}`, String.raw`\pdfglyphtounicode{a}{0031}`, String.raw`\pdfstrcmp{a}{b}`, String.raw`\special{pdf:code}`,
  String.raw`\pdf_object_new:n`,
  String.raw`\font\y=missingfont`, String.raw`\newfont{\y}{missingfont}`, String.raw`\DeclareFontShape{T1}{x}{m}{n}{<->x}{}`,
  String.raw`\usefont{T1}{x}{m}{n}`,
])("flags a PDF object, special or font command: %s", (tex) => {
  expect(findUnsafeTex(`${tex}\n`).length).toBeGreaterThan(0);
});

test("the one allowed \\pdf primitive is \\pdfgentounicode", () => {
  expect(findUnsafeTex("\\input{glyphtounicode}\n\\pdfgentounicode=1\n")).toEqual([]);
});

test("LaTeX quotes and the template's footer commands are not flagged", () => {
  const tex = [
    "``quoted text'' and `single' quotes",
    "``\\emph{emphasised}'' and an apostrophe d'accord",
    "\\thepage/\\pageref{LastPage} \\numberedPages \\textsc{Name}",
    "Cut costs by 40\\% in `x' and ``y''.",
  ].join("\n");
  expect(findUnsafeTex(tex)).toEqual([]);
});

test("a computed value hidden in the preamble is found too: the whole file is scanned", () => {
  const tex = "\\documentclass{article}\n\\def\\n{\\number`\\x}\n\\begin{document}\n\\n\n\\end{document}\n";
  expect(findUnsafeTex(tex).map((f) => f.token).sort()).toEqual(["\\number", "`"].sort());
});

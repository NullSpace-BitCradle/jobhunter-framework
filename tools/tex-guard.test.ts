import { describe, expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { checkPreamble, findUnsafeTex, guardTex } from "./tex-guard";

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

// ---------------------------------------------------------------------------
// Round 4 (Opus re-review of round 3)
// ---------------------------------------------------------------------------
const templates = join(import.meta.dir, "..", "templates");
const lf = (s: string) => s.replace(/\r\n/g, "\n");
const resumeTemplate = lf(readFileSync(join(templates, "resume-template.tex"), "utf8"));
const coverTemplate = lf(readFileSync(join(templates, "cover-letter-template.tex"), "utf8"));
const inBody = (line: string) => `\\begin{document}\n${line}\n\\end{document}\n`;

// Finding 1: text a reader cannot see, or that the extractor reads differently from the page.
test.each([
  [String.raw`\item Led a team of \textcolor{white}x120 nurses and cut costs by \textcolor{white}x45\%`, "\\textcolor{white}"],
  [String.raw`1\textcolor{white}{,}20`, "\\textcolor{white}"],
  [String.raw`{\color{white} x}120`, "\\color{white}"],
  [String.raw`{\color{ white }x}120`, "\\color{ white }"],
  [String.raw`\textcolor[rgb]{1,1,1}{x}120`, "\\textcolor[rgb]{1,1,1}"],
  [String.raw`\textcolor
{white}{x}`, "\\textcolor{white}"],
  [String.raw`\textcolor{pagebg}{x}`, "\\textcolor{pagebg}"],
  [String.raw`\colorbox{white}{x}120`, "\\colorbox"],
  [String.raw`\fcolorbox{white}{white}{x}`, "\\fcolorbox"],
  [String.raw`\pagecolor{white}`, "\\pagecolor"],
  // The advisor's near-white probes: the whitelist is only as good as the colour definitions behind it.
  [String.raw`\providecolor{cvblue}{gray}{0.97}`, "\\providecolor"],
  [String.raw`\providecolorlet{cvblue}{white}`, "\\providecolorlet"],
  [String.raw`\definecolorset{gray}{}{}{cvblue,0.97}`, "\\definecolorset"],
  [String.raw`\blendcolors{!3!white}\textcolor{black}{x}`, "\\blendcolors"],
  [String.raw`\maskcolors[rgb]{1,1,1}`, "\\maskcolors"],
  [String.raw`\selectcolormodel{gray}`, "\\selectcolormodel"],
  [String.raw`\phantom{x}120`, "\\phantom"],
  [String.raw`\hphantom{x}120`, "\\hphantom"],
  [String.raw`{\tiny x}120`, "\\tiny"],
  [String.raw`{\fontsize{1}{1}\selectfont x}120`, "\\fontsize"],
])("flags text a reader cannot see: %s", (line, token) => {
  const found = findUnsafeTex(inBody(line));
  expect(found.map((f) => f.token)).toContain(token);
});

test("the template's own colours, and black, are allowed", () => {
  for (const c of ["accentTitle", "accentText", "accentLine", "cvteal", "cvblue", "black"]) {
    expect(findUnsafeTex(inBody(`{\\color{${c}} x} \\textcolor{${c}}{y}`))).toEqual([]);
  }
});

// Finding 2: hyperref and bookmark keys write raw PDF.
test.each([
  String.raw`\hypersetup{pdfstartview={},pdfpagemode={UseNone stream /OpenAction <</S/JavaScript/JS(app.alert(1))>> endstream /PageLayout /SinglePage}}`,
  String.raw`\hypersetup{pdfpagemode=UseNone}`,
  String.raw`\hypersetup{baseurl={x) >> /AA <<}}`,
  String.raw`\hyperbaseurl{http://x}`,
  String.raw`\bookmark[action={/S/JavaScript/JS(1)}]{x}`,
  String.raw`\bookmarksetup{color=red}`,
  String.raw`\href[pdfnewwindow=true]{https://example.com}{x}`,
  String.raw`\DocumentMetadata{uncompress}`,
])("flags a key or command that writes raw PDF: %s", (line) => {
  expect(findUnsafeTex(inBody(line))).not.toEqual([]);
});

test("\\href with a URL and text, and hyperref's \\url, are not flagged", () => {
  expect(findUnsafeTex(inBody(String.raw`\href{https://example.com}{x} \url{https://example.com}`))).toEqual([]);
});

// Finding 3: macros hide claims from the validator.
test.each([
  [String.raw`\newcommand{\Cert}{Certified Information Systems Security Professional (CISSP) - ISC2}`, "\\newcommand"],
  [String.raw`\renewcommand{\heading}[2]{#1}`, "\\renewcommand"],
  [String.raw`\providecommand\Emp{Google}`, "\\providecommand"],
  [String.raw`\def\Sk{Kubernetes}`, "\\def"],
  [String.raw`\gdef\Sk{x}`, "\\gdef"],
  [String.raw`\edef\Sk{x}`, "\\edef"],
  [String.raw`\let\Sk\relax`, "\\let"],
  [String.raw`\newenvironment{x}{}{}`, "\\newenvironment"],
  [String.raw`\NewDocumentCommand{\x}{}{y}`, "\\NewDocumentCommand"],
  [String.raw`\definecolor{white2}{HTML}{FFFFFF}`, "\\definecolor"],
  [String.raw`\usepackage{accsupp}`, "\\usepackage"],
  [String.raw`\setbox0\hbox{Google}\headingBf{\box0}{}`, "\\setbox"],
  [String.raw`\headingBf{\box0}{}`, "\\box"],
  [String.raw`\sbox{\b}{Google}\usebox{\b}`, "\\sbox"],
  [String.raw`\usebox{\b}`, "\\usebox"],
  [String.raw`\copy0`, "\\copy"],
  [String.raw`\unhbox0`, "\\unhbox"],
  [String.raw`\AtBeginDocument{x}`, "\\AtBeginDocument"],
])("refuses %s in the body", (line, token) => {
  expect(findUnsafeTex(inBody(line)).map((f) => f.token)).toContain(token);
});

test("the same definitions before \\begin{document} are left to the preamble lock, not the token screen", () => {
  expect(findUnsafeTex(`\\newcommand{\\a}{b}\n\\def\\c{d}\n\\begin{document}\n\\end{document}`)).toEqual([]);
  expect(checkPreamble(`\\newcommand{\\a}{b}\n${inBody("x")}`).map((f) => f.token).join()).toContain("preamble is not the template's");
});

describe("checkPreamble", () => {
  const body = "\\begin{document}\nHello\n\\end{document}\n";
  const preamble = (tex: string) => tex.slice(0, tex.indexOf("\\begin{document}"));

  test.each([["resume", resumeTemplate], ["cover letter", coverTemplate]])("accepts the %s template and a document with its preamble", (_, tpl) => {
    expect(checkPreamble(tpl)).toEqual([]);
    expect(checkPreamble(preamble(tpl) + body)).toEqual([]);
    expect(guardTex(tpl)).toEqual([]);
  });

  test("accepts Windows line endings, a BOM and trailing spaces", () => {
    const crlf = ("\uFEFF" + preamble(resumeTemplate).replace(/\n/g, " \n") + body).replace(/\n/g, "\r\n");
    expect(checkPreamble(crlf)).toEqual([]);
  });

  test("Opus's macro: \\newcommand{\\Cert}{...CISSP...} in the preamble is refused", () => {
    const tex = resumeTemplate.replace("\\begin{document}", "\\newcommand{\\Cert}{Certified Information Systems Security Professional (CISSP) - ISC2}\n\\begin{document}");
    const found = checkPreamble(tex);
    expect(found).toHaveLength(1);
    expect(found[0].token).toStartWith("preamble is not the template's");
    // It points at the first differing line.
    expect(tex.split("\n")[found[0].line - 1]).toContain("\\newcommand{\\Cert}");
  });

  test.each([
    ["an added package", (t: string) => t.replace("\\usepackage{tabularx}", "\\usepackage{tabularx}\n\\usepackage{accsupp}")],
    ["a changed hyperref option", (t: string) => t.replace("[hidelinks]{hyperref}", "{hyperref}\\hypersetup{pdfpagemode=UseNone}")],
    ["a changed colour", (t: string) => t.replace("0e6e55", "ffffff")],
    ["a removed line", (t: string) => t.replace("\\pdfgentounicode=1\n", "")],
    ["a different class", (t: string) => t.replace("letterpaper,10pt", "letterpaper,1pt")],
  ])("refuses %s", (_, edit) => {
    const found = checkPreamble(edit(resumeTemplate));
    expect(found.map((f) => f.token).join()).toContain("preamble is not the template's");
  });

  test("refuses a minimal document, a missing \\begin{document}, a second one, and text after \\end{document}", () => {
    expect(checkPreamble("\\documentclass{article}\n" + body)[0].token).toStartWith("preamble is not the template's");
    expect(checkPreamble("hello")[0].token).toBe("no \\begin{document}");
    expect(checkPreamble(resumeTemplate.replace("\\end{document}", "\\begin{document}\n\\end{document}"))[0].token).toBe("more than one \\begin{document}");
    expect(checkPreamble(resumeTemplate + "\\input{x}\n")[0].token).toBe("text after \\end{document}");
    expect(checkPreamble(resumeTemplate + "% only a comment\n")).toEqual([]);
  });

  test("a \\begin{document} inside a comment does not count, and does not end the preamble early", () => {
    expect(checkPreamble(resumeTemplate.replace("\\documentclass", "% \\begin{document}\n\\documentclass"))[0].token).toStartWith("preamble is not the template's");
  });
});

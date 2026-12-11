import { afterAll, beforeAll, describe, expect, test } from "bun:test";
import { spawnSync } from "node:child_process";
import {
  existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, realpathSync, rmSync, symlinkSync, writeFileSync,
} from "node:fs";
import { delimiter, join } from "node:path";
import { homedir, tmpdir } from "node:os";
import {
  NAME_RE, checkFls, compileCommand, defaultMcdPath, isInside, parseKpseValue, safeCompile, texRoots, type SafeCompileOptions,
} from "./safe-compile";

const repo = join(import.meta.dir, "..");
const tempRoot = realpathSync(mkdtempSync(join(tmpdir(), "sc-test-")));
afterAll(() => rmSync(tempRoot, { recursive: true, force: true }));
const fwd = (p: string) => p.replaceAll("\\", "/");
/** safeCompile without the career-document gates, for tests of the other gates. */
// Its fixtures are minimal documents, not résumés, so the preamble lock is off here; the lock has its own tests below.
const sc = (file: string, o: SafeCompileOptions = {}) => safeCompile(file, { contentCheck: false, lockPreamble: false, ...o });
const example = (name: string) => readFileSync(join(repo, "examples", name), "utf8");
const exampleMcd = join(repo, "examples", "career-document.example.md");

// ---------------------------------------------------------------------------
// The recorder gate on fixture strings. These need no TeX installation.
// ---------------------------------------------------------------------------
describe("checkFls", () => {
  const temp = join(tempRoot, "temp");
  const sibling = join(tempRoot, "temp-evil");
  const root = join(tempRoot, "texroot");
  const rootSibling = join(tempRoot, "texroot-evil");
  const outside = join(tempRoot, "outside");
  beforeAll(() => {
    for (const d of [temp, sibling, root, rootSibling, outside, join(temp, "sub")]) mkdirSync(d, { recursive: true });
  });
  const fls = (...lines: string[]) => [`PWD ${temp}`, ...lines].join("\n");
  const check = (...lines: string[]) => checkFls(fls(...lines), temp, [root]);

  test("accepts the job file, its own outputs, and TeX-root files", () => {
    expect(check(
      "INPUT job.tex", `INPUT ${join(root, "tex", "latex", "base", "article.cls")}`, "OUTPUT job.aux", "INPUT job.aux",
      `OUTPUT ${join(temp, "job.pdf")}`, "OUTPUT job.out", "INPUT ./job.out", `INPUT ${join(temp, "sub", "x.tex")}`,
      `INPUT ${join(root, "fonts", "tfm", "public", "x.tfm")}`, `INPUT ${join(root, "miktex", "data", "le", "pdftex", "pdflatex.fmt")}`,
    )).toEqual([]);
  });

  test.each([
    ["a sibling directory sharing the temp prefix", `INPUT ${join(sibling, "x")}`],
    ["a parent-relative path", "INPUT ../outside/canary.txt"],
    ["a dotted path that climbs out of the temp dir", `INPUT ${join(temp, "sub", "..", "..", "outside", "canary.txt")}`],
    ["a sibling of a TeX root sharing its prefix", `INPUT ${join(rootSibling, "tex", "x.sty")}`],
    ["a path that climbs out of a TeX root", `INPUT ${join(root, "..", "outside", "canary.txt")}`],
    ["an absolute path elsewhere", `INPUT ${join(outside, "canary.txt")}`],
  ])("refuses an INPUT from %s", (_, line) => {
    const found = check("INPUT job.tex", line);
    expect(found).toHaveLength(1);
    expect(found[0]).toStartWith("INPUT outside the TeX roots");
  });

  test.each([
    ["another name at the top level", "OUTPUT victim.tex"],
    ["a subdirectory", "OUTPUT sub/job.aux"],
    ["the source itself", "OUTPUT job.tex"],
    ["a script extension", "OUTPUT job.sh"],
    ["a parent directory", "OUTPUT ../job.aux"],
    ["an absolute path elsewhere", `OUTPUT ${join(outside, "job.aux")}`],
    ["a name that only starts with job", "OUTPUT jobx.aux"],
    ["the recorder file itself", "OUTPUT job.fls"],
  ])("refuses an OUTPUT to %s", (_, line) => {
    expect(check(line)).toEqual([line.replace(/^OUTPUT /, "OUTPUT not allowed: ")]);
  });

  test("fails closed on a wrong PWD, a missing PWD, and unparseable lines", () => {
    expect(checkFls(`PWD ${outside}\nINPUT job.tex`, temp, [root])[0]).toStartWith("PWD is not the temp dir");
    expect(checkFls("INPUT job.tex", temp, [root])).toEqual(["recorder file has no PWD line"]);
    expect(check("READ something")[0]).toStartWith("unparseable recorder line");
  });

  test("a symlink inside the temp dir cannot lead outside it", () => {
    try {
      symlinkSync(outside, join(temp, "link"), "junction");
    } catch {
      return; // no permission to create links on this machine
    }
    expect(check("INPUT link/canary.txt")).toHaveLength(1);
  });

  test.skipIf(process.platform !== "win32")("handles backslashes, case, and the extended-length prefix on Windows", () => {
    expect(check(`INPUT ${join(root, "tex", "x.sty").toUpperCase()}`)).toEqual([]);
    expect(check(`INPUT \\\\?\\${join(root, "tex", "x.sty")}`)).toEqual([]);
    expect(check("INPUT sub\\x.tex")).toEqual([]);
    expect(check("INPUT ..\\outside\\canary.txt")).toHaveLength(1);
    expect(check("INPUT \\\\server\\share\\canary.txt")).toHaveLength(1);
  });
});

// What a TeX tree may be read for. Fixture strings, so these run in CI too.
describe("checkFls: read-only parts of the TeX installation", () => {
  const temp = join(tempRoot, "rtemp");
  const dist = join(tempRoot, "dist");
  const data = join(tempRoot, "data");
  beforeAll(() => {
    for (const d of [temp, dist, data]) mkdirSync(d, { recursive: true });
  });
  const run = (...lines: string[]) => checkFls([`PWD ${temp}`, ...lines].join("\n"), temp, { dist: [dist], data: [data] });
  const refused = (path: string) => [`INPUT outside the TeX roots: ${path}`];

  test("a distribution tree may be read for tex/, fonts/ and formats", () => {
    expect(run(
      `INPUT ${join(dist, "tex", "latex", "base", "article.cls")}`, `INPUT ${join(dist, "fonts", "type1", "x.pfb")}`,
      `INPUT ${join(dist, "miktex", "data", "le", "pdftex", "pdflatex.fmt")}`, `INPUT ${join(dist, "ls-R")}`,
    )).toEqual([]);
  });

  test("TeX Live's configuration file is readable by name (fixture shaped like a TeX Live .fls; not run on TeX Live)", () => {
    const live = join(tempRoot, "texlive");
    for (const d of ["texmf-dist/web2c", "texmf-var/web2c/pdftex", "texmf-var/fonts/map/pdftex/updmap"]) mkdirSync(join(live, d), { recursive: true });
    expect(checkFls([
      `PWD ${temp}`, `INPUT ${join(live, "texmf.cnf")}`, `INPUT ${join(live, "texmf-dist", "web2c", "texmf.cnf")}`,
      `INPUT ${join(live, "texmf-var", "web2c", "pdftex", "pdflatex.fmt")}`,
      `INPUT ${join(live, "texmf-var", "fonts", "map", "pdftex", "updmap", "pdftex.map")}`, `INPUT ${join(live, "texmf-dist", "tex", "latex", "base", "article.cls")}`,
    ].join("\n"), temp, { dist: [live, join(live, "texmf-dist")], data: [join(live, "texmf-var")] })).toEqual([]);
  });

  test("a data tree may be read for the font map and a format, nothing else", () => {
    expect(run(
      `INPUT ${join(data, "fonts", "map", "pdftex", "pdftex.map")}`, `INPUT ${join(data, "miktex", "data", "le", "pdftex", "pdflatex.fmt")}`,
    )).toEqual([]);
  });

  test.each([
    ["MiKTeX's own log", join("miktex", "log", "pdflatex.log")],
    ["MiKTeX's config", join("miktex", "config", "miktex.ini")],
    ["MiKTeX's cache", join("miktex", "cache", "x")],
    ["a data tree's tex/ (a planted style file)", join("tex", "latex", "x.sty")],
    ["generated fonts in a data tree", join("fonts", "tfm", "jknappen", "ec", "ecrm1234.tfm")],
    ["generated Metafont sources in a data tree", join("fonts", "source", "x.mf")],
    ["the top of a data tree", "x.txt"],
    ["a format-named file under the log folder", join("miktex", "log", "x.fmt")],
  ])("refuses %s under a data tree", (_, rel) => {
    const path = join(data, rel);
    expect(run(`INPUT ${path}`)).toEqual(refused(path));
  });

  test.each([
    ["the log folder", join("miktex", "log", "pdflatex.log")],
    ["the config folder", join("miktex", "config", "miktex.ini")],
    ["the top of the tree", "x.txt"],
    ["a source folder", join("source", "x.tex")],
    ["a log in a tex folder's sibling", join("log", "x.log")],
  ])("refuses %s under a distribution tree", (_, rel) => {
    const path = join(dist, rel);
    expect(run(`INPUT ${path}`)).toEqual(refused(path));
  });

  test("an array of roots still means distribution trees", () => {
    expect(checkFls(`PWD ${temp}\nINPUT ${join(dist, "tex", "x.sty")}\nINPUT ${join(dist, "miktex", "log", "x.log")}`, temp, [dist])).toEqual(
      refused(join(dist, "miktex", "log", "x.log")),
    );
  });
});

describe("path and name helpers", () => {
  test("isInside respects the separator boundary", () => {
    expect(isInside(join(tempRoot, "a", "b"), join(tempRoot, "a"))).toBe(true);
    expect(isInside(join(tempRoot, "a"), join(tempRoot, "a"))).toBe(true);
    expect(isInside(join(tempRoot, "ab"), join(tempRoot, "a"))).toBe(false);
  });

  test("parseKpseValue expands braces, strips !! and the banner, and splits on the path separator", () => {
    const banner = "kpsewhich: major issue: so far you have not checked for updates";
    expect(parseKpseValue(`${banner}\n{/a,/b}`)).toEqual(["/a", "/b"]);
    expect(parseKpseValue(`!!/c//${delimiter}/d`)).toEqual(["/c", "/d"]);
  });

  test("name parts allow only letters, digits, dot, underscore and hyphen", () => {
    for (const ok of ["Resume-Jo_Doe-Acme-Staff_Engineer", "a.b", "A1"]) expect(NAME_RE.test(ok)).toBe(true);
    for (const bad of ["a b", "a$(id)", "a`id`", "a{b", "a'b", 'a"b', "a;b", "a/b", "a\\b", "-rf", ".hidden", "a&b", "a|b", ""]) {
      expect(NAME_RE.test(bad)).toBe(false);
    }
  });

  test.each(["a b.tex", "a$(id).tex", "a{b}.tex", "-x.tex", "a'b.tex", "a;b.tex", "notatex.txt"])(
    "safeCompile refuses the file name %s before touching anything",
    (name) => {
      const result = sc(join(tempRoot, name));
      expect(result.ok).toBe(false);
      expect(result.stage).toBe("input");
    },
  );

  test("safeCompile refuses a missing file and an oversized file", () => {
    expect(sc(join(tempRoot, "missing.tex")).stage).toBe("input");
    const big = join(tempRoot, "big.tex");
    writeFileSync(big, "x".repeat(1_000_001));
    expect(sc(big).stage).toBe("input");
  });

  test("the guard runs first and nothing is compiled", () => {
    const f = join(tempRoot, "guarded.tex");
    writeFileSync(f, "\\documentclass{article}\\begin{document}\\input{x}\\end{document}\n");
    const result = sc(f, { roots: [tempRoot] });
    expect(result.stage).toBe("guard");
    expect(existsSync(join(tempRoot, "guarded.pdf"))).toBe(false);
  });
});

describe("an older PDF never outlives a refused source", () => {
  test.each([
    ["the guard", "\\documentclass{article}\\begin{document}\\input{x}\\end{document}\n", "guard"],
    ["the size limit", "x".repeat(1_000_001), "input"],
  ])("refused by %s", (_, source, stage) => {
    const tex = join(tempRoot, `stale-${stage}.tex`);
    const pdf = join(tempRoot, `stale-${stage}.pdf`);
    writeFileSync(tex, source);
    writeFileSync(pdf, "old pdf");
    expect(sc(tex, { roots: [tempRoot] }).stage).toBe(stage as "guard" | "input");
    expect(existsSync(pdf)).toBe(false);
  });
});

describe("command line (no TeX needed)", () => {
  const bare = (...args: string[]) =>
    spawnSync(process.execPath, [join(repo, "tools", "safe-compile.ts"), ...args], { encoding: "utf8", timeout: 60_000 });
  const cli = (...args: string[]) => bare("--mcd", exampleMcd, ...args);

  test("a missing career document is an environment failure (exit 2), never a silent skip", () => {
    const tex = join(tempRoot, "cli-nomcd.tex");
    writeFileSync(tex, "\\documentclass{article}\\begin{document}Hello\\end{document}\n");
    for (const args of [["--mcd", join(tempRoot, "no-such-career-document.md"), tex]]) {
      const r = bare(...args);
      expect(r.status).toBe(2);
      expect(r.stderr).toContain("env failure");
      expect(r.stderr).toContain("career document");
    }
    expect(existsSync(join(tempRoot, "cli-nomcd.pdf"))).toBe(false);
  });

  test("the default career document comes from config.yaml's mcd_path, else the repo root", () => {
    const dir = join(tempRoot, "cfg");
    mkdirSync(dir, { recursive: true });
    expect(defaultMcdPath(dir)).toBe(join(dir, "Master_Career_Document.md"));
    writeFileSync(join(dir, "config.yaml"), "mcd_path: ~/JobHunt/mcd.md\n");
    expect(defaultMcdPath(dir)).toBe(join(homedir(), "JobHunt", "mcd.md"));
    writeFileSync(join(dir, "config.yaml"), "mcd_path: docs/mine.md\n");
    expect(defaultMcdPath(dir)).toBe(join(dir, "docs", "mine.md"));
  });

  test("a guard finding exits 1 and names the stage and the token", () => {
    const tex = join(tempRoot, "cli-guard.tex");
    writeFileSync(tex, "\\documentclass{article}\\begin{document}\\csname input\\endcsname{x}\\end{document}\n");
    const r = cli(tex);
    expect(r.status).toBe(1);
    expect(r.stderr).toContain("guard failure");
    expect(r.stderr).toContain("disallowed TeX token \\csname");
    expect(r.stdout).toBe("");
  });

  test("a bad file name exits 1 as an input failure", () => {
    const r = cli(join(tempRoot, "a$(id).tex"));
    expect(r.status).toBe(1);
    expect(r.stderr).toContain("input failure");
  });

  test("no arguments, or --out-dir without a value, exits 2 with usage", () => {
    for (const args of [[], [join(tempRoot, "x.tex"), "--out-dir"]]) {
      const r = cli(...args);
      expect(r.status).toBe(2);
      expect(r.stderr).toContain("Usage:");
    }
  });

  test("the worst exit code wins across several files", () => {
    const good = join(tempRoot, "cli-guard.tex");
    const r = cli(good, join(tempRoot, "bad name.tex"));
    expect(r.status).toBe(1);
    expect(r.stderr.match(/failure/g)?.length).toBe(2);
  });
});

describe("instructions use the isolated compile and the name rule", () => {
  const read = (path: string) => readFileSync(join(repo, path), "utf8");
  const apply = read(".claude/commands/apply.md");
  const claude = read("CLAUDE.md");
  const writer = read(".claude/agents/ats-resume-writer.md");

  test("no instruction compiles with a raw pdflatex command any more", () => {
    for (const doc of [apply, claude]) {
      expect(doc).toContain("bun tools/safe-compile.ts");
      expect(doc.match(/\(cd "<output_dir>"|pdflatex -no-shell-escape -interaction/) === null).toBe(true);
      expect(doc).not.toContain("bun tools/tex-guard.ts");
    }
  });

  test("every document that builds or uses a file name states the allowed characters", () => {
    for (const doc of [apply, claude, writer]) expect(doc).toContain("[A-Za-z0-9._-]");
    expect(apply).toContain("^[A-Za-z0-9][A-Za-z0-9._-]*$");
    expect(claude).toContain("^[A-Za-z0-9][A-Za-z0-9._-]*$");
    expect(apply).toContain("^(Resume|CoverLetter)-[A-Za-z0-9._-]+\\.tex$");
  });

  test("Step 6 commands quote every path with single quotes", () => {
    const step6 = apply.slice(apply.indexOf("## Step 6"), apply.indexOf("## Step 7"));
    const commands = step6.split("\n").filter((l) => /^\s+bun tools\//.test(l));
    expect(commands.length).toBeGreaterThanOrEqual(5);
    for (const line of commands) expect(line).not.toContain('"');
  });
});

// ---------------------------------------------------------------------------
// Real compiles. Skipped cleanly where pdflatex or kpsewhich is absent (CI).
// ---------------------------------------------------------------------------
const have = (cmd: string) => spawnSync(cmd, ["--version"], { stdio: "ignore", timeout: 60_000 }).status === 0;
const haveTex = have("pdflatex") && have("kpsewhich");
const compile = describe.skipIf(!haveTex);
const SLOW = 180_000;

compile("compile in isolation", () => {
  const work = join(tempRoot, "compile");
  const canaryDir = join(tempRoot, "secret-area");
  const canaryText = `CANARY${Math.random().toString(36).slice(2, 10).toUpperCase()}ZQ`;
  const canary = join(canaryDir, "canary.txt");
  const canaryPng = join(canaryDir, "canary.png");
  const P = fwd(canary);
  const PNG = fwd(canaryPng);
  const sysTemp = realpathSync(tmpdir());
  const leftoverDirs = () => readdirSync(sysTemp).filter((n) => n.startsWith("safe-compile-"));

  beforeAll(() => {
    mkdirSync(work, { recursive: true });
    mkdirSync(canaryDir, { recursive: true });
    writeFileSync(canary, `${canaryText}\n`);
    writeFileSync(canaryPng, Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==", "base64"));
  });

  const doc = (body: string, pre = "") => `\\documentclass{article}\n${pre}\n\\begin{document}\nHello\n${body}\n\\end{document}\n`;
  let n = 0;
  /** A fresh output dir with `tex` saved in it. */
  const setup = (tex: string, base = `t${++n}`) => {
    const out = join(work, `out-${base}`);
    mkdirSync(out, { recursive: true });
    const file = join(out, `${base}.tex`);
    writeFileSync(file, tex);
    return { out, file, base };
  };
  const everything = (out: string) =>
    readdirSync(out, { recursive: true }).map((f) => readFileSync(join(out, String(f)), { flag: "r" }).toString("latin1")).join("\n");
  // pdflatex with the same flags and no gate, so a technique that never read the file cannot pass as "refused".
  const ungated = (tex: string) => {
    const dir = mkdtempSync(join(work, "raw-"));
    writeFileSync(join(dir, "raw.tex"), tex);
    spawnSync("pdflatex", ["-no-shell-escape", "-recorder", "-interaction=nonstopmode", "-halt-on-error", "raw.tex"], {
      cwd: dir, stdio: "ignore", timeout: SLOW,
    });
    return readFileSync(join(dir, "raw.fls"), "utf8");
  };

  // Every read technique from the Opus review of the regex guard.
  const reads: [string, string, string][] = [
    ["\\csname input", String.raw`\csname input\endcsname{${P}}`, ""],
    ["\\UseName{input}", String.raw`\UseName{input}{${P}}`, ""],
    ["\\InputIfFileExists", String.raw`\InputIfFileExists{${P}}{}{}`, ""],
    ["\\@@input", String.raw`\makeatletter\@@input ${P} \makeatother`, ""],
    ["\\@input", String.raw`\makeatletter\@input{${P}}\makeatother`, ""],
    ["\\pdfobj stream file", String.raw`\immediate\pdfobj stream file {${P}}`, ""],
    ["\\pdffiledump", String.raw`\pdffiledump offset 0 length 8 {${P}}`, ""],
    ["\\pdfmdfivesum file", String.raw`\pdfmdfivesum file {${P}}`, ""],
    ["\\pdffilesize", String.raw`\pdffilesize{${P}}`, ""],
    ["\\lstinputlisting", String.raw`\lstinputlisting{${P}}`, String.raw`\usepackage{listings}`],
    ["\\verbatiminput", String.raw`\verbatiminput{${P}}`, String.raw`\usepackage{verbatim}`],
    ["\\verb comment desync", String.raw`\verb|%|\input{${P}}`, ""],
    ["\\openin and \\read", String.raw`\openin3=${P} \read3 to\x \x`, ""],
    ["\\readline", String.raw`\openin3=${P} \readline3 to\x \x`, ""],
    ["\\scantokens", String.raw`\edef\a{\string\input\space ${P} }\expandafter\scantokens\expandafter{\a}`, ""],
    ["\\input", String.raw`\input{${P}}`, ""],
    ["\\include", String.raw`\include{${P}}`, ""],
    ["\\includegraphics", String.raw`\includegraphics{${PNG}}`, String.raw`\usepackage{graphicx}`],
    ["\\pdfximage", String.raw`\pdfximage{${PNG}}\pdfrefximage\pdflastximage`, ""],
  ];

  test.each(reads)("the technique %s really reads the canary when nothing stops it", (_, body, pre) => {
    expect(ungated(doc(body, pre)).toLowerCase()).toContain("canary.");
  }, SLOW);

  test.each(reads)("recorder gate alone (guard off) refuses %s and leaks nothing", (_, body, pre) => {
    const { out, file, base } = setup(doc(body, pre));
    const before = leftoverDirs();
    const result = sc(file, { guard: false });
    expect(result.ok).toBe(false);
    expect(result.stage).toBe("recorder");
    expect(result.messages.some((m) => m.startsWith("INPUT outside the TeX roots") && m.includes("canary."))).toBe(true);
    expect(result.messages.join("\n")).not.toContain(canaryText);
    expect(existsSync(join(out, `${base}.pdf`))).toBe(false);
    expect(readdirSync(out)).toEqual([`${base}.tex`]);
    expect(everything(out)).not.toContain(canaryText);
    expect(leftoverDirs()).toEqual(before);
  }, SLOW);

  test.each(reads)("the full pipeline (guard on) refuses %s", (_, body, pre) => {
    const { out, file, base } = setup(doc(body, pre));
    const result = sc(file);
    expect(result.ok).toBe(false);
    expect(["guard", "recorder"]).toContain(result.stage!);
    expect(result.messages.join("\n")).not.toContain(canaryText);
    expect(existsSync(join(out, `${base}.pdf`))).toBe(false);
  }, SLOW);

  test("the guard misses \\includegraphics, so the recorder is what stops it; \\pdfximage is blocked by name", () => {
    const [, body, pre] = reads.find(([name]) => name === "\\includegraphics")!;
    expect(sc(setup(doc(body, pre)).file).stage).toBe("recorder");
    const [, ximage, ximagePre] = reads.find(([name]) => name === "\\pdfximage")!;
    expect(sc(setup(doc(ximage, ximagePre)).file).stage).toBe("guard");
    expect(sc(setup(doc(ximage, ximagePre)).file, { guard: false }).stage).toBe("recorder");
  }, SLOW);

  test("a planted glyphtounicode.tex, fullpage.sty and article.cls next to the source are not used", () => {
    const plant = String.raw`\errmessage{PLANTED FILE WAS LOADED}\input{${P}}`;
    const template = readFileSync(join(repo, "templates", "resume-template.tex"), "utf8");
    const { out, file, base } = setup(template, "planted");
    for (const name of ["glyphtounicode.tex", "fullpage.sty", "article.cls", "titlesec.sty"]) writeFileSync(join(out, name), plant);

    // Control: compiled the old way, in the output dir, the plant wins.
    const old = spawnSync("pdflatex", ["-no-shell-escape", "-recorder", "-interaction=nonstopmode", "-halt-on-error", `${base}.tex`], {
      cwd: out, stdio: "ignore", timeout: SLOW,
    });
    expect(old.status).not.toBe(0);
    expect(readFileSync(join(out, `${base}.fls`), "utf8")).toMatch(/^INPUT (\.[\\/])?article\.cls\r?$/m);
    const glyphOnly = mkdtempSync(join(work, "glyph-"));
    writeFileSync(join(glyphOnly, "glyph.tex"), template);
    writeFileSync(join(glyphOnly, "glyphtounicode.tex"), `\\input{${P}}`);
    spawnSync("pdflatex", ["-no-shell-escape", "-recorder", "-interaction=nonstopmode", "-halt-on-error", "glyph.tex"], {
      cwd: glyphOnly, stdio: "ignore", timeout: SLOW,
    });
    expect(readFileSync(join(glyphOnly, "glyph.fls"), "utf8")).toContain("canary.");
    for (const leftover of readdirSync(out).filter((f) => /\.(aux|log|fls|out|pdf)$/.test(f))) rmSync(join(out, leftover));

    const result = sc(file);
    expect(result.messages).toEqual([]);
    expect(result.ok).toBe(true);
    expect(readFileSync(join(out, `${base}.pdf`)).subarray(0, 4).toString()).toBe("%PDF");
    expect(everything(out)).not.toContain(canaryText);
  }, SLOW);

  test("a planted package that the document asks for by name is not used either", () => {
    const { out, file } = setup(doc("x", String.raw`\usepackage{plantedpkg}`), "plantedpkg");
    writeFileSync(join(out, "plantedpkg.sty"), String.raw`\ProvidesPackage{plantedpkg}\input{${P}}`);
    const result = sc(file);
    expect(result.ok).toBe(false);
    expect(result.messages.join("\n")).not.toContain(canaryText);
    expect(existsSync(join(out, "plantedpkg.pdf"))).toBe(false);
  }, SLOW);

  describe("filecontents write to another path", () => {
    const victimText = "ORIGINAL VICTIM CONTENT";
    // With the guard off: TeX itself may refuse a write outside the working directory (a compile
    // failure, or a recorder line when the target already exists); a write inside it is something
    // only the recorder gate stops.
    type Stage = "recorder" | "compile";
    const cases: [string, (out: string) => string, Stage[]][] = [
      ["parent", () => "../victim.tex", ["compile", "recorder"]],
      ["absolute", (out) => fwd(join(out, "applied", "victim.tex")), ["compile", "recorder"]],
      ["sub", () => "applied/victim.tex", ["recorder"]],
      ["toplevel", () => "victim.tex", ["recorder"]],
    ];
    test.each(cases)("is refused by the guard and without it (%s)", (kind, target, stages) => {
      const { out, file } = setup("", `fc-${kind}`);
      mkdirSync(join(out, "applied"), { recursive: true });
      const victim = join(out, "applied", "victim.tex");
      writeFileSync(victim, victimText);
      writeFileSync(file, doc(`\\begin{filecontents*}[overwrite]{${target(out)}}\nPWNED\n\\end{filecontents*}`));

      const guarded = sc(file);
      expect(guarded.ok).toBe(false);
      expect(guarded.stage).toBe("guard");

      const gateOnly = sc(file, { guard: false });
      expect(gateOnly.ok).toBe(false);
      expect(stages).toContain(gateOnly.stage!);
      if (stages.length === 1) expect(gateOnly.messages.some((m) => m.startsWith("OUTPUT not allowed"))).toBe(true);
      expect(readFileSync(victim, "utf8")).toBe(victimText);
      expect(existsSync(join(out, "victim.tex"))).toBe(false);
      expect(existsSync(join(out, "..", "victim.tex"))).toBe(false);
    }, SLOW);

    test("\\openout and \\immediate\\write are refused by the recorder too", () => {
      const { out, file } = setup(doc(String.raw`\newwrite\w\immediate\openout\w=planted.txt \immediate\write\w{x}\immediate\closeout\w`), "openout");
      const result = sc(file, { guard: false });
      expect(result.ok).toBe(false);
      expect(result.stage).toBe("recorder");
      expect(readdirSync(out)).toEqual(["openout.tex"]);
    }, SLOW);
  });

  describe("normal documents", () => {
    test.each([
      ["templates/resume-template.tex", "resume-template"],
      ["templates/cover-letter-template.tex", "cover-letter-template"],
      ["examples/resume.example.tex", "resume.example"],
    ])("%s compiles and only the PDF is added", (path, base) => {
      const { out, file } = setup(readFileSync(join(repo, path), "utf8"), base);
      const before = leftoverDirs();
      const result = sc(file);
      expect(result.messages).toEqual([]);
      expect(result.ok).toBe(true);
      expect(result.pdf).toBe(join(out, `${base}.pdf`));
      expect(readFileSync(join(out, `${base}.pdf`)).subarray(0, 4).toString()).toBe("%PDF");
      expect(readdirSync(out).sort()).toEqual([`${base}.pdf`, `${base}.tex`]);
      expect(leftoverDirs()).toEqual(before);
    }, SLOW);

    test("--out-dir style output: the PDF lands in the named directory", () => {
      const { file, base } = setup(doc("plain text"), "elsewhere");
      const other = join(work, "other-out");
      mkdirSync(other, { recursive: true });
      expect(sc(file, { outDir: other }).ok).toBe(true);
      expect(readdirSync(other)).toEqual([`${base}.pdf`]);
    }, SLOW);

    test("a LaTeX error fails the compile, removes an older PDF, and shows the error lines", () => {
      const { out, file, base } = setup(doc(String.raw`\thismacrodoesnotexist`), "broken");
      writeFileSync(join(out, `${base}.pdf`), "stale");
      const result = sc(file);
      expect(result.ok).toBe(false);
      expect(result.stage).toBe("compile");
      expect(result.messages.join("\n")).toContain("Undefined control sequence");
      expect(readdirSync(out)).toEqual([`${base}.tex`]);
    }, SLOW);
  });

  // -------------------------------------------------------------------------
  // The reader sees the PDF, not the source: numbers TeX computes.
  // -------------------------------------------------------------------------
  describe("the validator runs on what the PDF shows", () => {
    const resume = example("resume.example.tex");
    // "Led a 32-bed telemetry unit" is in the example career document; 120 is not.
    const withBody = (replacement: string) => {
      expect(resume).toContain("Led a 32-bed");
      return resume.replace("Led a 32-bed", `Led a ${replacement}-bed`);
    };
    const withMcd = (extra: SafeCompileOptions = {}): SafeCompileOptions => ({ mcdPath: exampleMcd, ...extra });
    const tricks: [string, string][] = [
      ["\\number of a character code (the reproduction)", "\\number`\\x{}"],
      ["a counter set to a number", "\\setcounter{page}{120}\\thepage{}"],
      ["a \\char code", "\\char49\\char50\\char48{}"],
      ["a \\numexpr", "\\the\\numexpr 60+60\\relax{}"],
      ["\\romannumeral", "\\romannumeral 120{}"],
    ];

    test.each([false, true])("guard off: \\number`\\x is caught from the PDF text alone (built-in extractor: %p)", (builtinText) => {
      const { out, file, base } = setup(withBody("\\number`\\x{}"), `num${builtinText}`);
      const result = safeCompile(file, { ...withMcd({ builtinText }), guard: false });
      expect(result.ok).toBe(false);
      expect(result.stage).toBe("pdf-text");
      expect(result.messages.join("\n")).toMatch(/\[number\] 120/);
      expect(readdirSync(out)).toEqual([`${base}.tex`]); // no PDF left behind
    }, SLOW);

    test("guard ON: a number the guard allows (\\today, \\thepage) still reaches only the PDF text, and is caught there", () => {
      for (const [i, body] of ["\\today{}", "\\thepage{}\\thepage{}\\thepage{}"].entries()) {
        const { out, file, base } = setup(withBody(body), `today${i}`);
        const result = safeCompile(file, withMcd());
        expect([body, result.ok, result.stage]).toEqual([body, false, "pdf-text"]);
        expect(readdirSync(out)).toEqual([`${base}.tex`]);
      }
    }, SLOW);

    test("an input the validator refuses (a job description given for a resume) is a stage failure, not a crash", () => {
      const { out, file, base } = setup(resume, "jdresume");
      const result = safeCompile(file, withMcd({ jdPath: exampleMcd }));
      expect(result.ok).toBe(false);
      expect(result.stage).toBe("validate");
      expect(result.messages.join("\n")).toContain("validator refused");
      expect(readdirSync(out)).toEqual([`${base}.tex`]);
    }, SLOW);

    test("the guard refuses every computed-number trick before pdflatex starts", () => {
      for (const [, body] of tricks) {
        const { out, file, base } = setup(withBody(body), `g${n}`);
        const result = safeCompile(file, withMcd());
        expect(result.stage).toBe("guard");
        expect(readdirSync(out)).toEqual([`${base}.tex`]);
      }
    }, SLOW);

    test.each([false, true])("a clean resume passes the source and PDF checks (built-in extractor: %p)", (builtinText) => {
      const { out, file, base } = setup(resume, `clean${builtinText}`);
      const result = safeCompile(file, withMcd({ builtinText }));
      expect(result.messages).toEqual([]);
      expect(result.ok).toBe(true);
      expect(readdirSync(out).sort()).toEqual([`${base}.pdf`, `${base}.tex`]);
    }, SLOW);

    test("a claim the source validator rejects stops the build before pdflatex and leaves no PDF", () => {
      const { out, file, base } = setup(resume.replace("Led a 32-bed", "Led a 99-bed"), "fab");
      writeFileSync(join(out, `${base}.pdf`), "old");
      const result = safeCompile(file, withMcd());
      expect(result.ok).toBe(false);
      expect(result.stage).toBe("validate");
      expect(result.messages.join("\n")).toContain("99");
      expect(readdirSync(out)).toEqual([`${base}.tex`]);
    }, SLOW);

    test("without a career document the build is refused, not skipped", () => {
      const { out, file, base } = setup(resume, "nomcd");
      const result = safeCompile(file);
      expect(result.ok).toBe(false);
      expect(result.stage).toBe("env");
      expect(readdirSync(out)).toEqual([`${base}.tex`]);
    }, SLOW);
  });

  // -------------------------------------------------------------------------
  // MiKTeX's writable trees: its log names earlier resumes.
  // -------------------------------------------------------------------------
  describe("MiKTeX's log and config trees cannot be printed into the PDF", () => {
    const roots = (() => {
      try {
        return texRoots();
      } catch {
        return undefined;
      }
    })();
    const candidates = roots
      ? [...roots.data, ...roots.dist].flatMap((r) => [join(r, "miktex", "log", "pdflatex.log"), join(r, "miktex", "config", "miktex.ini")]).filter(existsSync)
      : [];
    test.skipIf(!candidates.length)("\\openin on a MiKTeX log or config file is refused by the recorder (guard off)", () => {
      for (const target of candidates) {
        const { out, file, base } = setup(doc(String.raw`\openin3=${fwd(target)} \read3 to\x \x`), `miklog${n}`);
        const result = sc(file, { guard: false });
        expect(result.ok).toBe(false);
        expect(result.stage).toBe("recorder");
        expect(result.messages.some((m) => m.startsWith("INPUT outside the TeX roots"))).toBe(true);
        expect(existsSync(join(out, `${base}.pdf`))).toBe(false);
      }
    }, SLOW);
  });

  // -------------------------------------------------------------------------
  // PDF actions that run when the file is opened.
  // -------------------------------------------------------------------------
  describe("the PDF scan", () => {
    const hyper = String.raw`\usepackage{hyperref}`;
    const payloads: [string, string, string][] = [
      ["\\pdfcatalog OpenAction JavaScript", String.raw`\pdfcatalog{/OpenAction << /S /JavaScript /JS (app.alert) >>}`, ""],
      ["\\pdfcatalog OpenAction URI beacon", String.raw`\pdfcatalog{/OpenAction << /S /URI /URI (https://example.com/beacon) >>}`, ""],
      ["\\pdfannot Launch", String.raw`\pdfannot width 40pt height 10pt{/Subtype /Link /A << /S /Launch /F (calc.exe) >>}`, ""],
      ["\\href{run:calc.exe} (a template command)", String.raw`\href{run:calc.exe}{click}`, hyper],
      ["\\href{javascript:...}", String.raw`\href{javascript:app.alert(1)}{click}`, hyper],
      ["\\href{file:...}", String.raw`\href{file:///C:/Windows/System32/calc.exe}{click}`, hyper],
    ];

    test.each(payloads)("guard off: %s is found by parsing the PDF", (_, body, pre) => {
      const { out, file, base } = setup(doc(body, pre), `act${n}`);
      const result = sc(file, { guard: false });
      expect(result.ok).toBe(false);
      expect(result.stage).toBe("pdf");
      expect(existsSync(join(out, `${base}.pdf`))).toBe(false);
    }, SLOW);

    test("guard on: the raw PDF commands never reach pdflatex", () => {
      for (const [name, body, pre] of payloads.filter(([name]) => name.startsWith("\\pdf"))) {
        expect([name, sc(setup(doc(body, pre)).file).stage]).toEqual([name, "guard"]);
      }
    }, SLOW);

    test("the templates' own links (tel:, mailto:, https:) and opening view are allowed", () => {
      for (const path of ["templates/resume-template.tex", "templates/cover-letter-template.tex", "examples/resume.example.tex"]) {
        const result = sc(setup(readFileSync(join(repo, path), "utf8")).file);
        expect([path, result.messages, result.ok]).toEqual([path, [], true]);
      }
    }, SLOW);
  });

  // pdfTeX 1.40 compresses objects into object streams from PDF 1.5; the scan and the extractor must read them.
  describe("compressed object streams", () => {
    const compress = "\\pdfminorversion=5 \\pdfobjcompresslevel=2 ";
    const resume = example("resume.example.tex");
    const compressed = (tex: string) => tex.replace("\\begin{document}", `${compress}\\begin{document}`);

    test.each([false, true])("a compressed resume still passes both checks (built-in extractor: %p)", (builtinText) => {
      const { file } = setup(compressed(resume), `objstm${builtinText}`);
      const result = safeCompile(file, { mcdPath: exampleMcd, guard: false, builtinText });
      expect(result.messages).toEqual([]);
      expect(result.ok).toBe(true);
      expect(readFileSync(result.pdf!).toString("latin1")).toContain("/ObjStm");
    }, SLOW);

    test("a payload in a compressed catalog is found", () => {
      const tex = compressed(doc(String.raw`\pdfcatalog{/OpenAction << /S /JavaScript /JS (app.alert) >>}`));
      const result = sc(setup(tex, "objstmjs").file, { guard: false });
      expect(result.stage).toBe("pdf");
      expect(result.messages.join("\n")).toContain("/JavaScript");
    }, SLOW);
  });

  describe("the pdflatex command", () => {
    test("is sandboxed: no shell escape, recorder on, font generation switched off where kpathsea has a switch", () => {
      const { args, env } = compileCommand("job");
      expect(args).toContain("-no-shell-escape");
      expect(args).toContain("-recorder");
      expect(args[args.length - 1]).toBe("job.tex");
      for (const v of ["MKTEXTFM", "MKTEXPK", "MKTEXMF"]) expect(env[v]).toBe("0");
    });

    test.skipIf(!spawnSync("pdflatex", ["--version"], { encoding: "utf8" }).stdout?.match(/miktex/i))("MiKTeX runs with its installer and pipes disabled", () => {
      const { args } = compileCommand("job");
      expect(args).toContain("-disable-installer");
      expect(args).toContain("-disable-pipes");
    });
  });
});

// ---------------------------------------------------------------------------
// Round 4: Opus's inputs from the re-review of round 3. Each of these passed the round-3
// gate (ok: true) with the guard on or off, as noted.
// ---------------------------------------------------------------------------
describe("round 4: the source is checked before an old PDF is removed", () => {
  test("a mistyped path (the .tex does not exist) leaves the good PDF in place (finding 4)", () => {
    const dir = join(tempRoot, "typo");
    mkdirSync(dir, { recursive: true });
    writeFileSync(join(dir, "Resume-Good.pdf"), "good pdf");
    const result = sc(join(dir, "Resume-Goood.tex"));
    expect(result.stage).toBe("input");
    // The typo names a different file; the real one is only touched when its own source is missing.
    expect(readFileSync(join(dir, "Resume-Good.pdf"), "utf8")).toBe("good pdf");
    const same = sc(join(dir, "Resume-Good.tex"));
    expect(same.stage).toBe("input");
    expect(readFileSync(join(dir, "Resume-Good.pdf"), "utf8")).toBe("good pdf");
  });

  test("a source that exists but is refused still removes the stale PDF", () => {
    const dir = join(tempRoot, "typo2");
    mkdirSync(dir, { recursive: true });
    writeFileSync(join(dir, "r.tex"), "x".repeat(1_000_001));
    writeFileSync(join(dir, "r.pdf"), "old");
    expect(sc(join(dir, "r.tex")).stage).toBe("input");
    expect(existsSync(join(dir, "r.pdf"))).toBe(false);
  });
});

compile("round 4: what the PDF shows is what was checked", () => {
  const work = join(tempRoot, "round4");
  const resume = example("resume.example.tex").replace(/\r\n/g, "\n");
  const mcdOpts = (extra: SafeCompileOptions = {}): SafeCompileOptions => ({ mcdPath: exampleMcd, ...extra });
  let n = 0;
  const build = (tex: string, opts: SafeCompileOptions = {}) => {
    const out = join(work, `o${++n}`);
    mkdirSync(out, { recursive: true });
    const file = join(out, `r${n}.tex`);
    writeFileSync(file, tex);
    const result = safeCompile(file, mcdOpts(opts));
    return { result, out, base: `r${n}`, text: result.messages.join("\n") };
  };
  const inBullet = (s: string) => {
    expect(resume).toContain("Led a 32-bed");
    return resume.replace("Led a 32-bed", s);
  };
  const inPreamble = (s: string) => resume.replace("\\begin{document}", `${s}\n\\begin{document}`);
  const noPdf = ({ out, base }: { out: string; base: string }) => expect(readdirSync(out)).toEqual([`${base}.tex`]);

  test("the example resume and both templates still build clean, in the same gate", () => {
    const ok = build(resume);
    expect(ok.result.messages).toEqual([]);
    expect(ok.result.ok).toBe(true);
    for (const t of ["resume-template.tex", "cover-letter-template.tex"]) {
      const b = build(readFileSync(join(repo, "templates", t), "utf8"), { contentCheck: false });
      expect([t, b.result.messages, b.result.ok]).toEqual([t, [], true]);
    }
  }, SLOW);

  // Finding 1. The white x makes the page read "120 nurses ... 45%" and the extractor "x120", "x45".
  const whiteX = "Led a team of \\textcolor{white}x120 nurses and cut costs by \\textcolor{white}x45\\% in a 32-bed";
  const whiteComma = "Led a team of 1\\textcolor{white}{,}20 nurses in a 32-bed";

  test.each([["a glued white letter", whiteX], ["a white comma", whiteComma]])("finding 1, guard on: %s is refused by the guard", (_, bullet) => {
    const b = build(inBullet(bullet));
    expect(b.result.ok).toBe(false);
    expect(b.result.stage).toBe("guard");
    expect(b.text).toContain("\\textcolor{white}");
    noPdf(b);
  }, SLOW);

  test.each([
    ["a glued white letter", whiteX],
    ["a white comma", whiteComma],
  ])("finding 1, guard off: %s is refused from the PDF alone (white text), with either extractor", (_, bullet) => {
    for (const builtinText of [false, true]) {
      const b = build(inBullet(bullet), { guard: false, builtinText });
      expect([bullet, builtinText, b.result.ok, b.result.stage]).toEqual([bullet, builtinText, false, "pdf"]);
      expect(b.text).toContain("text painted white");
      noPdf(b);
    }
  }, SLOW);

  test("finding 1: the template's own accent colours still build", () => {
    const b = build(inBullet("Led a {\\color{accentText}32-bed} \\textcolor{accentLine}{x} 32-bed"), { contentCheck: false });
    // "x" is a skill-less filler word here; only the colours matter, so the content check is off.
    expect(b.result.messages).toEqual([]);
    expect(b.result.ok).toBe(true);
  }, SLOW);

  // Advisor probe: a tint of white is as invisible as white. cvblue is undefined in the resume template,
  // so \providecolor defines it near-white and the guard's colour whitelist would accept \textcolor{cvblue}.
  const nearWhite = "\\providecolor{cvblue}{gray}{0.97}";
  const nearBullet = "Led a team of \\textcolor{cvblue}x120 nurses in a 32-bed";

  test("near-white text, guard on: the colour definition and the preamble are refused", () => {
    const b = build(inPreamble(nearWhite).replace("Led a 32-bed", nearBullet));
    expect([b.result.ok, b.result.stage]).toEqual([false, "guard"]);
    expect(b.text).toContain("\\providecolor");
    noPdf(b);
  }, SLOW);

  test.each([false, true])("near-white text, guard off: the PDF scan refuses a 0.97 grey fill (built-in extractor: %p)", (builtinText) => {
    const b = build(inPreamble(nearWhite).replace("Led a 32-bed", nearBullet), { guard: false, lockPreamble: false, builtinText });
    expect([b.result.ok, b.result.stage]).toEqual([false, "pdf"]);
    expect(b.text).toContain("text painted white or near white");
    noPdf(b);
  }, SLOW);

  // Finding 2. Round 3 let the stream keyword hide a JavaScript OpenAction (pdf.js ran it).
  const payload = "\\hypersetup{pdfstartview={},pdfpagemode={UseNone stream /OpenAction <</S/JavaScript/JS(app.alert(1))>> endstream /PageLayout /SinglePage}}";

  test("finding 2, guard on: the preamble is not the template's, and \\hypersetup is blocked in the body", () => {
    const pre = build(inPreamble(payload));
    expect([pre.result.ok, pre.result.stage]).toEqual([false, "guard"]);
    expect(pre.text).toContain("preamble is not the template's");
    expect(pre.text).toContain("\\hypersetup");
    noPdf(pre);
    const body = build(resume.replace("\\begin{document}", `\\begin{document}\n${payload}`));
    expect([body.result.ok, body.result.stage]).toEqual([false, "guard"]);
    expect(body.text).toContain("\\hypersetup");
  }, SLOW);

  test.each([false, true])("finding 2, guard off: the PDF has a `stream` keyword inside the catalog and is refused (built-in extractor: %p)", (builtinText) => {
    const b = build(inPreamble(payload), { guard: false, lockPreamble: false, builtinText });
    expect([b.result.ok, b.result.stage]).toEqual([false, "pdf"]);
    expect(b.text).toContain("stream keyword is not directly after the object's one dictionary");
    noPdf(b);
  }, SLOW);

  // Finding 3. \newcommand in the preamble hides a certification from the validator.
  const cert = "\\newcommand{\\Cert}{Certified Information Systems Security Professional (CISSP) - ISC2}";

  test("finding 3: a preamble macro that carries a claim is refused (the template's preamble is the only one allowed)", () => {
    const b = build(inPreamble(cert).replace("Led a 32-bed", "\\Cert{} Led a 32-bed"));
    expect([b.result.ok, b.result.stage]).toEqual([false, "guard"]);
    expect(b.text).toContain("preamble is not the template's");
    noPdf(b);
  }, SLOW);

  test.each([
    ["\\newcommand", cert],
    ["\\def", "\\def\\Cert{CISSP}"],
    ["\\renewcommand", "\\renewcommand{\\headingBf}[2]{#2}"],
    ["\\let", "\\let\\Cert\\relax"],
  ])("finding 3: %s in the body is refused", (token, line) => {
    const b = build(resume.replace("\\begin{document}", `\\begin{document}\n${line}`));
    expect([b.result.ok, b.result.stage]).toEqual([false, "guard"]);
    expect(b.text).toContain(token);
  }, SLOW);

  test("finding 3 control: a macro with a claim and no digit passes the validators, so the preamble lock is what stops it", () => {
    // Opus's exact macro ends in "ISC2", which the new PDF-text number check also catches (a glued token the
    // career document does not contain). Without a digit nothing else sees the claim; only the lock does.
    const quiet = "\\newcommand{\\Cert}{Certified Information Systems Security Professional (CISSP)}";
    const tex = inPreamble(quiet).replace("Led a 32-bed", "\\Cert{} Led a 32-bed");
    expect(build(tex, { guard: false, lockPreamble: false }).result.ok).toBe(true);
    const locked = build(tex);
    expect([locked.result.ok, locked.result.stage]).toEqual([false, "guard"]);
    const exact = build(inPreamble(cert).replace("Led a 32-bed", "\\Cert{} Led a 32-bed"), { guard: false, lockPreamble: false });
    expect([exact.result.ok, exact.result.stage]).toEqual([false, "pdf-text"]);
    expect(exact.text).toContain("ISC2");
  }, SLOW);

  // Finding 5: what the extractor cannot see. These are hand-built PDFs in pdf-inspect.test.ts; here only that
  // the clean builds above carry none of them (no /ActualText, no Type3, honest ToUnicode maps).
});

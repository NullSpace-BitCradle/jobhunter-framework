import { afterAll, beforeAll, describe, expect, test } from "bun:test";
import { spawnSync } from "node:child_process";
import {
  existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, realpathSync, rmSync, symlinkSync, writeFileSync,
} from "node:fs";
import { delimiter, join } from "node:path";
import { tmpdir } from "node:os";
import { NAME_RE, checkFls, isInside, parseKpseValue, safeCompile } from "./safe-compile";

const repo = join(import.meta.dir, "..");
const tempRoot = realpathSync(mkdtempSync(join(tmpdir(), "sc-test-")));
afterAll(() => rmSync(tempRoot, { recursive: true, force: true }));
const fwd = (p: string) => p.replaceAll("\\", "/");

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
    )).toEqual([]);
  });

  test.each([
    ["a sibling directory sharing the temp prefix", `INPUT ${join(sibling, "x")}`],
    ["a parent-relative path", "INPUT ../outside/canary.txt"],
    ["a dotted path that climbs out of the temp dir", `INPUT ${join(temp, "sub", "..", "..", "outside", "canary.txt")}`],
    ["a sibling of a TeX root sharing its prefix", `INPUT ${join(rootSibling, "x.sty")}`],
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
    expect(check(`INPUT ${join(root, "x.sty").toUpperCase()}`)).toEqual([]);
    expect(check(`INPUT \\\\?\\${join(root, "x.sty")}`)).toEqual([]);
    expect(check("INPUT sub\\x.tex")).toEqual([]);
    expect(check("INPUT ..\\outside\\canary.txt")).toHaveLength(1);
    expect(check("INPUT \\\\server\\share\\canary.txt")).toHaveLength(1);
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
      const result = safeCompile(join(tempRoot, name));
      expect(result.ok).toBe(false);
      expect(result.stage).toBe("input");
    },
  );

  test("safeCompile refuses a missing file and an oversized file", () => {
    expect(safeCompile(join(tempRoot, "missing.tex")).stage).toBe("input");
    const big = join(tempRoot, "big.tex");
    writeFileSync(big, "x".repeat(1_000_001));
    expect(safeCompile(big).stage).toBe("input");
  });

  test("the guard runs first and nothing is compiled", () => {
    const f = join(tempRoot, "guarded.tex");
    writeFileSync(f, "\\documentclass{article}\\begin{document}\\input{x}\\end{document}\n");
    const result = safeCompile(f, { roots: [tempRoot] });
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
    expect(safeCompile(tex, { roots: [tempRoot] }).stage).toBe(stage as "guard" | "input");
    expect(existsSync(pdf)).toBe(false);
  });
});

describe("command line (no TeX needed)", () => {
  const cli = (...args: string[]) =>
    spawnSync(process.execPath, [join(repo, "tools", "safe-compile.ts"), ...args], { encoding: "utf8", timeout: 60_000 });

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
    expect(commands.length).toBeGreaterThan(5);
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
    const result = safeCompile(file, { guard: false });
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
    const result = safeCompile(file);
    expect(result.ok).toBe(false);
    expect(["guard", "recorder"]).toContain(result.stage!);
    expect(result.messages.join("\n")).not.toContain(canaryText);
    expect(existsSync(join(out, `${base}.pdf`))).toBe(false);
  }, SLOW);

  test("the guard misses \\includegraphics and \\pdfximage, so the recorder is what stops them", () => {
    for (const [, body, pre] of reads.filter(([name]) => name === "\\includegraphics" || name === "\\pdfximage")) {
      expect(safeCompile(setup(doc(body, pre)).file).stage).toBe("recorder");
    }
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

    const result = safeCompile(file);
    expect(result.messages).toEqual([]);
    expect(result.ok).toBe(true);
    expect(readFileSync(join(out, `${base}.pdf`)).subarray(0, 4).toString()).toBe("%PDF");
    expect(everything(out)).not.toContain(canaryText);
  }, SLOW);

  test("a planted package that the document asks for by name is not used either", () => {
    const { out, file } = setup(doc("x", String.raw`\usepackage{plantedpkg}`), "plantedpkg");
    writeFileSync(join(out, "plantedpkg.sty"), String.raw`\ProvidesPackage{plantedpkg}\input{${P}}`);
    const result = safeCompile(file);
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

      const guarded = safeCompile(file);
      expect(guarded.ok).toBe(false);
      expect(guarded.stage).toBe("guard");

      const gateOnly = safeCompile(file, { guard: false });
      expect(gateOnly.ok).toBe(false);
      expect(stages).toContain(gateOnly.stage!);
      if (stages.length === 1) expect(gateOnly.messages.some((m) => m.startsWith("OUTPUT not allowed"))).toBe(true);
      expect(readFileSync(victim, "utf8")).toBe(victimText);
      expect(existsSync(join(out, "victim.tex"))).toBe(false);
      expect(existsSync(join(out, "..", "victim.tex"))).toBe(false);
    }, SLOW);

    test("\\openout and \\immediate\\write are refused by the recorder too", () => {
      const { out, file } = setup(doc(String.raw`\newwrite\w\immediate\openout\w=planted.txt \immediate\write\w{x}\immediate\closeout\w`), "openout");
      const result = safeCompile(file, { guard: false });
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
      const result = safeCompile(file);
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
      expect(safeCompile(file, { outDir: other }).ok).toBe(true);
      expect(readdirSync(other)).toEqual([`${base}.pdf`]);
    }, SLOW);

    test("a LaTeX error fails the compile, removes an older PDF, and shows the error lines", () => {
      const { out, file, base } = setup(doc(String.raw`\thismacrodoesnotexist`), "broken");
      writeFileSync(join(out, `${base}.pdf`), "stale");
      const result = safeCompile(file);
      expect(result.ok).toBe(false);
      expect(result.stage).toBe("compile");
      expect(result.messages.join("\n")).toContain("Undefined control sequence");
      expect(readdirSync(out)).toEqual([`${base}.tex`]);
    }, SLOW);
  });
});

#!/usr/bin/env bun
// Compile LLM-written LaTeX in isolation, and refuse the result if TeX touched
// anything it should not have or the PDF does not say what the career document
// supports.
//
// A regex cannot tell what TeX will read (category codes, \csname, \verb and
// macro tricks all defeat it), so tex-guard.ts is only a cheap first pass. The
// real gates are:
//
//   1. The recorder. The single .tex is copied into a fresh, empty temp
//      directory, pdflatex runs there with -recorder, and the .fls file is
//      checked line by line.
//        INPUT  allowed: anything inside the temp dir (it started with only
//               job.tex), or a read-only part of the TeX installation: tex/ and
//               fonts/ under the distribution trees, format (.fmt) files, the
//               font map, and the file-name database. MiKTeX's log, config and
//               cache trees are never readable: a resume could print them into
//               the PDF.
//        OUTPUT allowed: job.<aux|log|out|...> at the top level of the temp dir.
//   2. The PDF scan (pdf-inspect.ts): no script, launch, attachment or odd link, and
//      nothing that makes the extracted text differ from the page (white, invisible
//      or tiny text, /ActualText, Type3 fonts, a ToUnicode map that rewrites digits).
//   3. The validator on what the reader sees. The career-document check runs on
//      the .tex and on the text extracted from the PDF (pdftotext, or the small
//      built-in extractor), because TeX can compute numbers the source never
//      spells out (\number`\x prints 120). The PDF text also gets a stricter number
//      check (pdf-numbers.ts) that has no "not glued to a letter" exemption.
//
// The preamble is locked to the template (tex-guard.ts checkPreamble), so a macro or a
// package key set there cannot hide a claim from the validator or write a PDF object.
//
// Only the PDF is copied back, and only after every gate passed. On any
// violation nothing is copied and the log is not echoed (TeX error context
// prints the line it just read).

import { spawnSync } from "node:child_process";
import {
  copyFileSync, existsSync, lstatSync, mkdtempSync, readFileSync, realpathSync, rmSync, statSync, writeFileSync,
} from "node:fs";
import { homedir, tmpdir } from "node:os";
import { basename, dirname, join, parse, resolve, sep } from "node:path";
import { gluedNumberFindings } from "./pdf-numbers";
import { extractPdfText, scanPdfActions, scanTextHazards } from "./pdf-inspect";
import { checkPreamble, findUnsafeTex } from "./tex-guard";
import { validate, type Finding } from "./validate";

export const NAME_RE = /^[A-Za-z0-9][A-Za-z0-9._-]*$/;
const MAX_TEX_BYTES = 1_000_000;
const JOB = "job";
// `fls` is not here: a normal compile never writes it, so a write to it is a forgery.
const OUTPUT_EXTS = new Set(["aux", "log", "out", "toc", "lof", "lot", "pdf"]);
// Read-only distribution trees. TEXMFHOME, the user-writable tree, is subtracted below.
const DIST_VARS = ["TEXMFROOT", "TEXMFDIST", "TEXMFMAIN", "TEXMFLOCAL", "TEXMF"];
// Trees a program writes to (MiKTeX's data and config roots, TeX Live's texmf-var): only
// the format and the font map may be read from them.
const DATA_VARS = ["TEXMFSYSVAR", "TEXMFSYSCONFIG", "TEXMFVAR", "TEXMFCONFIG"];
const CASE_INSENSITIVE = process.platform === "win32" || process.platform === "darwin";

export type Stage = "input" | "guard" | "env" | "validate" | "compile" | "recorder" | "pdf" | "pdf-text" | "output";
export interface SafeCompileResult {
  ok: boolean;
  stage?: Stage;
  messages: string[];
  pdf?: string;
}
export interface SafeCompileOptions {
  outDir?: string;
  /** Run tex-guard first (default true). Tests turn it off to exercise the later gates alone. */
  guard?: boolean;
  /** Require the template preamble (default: the same as guard). Test hook, for fixtures that are not résumés. */
  lockPreamble?: boolean;
  /** TeX roots to allow; default: asked from kpsewhich. */
  roots?: string[] | TexRoots;
  timeoutMs?: number;
  /** Test hook: keep the temp dir and report its path in messages. */
  keepTemp?: boolean;
  /** Master Career Document the .tex and the PDF text are checked against. Required unless contentCheck is false. */
  mcdPath?: string;
  /** Job description: an extra source for a cover letter. Never for a resume. */
  jdPath?: string;
  /** Test hook: skip the career-document checks (the PDF scan still runs). Default true. */
  contentCheck?: boolean;
  /** Test hook: do not use pdftotext even if it is installed. */
  builtinText?: boolean;
}

export interface TexRoots {
  /** Distribution trees: tex/, fonts/ and formats may be read. */
  dist: string[];
  /** Writable data and config trees: only formats and the font map may be read. */
  data: string[];
}

// ---------------------------------------------------------------- paths

function stripExtendedPrefix(p: string): string {
  return p.replace(/^\\\\\?\\(?=[A-Za-z]:)/, "");
}

/** Absolute, normalized, symlink-resolved (as far as the path exists). */
export function canon(p: string, base?: string): string {
  let abs = resolve(base ?? process.cwd(), stripExtendedPrefix(p));
  const rest: string[] = [];
  while (!existsSync(abs)) {
    const up = dirname(abs);
    if (up === abs) break;
    rest.unshift(basename(abs));
    abs = up;
  }
  let real = abs;
  try {
    real = stripExtendedPrefix(realpathSync.native(abs));
  } catch {
    /* keep abs */
  }
  return rest.length ? join(real, ...rest) : real;
}

const key = (p: string) => (CASE_INSENSITIVE ? p.toLowerCase() : p);

export function isInside(child: string, root: string): boolean {
  const c = key(child);
  const r = key(root).replace(/[\\/]+$/, "");
  return c === r || c.startsWith(r + sep) || c.startsWith(r + "/");
}

// ---------------------------------------------------------------- roots

function expandBraces(s: string): string[] {
  const open = s.indexOf("{");
  if (open < 0) return [s];
  let depth = 0;
  let close = -1;
  const commas: number[] = [];
  for (let i = open; i < s.length; i++) {
    if (s[i] === "{") depth++;
    else if (s[i] === "}" && --depth === 0) {
      close = i;
      break;
    } else if (s[i] === "," && depth === 1) commas.push(i);
  }
  if (close < 0) return [s];
  const cuts = [open, ...commas, close];
  const alts = cuts.slice(0, -1).map((c, i) => s.slice(c + 1, cuts[i + 1]));
  return alts.flatMap((a) => expandBraces(s.slice(0, open) + a + s.slice(close + 1)));
}

/** Split a kpathsea value ("{a,b};c" on Windows, "a:b" elsewhere) into directories. */
export function parseKpseValue(value: string): string[] {
  const sepRe = process.platform === "win32" ? /;/ : /:/;
  return value
    .split(/\r?\n/)
    .filter((line) => line.trim() && !/^kpsewhich:/i.test(line))
    .flatMap((line) => expandBraces(line.trim()))
    .flatMap((part) => part.split(sepRe))
    .map((part) => part.trim().replace(/^!!/, "").replace(/\/+$/, ""))
    .filter(Boolean);
}

export function texRoots(): TexRoots {
  const query = (name: string): string[] => {
    const r = spawnSync("kpsewhich", [`-var-value=${name}`], { encoding: "utf8", timeout: 30_000, stdio: ["ignore", "pipe", "ignore"] });
    if (r.error) throw new Error(`cannot run kpsewhich: ${r.error.message}`);
    return parseKpseValue(r.stdout ?? "")
      .filter((dir) => parse(dir).root && existsSync(dir) && statSync(dir).isDirectory())
      .map((dir) => canon(dir));
  };
  const home = canon(homedir());
  const homeTrees = new Set(query("TEXMFHOME").map(key));
  const usable = (r: string) =>
    // A root that is a filesystem root, the home dir, or above it would allow reading everything.
    parse(r).root.replace(/[\\/]+$/, "") !== r.replace(/[\\/]+$/, "") && !isInside(home, r) && !homeTrees.has(key(r));
  const data = [...new Set(DATA_VARS.flatMap(query))].filter(usable);
  const dataKeys = new Set(data.map(key));
  // TEXMF is the union some distributions extend; a writable tree in it stays writable.
  const dist = [...new Set(DIST_VARS.flatMap(query))].filter((r) => usable(r) && !dataKeys.has(key(r)));
  if (!dist.length) throw new Error("kpsewhich reported no usable TeX roots");
  return { dist, data };
}

// ---------------------------------------------------------------- recorder

const normalizeRoots = (roots: string[] | TexRoots): TexRoots => (Array.isArray(roots) ? { dist: roots, data: [] } : roots);

/** `rel` is the path below its root, lower-cased where the file system ignores case, with / separators. */
function readableBelowRoot(rel: string, dataTree: boolean): boolean {
  // MiKTeX keeps its log (which names earlier resumes), config and caches here.
  if (/(^|\/)miktex\/(log|config|cache|lock)(\/|$)/.test(rel)) return false;
  const name = rel.slice(rel.lastIndexOf("/") + 1);
  // texmf.cnf: TeX Live opens it (kpathsea's own configuration) at the start of every run.
  // ls-R: TeX Live's name is mixed-case, and `rel` keeps case on case-sensitive file systems.
  if (name.endsWith(".fmt") || name.toLowerCase() === "ls-r" || name.endsWith(".fndb") || name === "texmf.cnf") return true;
  if (dataTree) return rel.startsWith("fonts/map/");
  return rel.startsWith("tex/") || rel.startsWith("fonts/");
}

/** Violations in a .fls file; an empty list means every read and write was allowed. */
export function checkFls(fls: string, tempDir: string, rootSet: string[] | TexRoots): string[] {
  const temp = canon(tempDir);
  const { dist, data } = normalizeRoots(rootSet);
  const trees = [
    ...dist.map((r) => ({ root: canon(r), data: false })),
    ...data.map((r) => ({ root: canon(r), data: true })),
  ];
  const violations: string[] = [];
  let sawPwd = false;
  for (const raw of fls.split(/\r?\n/)) {
    if (!raw.trim()) continue;
    const m = /^(PWD|INPUT|OUTPUT) (.+)$/.exec(raw);
    if (!m) {
      violations.push(`unparseable recorder line: ${raw.slice(0, 120)}`);
      continue;
    }
    const [, kind, path] = m;
    if (kind === "PWD") {
      sawPwd = true;
      if (key(canon(path)) !== key(temp)) violations.push(`PWD is not the temp dir: ${path}`);
      continue;
    }
    const full = canon(path, temp);
    if (kind === "INPUT") {
      if (isInside(full, temp)) continue;
      const ok = trees.some((t) => {
        if (!isInside(full, t.root)) return false;
        const rel = key(full).slice(key(t.root).replace(/[\\/]+$/, "").length).replace(/\\/g, "/").replace(/^\/+/, "");
        return readableBelowRoot(rel, t.data);
      });
      if (!ok) violations.push(`INPUT outside the TeX roots: ${path}`);
    } else {
      const rel = isInside(full, temp) ? full.slice(temp.length).replace(/^[\\/]+/, "") : null;
      const dot = rel === null ? -1 : rel.lastIndexOf(".");
      const ok = rel !== null && !/[\\/]/.test(rel) && key(rel.slice(0, dot)) === JOB && OUTPUT_EXTS.has(rel.slice(dot + 1).toLowerCase());
      if (!ok) violations.push(`OUTPUT not allowed: ${path}`);
    }
  }
  if (!sawPwd) violations.push("recorder file has no PWD line");
  return [...new Set(violations)];
}

function logExcerpt(log: string): string[] {
  const lines = log.split(/\r?\n/);
  const out: string[] = [];
  lines.forEach((line, i) => {
    if (line.startsWith("!")) out.push(...lines.slice(i, i + 4).map((l) => l.slice(0, 200)), "");
  });
  return out.slice(0, 40);
}

// ---------------------------------------------------------------- pdflatex command

let miktexCache: boolean | undefined;
function isMiktex(): boolean {
  if (miktexCache === undefined) {
    const r = spawnSync("pdflatex", ["--version"], { encoding: "utf8", timeout: 60_000, stdio: ["ignore", "pipe", "ignore"] });
    miktexCache = /miktex/i.test(r.stdout ?? "");
  }
  return miktexCache;
}

/**
 * Flags and environment for the sandboxed pdflatex.
 *
 * MiKTeX (verified on 25.12): -disable-installer stops package installs and -disable-pipes
 * stops \openin|"cmd". MiKTeX has NO switch for on-the-fly font generation: its source sets
 * the flag true and only the DVI previewer clears it, and the -no-mktex option exists only
 * as an unsupported stub that aborts pdflatex. A missing font therefore still starts
 * miktex-maketfm and Metafont outside the recorder. Two things limit it: tex-guard refuses
 * the commands that name or declare a font (\font, \newfont, \DeclareFont*, \usefont;
 * \fontfamily, \fontsize and font packages are still allowed), and the recorder refuses to
 * read any generated font file (only fonts/map may be read from MiKTeX's data tree), so a
 * generated font cannot reach the PDF. The helper may still have run: this is not prevented.
 *
 * TeX Live: the MKTEX* variables below are kpathsea's documented switches for generating
 * tex, tfm, pk and mf files; there is no installer. Not verified on TeX Live.
 */
export function compileCommand(base: string): { args: string[]; env: NodeJS.ProcessEnv } {
  const args = ["-no-shell-escape", "-recorder", "-interaction=nonstopmode", "-halt-on-error"];
  if (isMiktex()) args.push("-disable-installer", "-disable-pipes");
  args.push(`${base}.tex`);
  const env = { ...process.env };
  for (const v of ["MKTEXTEX", "MKTEXPK", "MKTEXMF", "MKTEXTFM", "MKTEXFMT", "MKTEXOCP", "MKTEXOFM"]) env[v] = "0";
  return { args, env };
}

// ---------------------------------------------------------------- PDF text

let pdftotextCache: boolean | undefined;
// `pdftotext -v` exits 0 (poppler) or 99 (xpdf); only "cannot start" means it is absent.
const havePdftotext = () => (pdftotextCache ??= !spawnSync("pdftotext", ["-v"], { stdio: "ignore", timeout: 30_000 }).error);

/** The text a reader sees: pdftotext when installed, otherwise the built-in extractor. Errors fail closed. */
export function pdfText(pdfPath: string, builtin = false): { text?: string; via: string; error?: string } {
  if (!builtin && havePdftotext()) {
    const r = spawnSync("pdftotext", ["-enc", "UTF-8", "-nopgbrk", basename(pdfPath), "-"], {
      cwd: dirname(pdfPath), encoding: "utf8", timeout: 120_000, maxBuffer: 32 * 1024 * 1024,
    });
    if (r.status !== 0) return { via: "pdftotext", error: `pdftotext failed (${r.error?.message ?? `exit ${r.status}`})` };
    return { text: r.stdout, via: "pdftotext" };
  }
  const got = extractPdfText(readFileSync(pdfPath));
  if (got.errors.length) return { via: "built-in extractor", error: got.errors.slice(0, 5).join("; ") };
  return { text: got.text, via: "built-in extractor" };
}

// ---------------------------------------------------------------- compile

const fail = (stage: Stage, ...messages: string[]): SafeCompileResult => ({ ok: false, stage, messages });

const describeFindings = (name: string, findings: Finding[], limit = 25) => [
  `${findings.length} claim(s) in ${name} are not in the career document${findings.length > limit ? ` (first ${limit})` : ""}:`,
  ...findings.slice(0, limit).map((f) => `  line ${f.line}  [${f.kind}] ${f.token}  ${f.context}`.slice(0, 260)),
];

export function safeCompile(texPath: string, opts: SafeCompileOptions = {}): SafeCompileResult {
  const source = resolve(texPath);
  const name = basename(source);
  const m = /^(.+)\.tex$/.exec(name);
  if (!m || !NAME_RE.test(m[1])) {
    return fail("input", `file name must match ${NAME_RE} plus .tex: ${name}`);
  }
  const base = m[1];
  const outDir = resolve(opts.outDir ?? dirname(source));
  if (!existsSync(outDir) || !statSync(outDir).isDirectory()) return fail("input", `output dir does not exist: ${outDir}`);
  const target = join(outDir, `${base}.pdf`);
  // Look at the source before touching anything: a mistyped path must not delete the
  // PDF of a good build.
  let st;
  try {
    st = lstatSync(source);
  } catch (err) {
    return fail("input", `cannot read ${source}: ${(err as Error).message}`);
  }
  try {
    // From here on, whatever happens, an older PDF must not outlive this call:
    // it no longer matches the source.
    rmSync(target, { force: true });
  } catch (err) {
    return fail("output", `cannot remove old ${target}: ${(err as Error).message}`);
  }
  if (!st.isFile()) return fail("input", `not a regular file: ${source}`);
  if (st.size > MAX_TEX_BYTES) return fail("input", `file is larger than ${MAX_TEX_BYTES} bytes`);
  const bytes = readFileSync(source);

  // The career document is required: a build that cannot check the claims must not produce a PDF.
  const check = opts.contentCheck !== false;
  let mcd = "";
  let extra: string[] = [];
  if (check) {
    if (!opts.mcdPath) return fail("env", "a career document is required: pass --mcd <path> (or set mcd_path in config.yaml)");
    try {
      mcd = readFileSync(opts.mcdPath, "utf8");
      if (opts.jdPath) extra = [readFileSync(opts.jdPath, "utf8")];
    } catch (err) {
      return fail("env", `cannot read the career document or job description: ${(err as Error).message}`);
    }
  }

  if (opts.guard !== false) {
    const text = bytes.toString("utf8");
    const findings = [...findUnsafeTex(text), ...(opts.lockPreamble === false ? [] : checkPreamble(text))];
    if (findings.length) {
      return fail("guard", ...findings.map((f) => `${name}:${f.line}: disallowed TeX token ${f.token}`));
    }
  }

  let sourceFindings: Finding[] = [];
  if (check) {
    try {
      sourceFindings = validate(bytes.toString("utf8"), mcd, { format: "tex", extraSources: extra }).findings;
    } catch (err) {
      // The validator refuses some inputs outright (a job description given for a resume).
      return fail("validate", `the validator refused this input: ${(err as Error).message}`);
    }
  }
  if (sourceFindings.length) return fail("validate", ...describeFindings(name, sourceFindings));

  let roots: TexRoots;
  try {
    roots = opts.roots ? normalizeRoots(opts.roots) : texRoots();
  } catch (err) {
    return fail("env", (err as Error).message);
  }

  const temp = mkdtempSync(join(canon(tmpdir()), "safe-compile-"));
  try {
    writeFileSync(join(temp, `${JOB}.tex`), bytes);
    const cmd = compileCommand(JOB);
    for (const pass of [1, 2]) {
      const r = spawnSync("pdflatex", cmd.args, {
        cwd: temp, env: cmd.env, stdio: ["ignore", "pipe", "pipe"], timeout: opts.timeoutMs ?? 180_000, maxBuffer: 32 * 1024 * 1024,
      });
      if (r.error && (r.error as NodeJS.ErrnoException).code === "ENOENT") return fail("env", "pdflatex not found on PATH");

      // Judge what TeX touched before saying anything about why it failed.
      const flsPath = join(temp, `${JOB}.fls`);
      if (!existsSync(flsPath)) return fail("recorder", `pass ${pass}: pdflatex wrote no recorder file`);
      const violations = checkFls(readFileSync(flsPath, "utf8"), temp, roots);
      if (violations.length) {
        return fail("recorder", `refused (pass ${pass}); TeX touched files outside the allowed set:`, ...violations.slice(0, 20));
      }
      if (r.error) return fail("compile", `pass ${pass}: ${r.error.message}`);
      if (r.status !== 0) {
        const logPath = join(temp, `${JOB}.log`);
        const log = existsSync(logPath) ? readFileSync(logPath, "utf8") : "";
        return fail("compile", `pdflatex failed on pass ${pass} (exit ${r.status}):`, ...logExcerpt(log));
      }
    }
    const pdf = join(temp, `${JOB}.pdf`);
    if (!existsSync(pdf) || statSync(pdf).size === 0) return fail("compile", "pdflatex exited 0 but wrote no PDF");

    const actions = scanPdfActions(readFileSync(pdf));
    if (actions.length) return fail("pdf", "the PDF carries something that runs, fetches or hides data; refused:", ...actions.slice(0, 20));
    const hazards = scanTextHazards(readFileSync(pdf));
    if (hazards.length) return fail("pdf", "the text the PDF shows may differ from the text it extracts to; refused:", ...hazards.slice(0, 20));

    if (check) {
      const got = pdfText(pdf, opts.builtinText);
      if (got.error || got.text === undefined) return fail("pdf-text", `cannot read the text of the PDF (${got.via}): ${got.error}`);
      if (!got.text.trim()) return fail("pdf-text", `the PDF shows no text (${got.via})`);
      let pdfFindings: Finding[];
      try {
        pdfFindings = validate(got.text, mcd, { format: "text", extraSources: extra }).findings;
      } catch (err) {
        return fail("pdf-text", `the validator refused the PDF text: ${(err as Error).message}`);
      }
      // The validator skips a number glued to a letter or comma; in a PDF that is how a hidden
      // letter turns "x120" into a page that reads "120".
      pdfFindings.push(...gluedNumberFindings(got.text, [mcd, ...extra]));
      if (pdfFindings.length) {
        return fail("pdf-text", `the text the PDF shows (${got.via}) does not match the .tex checks:`, ...describeFindings("the PDF text", pdfFindings));
      }
    }
    copyFileSync(pdf, target);
    return { ok: true, messages: opts.keepTemp ? [`temp: ${temp}`] : [], pdf: target };
  } finally {
    if (!opts.keepTemp) rmSync(temp, { recursive: true, force: true });
  }
}

// ---------------------------------------------------------------- command line

/** mcd_path from the repo's config.yaml (~ expanded), else Master_Career_Document.md at the repo root. */
export function defaultMcdPath(repoRoot: string): string {
  const expand = (p: string) => (p === "~" || p.startsWith("~/") || p.startsWith("~\\") ? join(homedir(), p.slice(1)) : p);
  const cfg = join(repoRoot, "config.yaml");
  if (existsSync(cfg)) {
    try {
      const parsed = (Bun as unknown as { YAML: { parse(s: string): { mcd_path?: unknown } } }).YAML.parse(readFileSync(cfg, "utf8"));
      if (typeof parsed?.mcd_path === "string" && parsed.mcd_path) return resolve(repoRoot, expand(parsed.mcd_path));
    } catch {
      /* fall through to the default */
    }
  }
  return join(repoRoot, "Master_Career_Document.md");
}

if (import.meta.main) {
  const args = process.argv.slice(2);
  let outDir: string | undefined;
  let mcdPath: string | undefined;
  let jdPath: string | undefined;
  const files: string[] = [];
  let usage = false;
  for (let i = 0; i < args.length; i++) {
    const a = args[i];
    if (a === "--out-dir" || a === "--mcd" || a === "--jd") {
      const v = args[++i];
      if (v === undefined) usage = true;
      else if (a === "--out-dir") outDir = v;
      else if (a === "--mcd") mcdPath = v;
      else jdPath = v;
    } else files.push(a);
  }
  if (!files.length || usage) {
    console.error("Usage: bun tools/safe-compile.ts [--mcd <career document>] [--jd <job description, cover letters only>] [--out-dir <dir>] <file.tex> [file.tex ...]");
    process.exit(2);
  }
  mcdPath ??= defaultMcdPath(join(import.meta.dir, ".."));
  let code = 0;
  for (const file of files) {
    const result = safeCompile(file, { outDir, mcdPath, jdPath });
    if (result.ok) {
      console.log(`OK ${result.pdf}`);
      continue;
    }
    console.error(`${file}: ${result.stage} failure`);
    for (const line of result.messages) console.error(`  ${line}`);
    code = Math.max(code, result.stage === "env" ? 2 : 1);
  }
  process.exit(code);
}

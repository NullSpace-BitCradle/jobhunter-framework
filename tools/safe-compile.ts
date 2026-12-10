#!/usr/bin/env bun
// Compile LLM-written LaTeX in isolation, and refuse the result if TeX touched
// anything it should not have.
//
// A regex cannot tell what TeX will read (category codes, \csname, \verb and
// macro tricks all defeat it), so tex-guard.ts is only a cheap first pass. The
// real gate is the recorder: the single .tex is copied into a fresh, empty
// temp directory, pdflatex runs there with -recorder, and the .fls file is
// checked line by line.
//
//   INPUT  allowed: anything inside the temp dir (it started with only job.tex),
//          or under the TeX installation's own roots (kpsewhich).
//   OUTPUT allowed: job.<aux|log|out|...> at the top level of the temp dir.
//
// Only the PDF is copied back. On any violation nothing is copied and the log
// is not echoed (TeX error context prints the line it just read).

import { spawnSync } from "node:child_process";
import {
  copyFileSync, existsSync, lstatSync, mkdtempSync, readFileSync, realpathSync, rmSync, statSync, writeFileSync,
} from "node:fs";
import { homedir, tmpdir } from "node:os";
import { basename, dirname, join, parse, resolve, sep } from "node:path";
import { findUnsafeTex } from "./tex-guard";

export const NAME_RE = /^[A-Za-z0-9][A-Za-z0-9._-]*$/;
const MAX_TEX_BYTES = 1_000_000;
const JOB = "job";
const OUTPUT_EXTS = new Set(["aux", "log", "out", "toc", "lof", "lot", "pdf", "fls"]);
// Trees to read from. TEXMF is the union some distributions (Debian's TeX Live)
// extend with extra trees; TEXMFHOME, the user-writable tree, is subtracted below.
const ROOT_VARS = [
  "TEXMFROOT", "TEXMFDIST", "TEXMFMAIN", "TEXMFLOCAL", "TEXMFSYSVAR", "TEXMFSYSCONFIG", "TEXMFVAR", "TEXMFCONFIG", "TEXMF",
];
const CASE_INSENSITIVE = process.platform === "win32" || process.platform === "darwin";

export type Stage = "input" | "guard" | "env" | "compile" | "recorder" | "output";
export interface SafeCompileResult {
  ok: boolean;
  stage?: Stage;
  messages: string[];
  pdf?: string;
}
export interface SafeCompileOptions {
  outDir?: string;
  /** Run tex-guard first (default true). Tests turn it off to exercise the recorder gate alone. */
  guard?: boolean;
  /** TeX roots to allow; default: asked from kpsewhich. */
  roots?: string[];
  timeoutMs?: number;
  /** Test hook: keep the temp dir and report its path in messages. */
  keepTemp?: boolean;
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

export function texRoots(): string[] {
  const query = (name: string): string[] => {
    const r = spawnSync("kpsewhich", [`-var-value=${name}`], { encoding: "utf8", timeout: 30_000, stdio: ["ignore", "pipe", "ignore"] });
    if (r.error) throw new Error(`cannot run kpsewhich: ${r.error.message}`);
    return parseKpseValue(r.stdout ?? "")
      .filter((dir) => parse(dir).root && existsSync(dir) && statSync(dir).isDirectory())
      .map((dir) => canon(dir));
  };
  const found = new Set(ROOT_VARS.flatMap(query));
  for (const dir of query("TEXMFHOME")) found.delete(dir);
  const home = canon(homedir());
  const roots = [...found].filter((r) => {
    // A root that is a filesystem root, the home dir, or above it would allow reading everything.
    return parse(r).root.replace(/[\\/]+$/, "") !== r.replace(/[\\/]+$/, "") && !isInside(home, r);
  });
  if (!roots.length) throw new Error("kpsewhich reported no usable TeX roots");
  return roots;
}

// ---------------------------------------------------------------- recorder

/** Violations in a .fls file; an empty list means every read and write was allowed. */
export function checkFls(fls: string, tempDir: string, roots: string[]): string[] {
  const temp = canon(tempDir);
  const rootList = roots.map((r) => canon(r));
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
      if (isInside(full, temp) || rootList.some((r) => isInside(full, r))) continue;
      violations.push(`INPUT outside the TeX roots: ${path}`);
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

// ---------------------------------------------------------------- compile

const fail = (stage: Stage, ...messages: string[]): SafeCompileResult => ({ ok: false, stage, messages });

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
  try {
    // From here on, whatever happens, an older PDF must not outlive this call:
    // it no longer matches the source.
    rmSync(target, { force: true });
  } catch (err) {
    return fail("output", `cannot remove old ${target}: ${(err as Error).message}`);
  }
  let st;
  try {
    st = lstatSync(source);
  } catch (err) {
    return fail("input", `cannot read ${source}: ${(err as Error).message}`);
  }
  if (!st.isFile()) return fail("input", `not a regular file: ${source}`);
  if (st.size > MAX_TEX_BYTES) return fail("input", `file is larger than ${MAX_TEX_BYTES} bytes`);
  const bytes = readFileSync(source);

  if (opts.guard !== false) {
    const findings = findUnsafeTex(bytes.toString("utf8"));
    if (findings.length) {
      return fail("guard", ...findings.map((f) => `${name}:${f.line}: disallowed TeX token ${f.token}`));
    }
  }

  let roots: string[];
  try {
    roots = opts.roots ?? texRoots();
  } catch (err) {
    return fail("env", (err as Error).message);
  }

  const temp = mkdtempSync(join(canon(tmpdir()), "safe-compile-"));
  try {
    writeFileSync(join(temp, `${JOB}.tex`), bytes);
    for (const pass of [1, 2]) {
      const r = spawnSync(
        "pdflatex",
        ["-no-shell-escape", "-recorder", "-interaction=nonstopmode", "-halt-on-error", `${JOB}.tex`],
        { cwd: temp, stdio: ["ignore", "pipe", "pipe"], timeout: opts.timeoutMs ?? 180_000, maxBuffer: 32 * 1024 * 1024 },
      );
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
    copyFileSync(pdf, target);
    return { ok: true, messages: opts.keepTemp ? [`temp: ${temp}`] : [], pdf: target };
  } finally {
    if (!opts.keepTemp) rmSync(temp, { recursive: true, force: true });
  }
}

if (import.meta.main) {
  const args = process.argv.slice(2);
  let outDir: string | undefined;
  const files: string[] = [];
  for (let i = 0; i < args.length; i++) {
    if (args[i] === "--out-dir") outDir = args[++i];
    else files.push(args[i]);
  }
  if (!files.length || (args.includes("--out-dir") && !outDir)) {
    console.error("Usage: bun tools/safe-compile.ts <file.tex> [file.tex ...] [--out-dir <dir>]");
    process.exit(2);
  }
  let code = 0;
  for (const file of files) {
    const result = safeCompile(file, { outDir });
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

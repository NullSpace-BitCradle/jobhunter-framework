# Upstream resume date binding

> **Applied upstream** in ats-resume-agent v1.3.3 (PR #17) and pinned here since then. This page is kept as the record of what the change does; nothing below needs applying.

This patch targets `tools/validate.ts` from ats-resume-agent `v1.3.0` (`94b45005e19c6cf35ab09aaee872113708078600`), the revision pinned by jobhunter-framework. It is not applied here: `tools/validate.ts` is vendored and `bun tools/sync-ats.ts check` fails on any local edit. Send it upstream, then `bun tools/sync-ats.ts pull <ats checkout> --ref <tag>`.

## What it changes

Today the validator accepts a resume date range if each endpoint appears *anywhere* in the career document, so two roles can trade dates unnoticed. The patch binds each range to the career-document entry it labels.

- **Whose entry.** An employer heading (`\headingBf`) is paired with the role heading that directly follows it. A role heading (`\headingIt`) is bound, in this order, to:
  1. the most recent employer heading in the same section, however far down the bullet list it sits (a `\section`, `\tinysection` or `\subsection` ends the inheritance);
  2. otherwise, if an employer heading follows directly with nothing between (a title-first layout), that one. Only the first entry of a section qualifies: a role heading that sits under an earlier employer keeps that employer, because directly above the next employer's block is also where a second role of the earlier employer ends up. A title-first resume with several employers per section therefore reports the later ones' dates; put the employer heading first;
  3. otherwise nothing. A role heading with no employer is checked against its title alone, and only when the title names exactly one career-document entry: "Engineer" at two employers could take either one's dates, so its dates are reported.
- **Which entry matches.** A career-document scope (heading with its sub-headings, bullet, or table row) is the entry if its own first line names at least one part of the resume heading and its first line plus its ancestors' first lines name all of them. If no scope carries all the parts (the role is only mentioned in a body line, say), the employer alone has to hold the dates.
- **Where the dates may be.** In the entry's full text, or in the *own lines* of any scope above it (a parent heading's tenure line). A parent's other children never count, so a sibling role's dates cannot lend themselves to another role.
- **How the range is matched.** Every endpoint, in order, anywhere in that text. So "September 2015 through February 2019", separate `**Start:**` and `**End:**` lines and table cells all work. A year alone matches any month of that year. On the resume side `-`, `--`, en and em dashes, `to`, `through`, `thru`, `until` and `till` separate the endpoints.
- **What counts as Present.** `Present`, `Current`, `Now` and `Today` are the same endpoint, but only where the career document uses one as the end of a range, judged on the source line the word is on: after a date and a separator ("March 2019 - Present", "2019 through Current"), after an end label ("**End:** Current", "Until: Present"), or alone in a table cell ("| Present |"), and the word has to end its phrase. A bullet that starts "- Present findings to the board", a line "Focus: current", "asked to present the results" or "moved from Server 2012 to current Azure regions" does not make an ended role open-ended. The price: "March 2019 - Present Senior Engineer" on one line is not read as an open range either; put the title on its own line or after a `|`.
- **Tenure on an employer heading.** A date on `\headingBf` may run from one role's start to another role's end (`Mar 2019 - Present` over an Engineer entry that ended in 2020 and a Lead entry that is current): the two endpoints just have to sit in two different entries of that employer, neither inside the other. Both endpoints in one entry, on a heading naming another role, is still a mismatch. A role heading's own date range does not get this allowance.

One existing upstream test changes: "a heading with nested braces still has its employer and date checked" now also expects `date:May 2019`. The heading it plants (`Acme Analytics`) names no career-document entry, so its whole range is unsupported, not just the start.

## Apply and test

Save the diff below as `resume-date-binding.patch` and run these commands from the ats-resume-agent repository root.

```bash
git apply --check resume-date-binding.patch
git apply resume-date-binding.patch
bun test tools/
```

The new test file has 36 tests: the five from the first version of this patch plus thirty-one more. Against an unpatched `v1.3.0` validator, 21 of the 36 fail (the swaps, the new separators and the new layouts). Against the previous revision of this patch (the one jobhunter-framework carried until now), 8 fail: a role heading below a `\section` or above its employer heading, and the six "Present" lines. With the patch, `bun test tools/` passes 193 of 193, including the changed upstream test above.

```diff
diff --git a/tools/date-binding.test.ts b/tools/date-binding.test.ts
new file mode 100644
index 0000000..b49653a
--- /dev/null
+++ b/tools/date-binding.test.ts
@@ -0,0 +1,263 @@
+import { expect, test } from "bun:test";
+import { validate } from "./validate";
+
+const career = `## Work Experience
+
+### Engineer -- Alpha
+**Dates:** March 2019 - August 2020
+
+### Engineer -- Beta
+**Dates:** September 2020 - January 2022
+
+### Lead -- Alpha
+**Dates:** February 2022 - Current
+`;
+
+const heading = (employer: string, role: string, dates: string) =>
+  `\\headingBf{${employer}}{${dates}}\n\\headingIt{${role}}{}`;
+
+const run = (careerDoc: string, ...blocks: string[]) =>
+  validate(["\\begin{document}", ...blocks, "\\end{document}"].join("\n"), careerDoc).findings;
+const findings = run;
+const dates = (careerDoc: string, ...blocks: string[]) =>
+  run(careerDoc, ...blocks).filter((f) => f.kind === "date").map((f) => f.token);
+
+test("rejects dates swapped between employers with the same title", () => {
+  const result = findings(career,
+    heading("Alpha", "Engineer", "Sep 2020 - Jan 2022"),
+    heading("Beta", "Engineer", "Mar 2019 - Aug 2020"),
+  );
+  expect(result.map(({ kind, line }) => [kind, line])).toEqual([
+    ["date", 2], ["date", 2], ["date", 4], ["date", 4],
+  ]);
+});
+
+test("rejects dates swapped between roles at the same employer", () => {
+  const result = findings(career,
+    heading("Alpha", "Engineer", "Feb 2022 - Present"),
+    heading("Alpha", "Lead", "Mar 2019 - Aug 2020"),
+  );
+  expect(result.map(({ kind, line }) => [kind, line])).toEqual([
+    ["date", 2], ["date", 2], ["date", 4], ["date", 4],
+  ]);
+});
+
+test("accepts equivalent scoped ranges in month and year formats", () => {
+  expect(findings(career,
+    heading("Alpha", "Engineer", "03/2019 -- Aug. 2020"),
+    heading("Beta", "Engineer", "2020 to 2022"),
+    heading("Alpha", "Lead", "Feb 2022 - Present"),
+  )).toEqual([]);
+});
+
+test("accepts nested headings and bullet entries for a dated role", () => {
+  const nested = `## Work Experience
+
+### Alpha
+#### Engineer
+**Dates:** March 2019 - August 2020
+
+### Beta
+- Engineer | September 2020 - January 2022
+`;
+  expect(findings(nested,
+    heading("Alpha", "Engineer", "Mar 2019 - Aug 2020"),
+    heading("Beta", "Engineer", "Sep 2020 - Jan 2022"),
+  )).toEqual([]);
+});
+
+test("rejects a reversed range within the same role", () => {
+  const result = findings(career, heading("Alpha", "Engineer", "Aug 2020 - Mar 2019"));
+  expect(result.map(({ kind, token }) => [kind, token])).toEqual([["date", "Aug 2020 - Mar 2019"]]);
+});
+
+// ---- layouts the first version of this patch rejected -----------------------
+
+test("tenure on the employer heading with an undated role heading", () => {
+  const mcd = `## Work Experience
+
+### Alpha Corp
+**Dates:** March 2019 - Present
+**Title:** Senior Engineer
+`;
+  expect(run(mcd, "\\headingBf{Alpha Corp}{Mar 2019 -- Present}\n\\headingIt{Senior Engineer}{}")).toEqual([]);
+  expect(dates(mcd, "\\headingBf{Alpha Corp}{Mar 2018 -- Present}\n\\headingIt{Senior Engineer}{}")).toEqual(["Mar 2018"]);
+});
+
+test.each([
+  ["September 2015 through February 2019", "Sep 2015 - Feb 2019"],
+  ["September 2015 until February 2019", "Sep 2015 - Feb 2019"],
+  ["September 2015 \u2013 February 2019", "Sep 2015 - Feb 2019"],
+  ["Sep 2015 - Feb 2019", "September 2015 through February 2019"],
+  ["Sep 2015 - Feb 2019", "Sep 2015 until Feb 2019"],
+  ["Sep 2015 - Feb 2019", "Sep 2015 \u2013 Feb 2019"],
+  ["Sep 2015 - Feb 2019", "Sep 2015 -- Feb 2019"],
+])("range written as %s in the career doc and %s on the resume", (source, written) => {
+  const mcd = `## Work Experience\n\n### Engineer -- Alpha\n**Dates:** ${source}\n`;
+  expect(run(mcd, heading("Alpha", "Engineer", written))).toEqual([]);
+});
+
+test("separate Start and End lines", () => {
+  const mcd = `## Work Experience
+
+### Engineer -- Alpha
+**Start:** March 2019
+**End:** August 2020
+`;
+  expect(run(mcd, heading("Alpha", "Engineer", "Mar 2019 - Aug 2020"))).toEqual([]);
+  // The endpoints have to come in order.
+  expect(dates(mcd, heading("Alpha", "Engineer", "Aug 2020 - Mar 2019"))).toEqual(["Aug 2020 - Mar 2019"]);
+});
+
+test("table rows", () => {
+  const mcd = `## Work Experience
+
+| Role | Employer | Start | End |
+|---|---|---|---|
+| Engineer | Alpha | March 2019 | August 2020 |
+| Engineer | Beta | September 2020 | January 2022 |
+`;
+  expect(run(mcd,
+    heading("Alpha", "Engineer", "Mar 2019 - Aug 2020"),
+    heading("Beta", "Engineer", "Sep 2020 - Jan 2022"),
+  )).toEqual([]);
+  expect(dates(mcd, heading("Alpha", "Engineer", "Sep 2020 - Jan 2022"))).toEqual(["Sep 2020", "Jan 2022"]);
+});
+
+test("dates on the parent employer heading", () => {
+  const mcd = `## Work Experience
+
+### Alpha (March 2019 - Present)
+#### Engineer
+- Built the deploy pipeline
+`;
+  expect(run(mcd, heading("Alpha", "Engineer", "Mar 2019 - Present"))).toEqual([]);
+  expect(dates(mcd, heading("Alpha", "Engineer", "Mar 2017 - Present"))).toEqual(["Mar 2017"]);
+});
+
+test("a parent heading lends only its own lines, never a sibling role's dates", () => {
+  const mcd = `## Work Experience
+
+### Alpha
+**Dates:** March 2019 - Present
+#### Engineer
+**Dates:** March 2019 - August 2020
+#### Lead
+**Dates:** February 2022 - Current
+`;
+  expect(run(mcd,
+    heading("Alpha", "Engineer", "Mar 2019 - Aug 2020"),
+    heading("Alpha", "Lead", "Feb 2022 - Present"),
+  )).toEqual([]);
+  // Engineer's dates on the Lead heading: only the parent's start date is its own.
+  expect(dates(mcd, heading("Alpha", "Lead", "Mar 2019 - Aug 2020"))).toEqual(["Aug 2020"]);
+});
+
+// ---- swaps the first version of this patch still accepted -------------------
+
+test("a role heading inherits the most recent employer heading, even after a bullet list", () => {
+  const body = [
+    heading("Alpha", "Engineer", "Mar 2019 - Aug 2020"),
+    "\\begin{itemize}\n\\item Shipped things\n\\end{itemize}",
+    // Beta's Engineer dates under Alpha, in a second role heading with no employer line of its own.
+    "\\headingIt{Engineer}{Sep 2020 - Jan 2022}",
+  ];
+  expect(dates(career, ...body)).toEqual(["Sep 2020", "Jan 2022"]);
+  // The same position with Alpha's own second role is fine.
+  expect(run(career, heading("Alpha", "Engineer", "Mar 2019 - Aug 2020"), "\\headingIt{Lead}{Feb 2022 - Present}")).toEqual([]);
+});
+
+test("a new section ends the employer a role heading inherits", () => {
+  const body = (title: string, range: string) => [
+    "\\section{Experience}",
+    heading("Alpha", "Engineer", "Mar 2019 - Aug 2020"),
+    "\\section{Projects}",
+    `\\headingIt{${title}}{${range}}`,
+  ];
+  // Not under Alpha any more, and "Engineer" names two entries (Alpha's and Beta's),
+  // so nothing says whose dates these are.
+  expect(dates(career, ...body("Engineer", "Sep 2020 - Jan 2022"))).toEqual(["Sep 2020", "Jan 2022"]);
+  expect(dates(career, ...body("Engineer", "Mar 2019 - Aug 2020"))).toEqual(["Mar 2019", "Aug 2020"]);
+  // A title that names one entry is enough.
+  expect(dates(career, ...body("Lead", "Feb 2022 - Present"))).toEqual([]);
+  expect(dates(career, ...body("Lead", "Mar 2019 - Aug 2020"))).toEqual(["Mar 2019", "Aug 2020"]);
+});
+
+test("a role heading with an employer in scope keeps it, even when another employer heading follows directly", () => {
+  const run2 = (...blocks: string[]) => dates(career, "\\section{Experience}", ...blocks);
+  // Alpha's second role with Beta's dates, then Beta's own block right below it: still Alpha's role.
+  expect(run2("\\headingBf{Alpha}{}\n\\headingIt{Lead}{Feb 2022 - Present}",
+    "\\headingIt{Engineer}{Sep 2020 - Jan 2022}\n\\headingBf{Beta}{}\n\\headingIt{Engineer}{}")).toEqual(["Sep 2020", "Jan 2022"]);
+});
+
+test("a role heading above its employer heading takes that employer", () => {
+  const above = (role: string, employer: string, range: string) =>
+    `\\section{Experience}\n\\headingIt{${role}}{${range}}\n\\headingBf{${employer}}{}`;
+  expect(run(career, above("Engineer", "Alpha", "Mar 2019 - Aug 2020"))).toEqual([]);
+  expect(run(career, above("Engineer", "Beta", "Sep 2020 - Jan 2022"))).toEqual([]);
+  // Beta's dates on Alpha's Engineer entry, in either order of the two headings.
+  expect(dates(career, above("Engineer", "Alpha", "Sep 2020 - Jan 2022"))).toEqual(["Sep 2020", "Jan 2022"]);
+  expect(dates(career, above("Engineer", "Beta", "Mar 2019 - Aug 2020"))).toEqual(["Mar 2019", "Aug 2020"]);
+  expect(dates(career, "\\section{Experience}\n\\headingIt{Engineer}{Sep 2020 - Jan 2022}\n\\headingBf{Alpha}{}")).toEqual(["Sep 2020", "Jan 2022"]);
+});
+
+// ---- promotions, and what counts as "Present" --------------------------------
+
+test("a tenure on the employer heading may span two separately dated role entries", () => {
+  const nested = `## Work Experience
+
+### Alpha
+#### Engineer
+**Dates:** March 2019 - August 2020
+#### Lead
+**Dates:** February 2022 - Current
+`;
+  for (const mcd of [career, nested]) {
+    expect(run(mcd, "\\headingBf{Alpha}{Mar 2019 - Present}\n\\headingIt{Lead}{}")).toEqual([]);
+    expect(run(mcd, "\\headingBf{Alpha}{Mar 2019 - Present}\n\\headingIt{Engineer}{}")).toEqual([]);
+    // Both endpoints inside one role's entry is still a role given another role's dates.
+    expect(dates(mcd, "\\headingBf{Alpha}{Mar 2019 - Aug 2020}\n\\headingIt{Lead}{}")).toEqual(["Mar 2019", "Aug 2020"]);
+    // A tenure that starts in a month no entry of that employer has is still wrong.
+    expect(dates(mcd, "\\headingBf{Alpha}{Mar 2018 - Present}\n\\headingIt{Lead}{}")).toEqual(["Mar 2018"]);
+  }
+});
+
+test("a role heading's own date does not get the tenure allowance", () => {
+  expect(dates(career, "\\headingBf{Alpha}{Mar 2019 - Present}\n\\headingIt{Lead}{}", "\\headingIt{Engineer}{Mar 2019 - Present}")).toEqual(["Present"]);
+});
+
+test("\"now\" or \"current\" in running text does not make an ended role open-ended", () => {
+  const ended = `## Work Experience
+
+### Engineer -- Alpha
+**Dates:** March 2019 - August 2020
+- Cut build time; this is now the standard, and the current process too
+`;
+  expect(dates(ended, heading("Alpha", "Engineer", "Mar 2019 - Present"))).toEqual(["Present"]);
+  expect(run(ended, heading("Alpha", "Engineer", "Mar 2019 - Aug 2020"))).toEqual([]);
+});
+
+test.each([
+  "- Present findings to the board each quarter",
+  "- Present at conferences; Focus: current",
+  "Asked to present the results, and now the standard",
+  "- Presented the roadmap | Current practice",
+  "- Moved the fleet from Server 2012 to current Azure regions",
+  "- Ran the 2015 audit through present day controls",
+])("a bullet or sentence that merely starts with or contains Present or Current does not end a range (%#)", (line) => {
+  const ended = `## Work Experience\n\n### Engineer -- Alpha\n**Dates:** March 2019 - August 2020\n${line}\n`;
+  expect(dates(ended, heading("Alpha", "Engineer", "Mar 2019 - Present"))).toEqual(["Present"]);
+  expect(run(ended, heading("Alpha", "Engineer", "Mar 2019 - Aug 2020"))).toEqual([]);
+});
+
+test.each([
+  "**Dates:** March 2019 - Present",
+  "**Dates:** March 2019 through Current",
+  "**Dates:** March 2019 until Current",
+  "**Start:** March 2019\n**End:** Current",
+  "March 2019 - Today",
+  "| Engineer | Alpha | March 2019 | Present |",
+])("an open end after a separator or label still reads as Present (%#)", (line) => {
+  const mcd = `## Work Experience\n\n### Engineer -- Alpha\n${line}\n`;
+  expect(run(mcd, heading("Alpha", "Engineer", "Mar 2019 - Present"))).toEqual([]);
+});
diff --git a/tools/validate.test.ts b/tools/validate.test.ts
index 54ca75b..48f0b3a 100644
--- a/tools/validate.test.ts
+++ b/tools/validate.test.ts
@@ -149,7 +149,7 @@ describe("bypasses from the PR #2 review now fail", () => {
 
   test("a heading with nested braces still has its employer and date checked", () => {
     const tex = plant("\\headingBf{DataFlow Inc.}{August 2017 -- May 2019}", "\\headingBf{Acme {\\small\\textbf{Analytics}}}{August 2012 -- May 2019}");
-    expect(validate(tex, mcd).findings.map((f) => `${f.kind}:${f.token}`)).toEqual(["heading:Acme Analytics", "date:August 2012"]);
+    expect(validate(tex, mcd).findings.map((f) => `${f.kind}:${f.token}`)).toEqual(["heading:Acme Analytics", "date:August 2012", "date:May 2019"]);
   });
 
   test("a client named in \\itemTitle", () => {
diff --git a/tools/validate.ts b/tools/validate.ts
index 61bba06..d5d095f 100644
--- a/tools/validate.ts
+++ b/tools/validate.ts
@@ -377,19 +377,42 @@ function sentenceWords(text: string, index: number): Set<string> {
 interface Scope {
   start: number;
   end: number;
+  // The scope's first line, and the lines that belong to the scope itself:
+  // up to the next heading, bullet or table row, so sub-scopes are excluded.
+  label: string;
+  own: string;
+  // `text` and `own` again, with " ¶ " between source lines: whether Present ends a
+  // range depends on what is on its own line.
+  datedText: string;
+  datedOwn: string;
   text: string;
 }
 
 // Source scopes as nested ranges: every markdown heading with its sub-headings,
 // and every bullet (at any indent) with the lines indented deeper than its
-// marker, plus lazy continuation lines. Blank lines don't end a bullet.
-function scopes(text: string): { sections: Scope[]; entries: Scope[] } {
+// marker, plus lazy continuation lines. Blank lines don't end a bullet. Table
+// rows are one-line scopes of their own (`rows`), used for dates only.
+function scopes(text: string): { sections: Scope[]; entries: Scope[]; rows: Scope[] } {
   const lines = text.split("\n");
   const indent = (l: string) => l.search(/\S/);
-  const make = (start: number, end: number) => ({ start, end, text: normalize(lines.slice(start, end).join(" ")) });
+  const opensScope = (l: string) => /^(?:#{1,6}\s|\s*[-*+]\s|\s*\|)/.test(l);
+  const make = (start: number, end: number): Scope => {
+    let own = start + 1;
+    while (own < end && !opensScope(lines[own])) own++;
+    return {
+      start, end,
+      label: normalize(lines[start] ?? ""),
+      own: normalize(lines.slice(start, own).join(" ")),
+      text: normalize(lines.slice(start, end).join(" ")),
+      datedOwn: lines.slice(start, own).map(normalize).filter(Boolean).join(" ¶ "),
+      datedText: lines.slice(start, end).map(normalize).filter(Boolean).join(" ¶ "),
+    };
+  };
   const sections: Scope[] = [make(0, lines.length)];
   const entries: Scope[] = [];
+  const rows: Scope[] = [];
   lines.forEach((line, i) => {
+    if (/^\s*\|/.test(line)) rows.push(make(i, i + 1));
     const h = line.match(/^(#{1,6})\s/);
     if (h) {
       let j = i + 1;
@@ -405,7 +428,7 @@ function scopes(text: string): { sections: Scope[]; entries: Scope[] } {
       entries.push(make(i, j));
     }
   });
-  return { sections, entries };
+  return { sections, entries, rows };
 }
 
 // The scopes that contain `term` and hold no smaller scope that also does: a
@@ -437,9 +460,8 @@ export function validate(resume: string, mcd: string, options: Options = {}): Re
   const all = `${cleaned}\n${extraCleaned}`;
   // A heading's parts must come from one MCD section; a certification's name,
   // issuer, and year from one bullet entry, so adjacent certs can't swap years.
-  const { sections: sourceSections, entries: sourceEntries } = scopes(all);
+  const { sections: sourceSections, entries: sourceEntries, rows: sourceRows } = scopes(all);
   const corpus = normalize(`${all}\n${expandParentheticals(all)}`);
-  const dateCorpus = normalize(canonDates(all));
   const numbers = collectNumbers(cleaned);
   // Each job-description number with the words of its sentence.
   const extraOccurrences = extraCleaned
@@ -541,11 +563,96 @@ export function validate(resume: string, mcd: string, options: Options = {}): Re
     else if (!inOneScope(parts, sourceSections)) flag("heading", text, line);
   };
 
-  const checkDate = (raw: string, line: number) => {
-    for (const part of stripLatex(raw).split(/\s*-\s*|\s+to\s+/).map((s) => s.trim()).filter(Boolean)) {
-      checked.dates++;
-      if (!containsTerm(dateCorpus, canonDates(part))) flag("date", part, line);
+  // A resume date range is checked against the career-doc entry it labels, not
+  // against every date in the document. Source scopes that can hold a date:
+  const dateScopes = [...sourceEntries, ...sourceRows, ...sourceSections.slice(1)];
+  const ancestorsOf = (s: Scope) =>
+    dateScopes.filter((a) => a !== s && a.start <= s.start && a.end >= s.end && (a.start < s.start || a.end > s.end));
+  // Texts a range may be found in. The entry whose own label and ancestors'
+  // labels name every part of the heading (employer, role) counts in full; each
+  // scope above it counts only for its own lines (a parent heading's tenure
+  // line), never for its other children, so a sibling role's dates stay out.
+  const identityOf = (labels: string[]) => labels.flatMap((label) => headingParts(stripLatex(label))).map(term);
+  const covers = (s: Scope, identity: string[]) => identity.every((p) => [s, ...ancestorsOf(s)].some((c) => containsTerm(c.label, p)));
+  // "now" or "current" in running text ("is now the standard", "- Present findings
+  // to the board", "Focus: current") does not make a role open-ended. A Present
+  // alias is the end of a range only when what comes before it is a date and a
+  // separator ("Mar 2019 - Present", "2019 through Current"), an end label
+  // ("**End:** Current"), or when it is the whole table cell ("| Present |"), and
+  // the word ends its phrase ("2012 to current Azure" is a sentence, not a range).
+  const OPEN_END_BEFORE = [
+    /\d{4}\s*(?:[-:|]|\b(?:to|through|thru|until|till))\s*$/,
+    /\b(?:end|ended|until|through|thru|to|till)\b[\s*_]*:[\s*_]*$/,
+  ];
+  const canonScope = (t: string) =>
+    canonDates(t.replace(/\b(present|current|now|today)\b/g, (m, _w, at: number, s: string) => {
+      const before = s.slice(s.lastIndexOf("¶", at) + 1, at); // this source line only
+      const after = s.slice(at + m.length);
+      const cell = /\|\s*$/.test(before) && /^\s*(?:\||$|¶)/.test(after);
+      // ...and it ends the phrase: "2012 to current Azure" is a sentence, not a range.
+      const ends = /^[\s*_]*(?:$|¶|[|),.;:(/·•-])/.test(after);
+      return cell || (ends && OPEN_END_BEFORE.some((re) => re.test(before))) ? "present" : `x${m}`;
+    }));
+  // `unique`: a role heading with no employer to bind to is checked against its
+  // title alone, so the title has to name exactly one career-document entry;
+  // "Engineer" at two employers could take either one's dates.
+  const dateTexts = (labels: string[], unique = false) => {
+    const identity = identityOf(labels);
+    if (!identity.length) return [];
+    let homes = dateScopes.filter((s) => identity.some((p) => containsTerm(s.label, p)) && covers(s, identity));
+    if (unique) {
+      const outer = homes.filter((h) => !homes.some((o) => o !== h && o.start <= h.start && o.end >= h.end));
+      if (outer.length !== 1) return [];
+      homes = outer;
+    }
+    return homes.flatMap((h) => [h.datedText, ...ancestorsOf(h).map((a) => a.datedOwn)].map((t) => normalize(canonScope(t))));
+  };
+  // A tenure on an employer heading may run from one role's start to another
+  // role's end ("Mar 2019 - Present" over an Engineer entry that ends in 2020
+  // and a Lead entry that is current). Accept it when the two endpoints sit in
+  // two different entries of that employer, neither inside the other. Both in
+  // one entry (a role given another role's dates) is still a mismatch.
+  const spansEntries = (employer: string[], wanted: string[]) => {
+    const identity = identityOf(employer);
+    if (!identity.length || wanted.length !== 2) return false;
+    const entries = dateScopes
+      .filter((s) => covers(s, identity))
+      .map((s) => ({ s, own: normalize(canonScope(s.datedOwn)) }));
+    const holding = (part: string) => entries.filter((e) => endpointsInOrder(e.own, [part]));
+    const inside = (a: Scope, b: Scope) => b.start <= a.start && b.end >= a.end;
+    return holding(wanted[0]).some((a) => holding(wanted[1]).some((b) => a.s !== b.s && !inside(a.s, b.s) && !inside(b.s, a.s)));
+  };
+  // "2019" matches "Mar 2019" in the source; every other endpoint must match whole.
+  const endpoint = (part: string) => (/^\d{4}$/.test(part) ? `(?:mo\\d{1,2} )?${part}` : escapeRegex(part));
+  // Every endpoint, in order, anywhere in the text: "September 2015 through
+  // February 2019", separate Start and End lines, or table cells all qualify.
+  const endpointsInOrder = (text: string, wanted: string[]) => {
+    let from = 0;
+    for (const part of wanted) {
+      const re = new RegExp(`(?<![a-z0-9])${endpoint(part)}(?![a-z0-9])`, "g");
+      re.lastIndex = from;
+      const m = re.exec(text);
+      if (!m) return false;
+      from = m.index + m[0].length;
     }
+    return true;
+  };
+  const DATE_SEPARATOR = /\s*-\s*|\s+(?:to|through|thru|until|till)\s+/i;
+  // `labels` name the entry the date belongs to; `fallback` is used when no
+  // career-doc entry carries all of them (the role is only mentioned in a body
+  // line, say), so the employer alone has to hold the dates.
+  const checkDate = (raw: string, labels: string[], fallback: string[], tenure: boolean, unbound: boolean, line: number) => {
+    const text = stripLatex(raw);
+    const parts = text.replace(/[‒-―]/g, "-").split(DATE_SEPARATOR).map((s) => s.trim()).filter(Boolean);
+    checked.dates += parts.length;
+    if (!parts.length) return;
+    const wanted = parts.map((part) => normalize(canonDates(part)));
+    let texts = dateTexts(labels, unbound);
+    if (!texts.length) texts = dateTexts(fallback);
+    if (texts.some((t) => endpointsInOrder(t, wanted))) return;
+    if (tenure && spansEntries(fallback, wanted)) return;
+    const missing = parts.filter((_, i) => !texts.some((t) => endpointsInOrder(t, [wanted[i]])));
+    for (const part of missing.length ? missing : [text]) flag("date", part, line);
   };
 
   const checkCert = (cert: string, line: number) => {
@@ -584,10 +691,40 @@ export function validate(resume: string, mcd: string, options: Options = {}): Re
   }
 
   // Employers, titles, degrees, and their dates, in any spacing or nesting.
-  const headings = ["headingBf", "headingIt", "heading"].flatMap((c) => findCommands(body, c, 2));
-  for (const h of headings) {
+  // A role heading belongs to the most recent employer heading in its section,
+  // wherever it sits after it; an employer heading is paired with the role
+  // heading that directly follows it (the usual two-line employer block).
+  const headings = ["headingBf", "headingIt", "heading"]
+    .flatMap((command) => findCommands(body, command, 2).map((h) => ({ ...h, command })))
+    .sort((a, b) => a.at - b.at);
+  const sectionStarts = ["section", "tinysection", "subsection"].flatMap((c) => findCommands(body, c, 1).map((s) => s.at));
+  let employer: { label: string; end: number } | undefined;
+  for (const [i, h] of headings.entries()) {
     checkHeading(h.args[0], at(h.at));
-    if (stripLatex(h.args[1])) checkDate(h.args[1], at(h.at));
+    let labels = [h.args[0]];
+    let fallback: string[] = [];
+    let unbound = false;
+    if (h.command === "headingBf") {
+      employer = { label: h.args[0], end: h.end };
+      fallback = [h.args[0]];
+      const next = headings[i + 1];
+      if (next?.command === "headingIt" && !body.slice(h.end, next.at).trim()) {
+        labels = [h.args[0], next.args[0]];
+      }
+    } else if (h.command === "headingIt") {
+      const next = headings[i + 1];
+      if (employer && !sectionStarts.some((s) => s > employer!.end && s < h.at)) {
+        labels = [h.args[0], employer.label];
+        fallback = [employer.label];
+      } else if (next?.command === "headingBf" && !body.slice(h.end, next.at).trim()) {
+        // Nothing to inherit: a title-first layout, the role heading directly above its employer's.
+        labels = [h.args[0], next.args[0]];
+        fallback = [next.args[0]];
+      } else {
+        unbound = true;
+      }
+    }
+    if (stripLatex(h.args[1])) checkDate(h.args[1], labels, fallback, h.command === "headingBf", unbound, at(h.at));
     blank(h.at, h.end);
   }
   // Client and sub-project titles inside a role are employer-class claims.
```

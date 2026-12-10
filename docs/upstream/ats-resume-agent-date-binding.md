# Upstream resume date binding

This patch targets `tools/validate.ts` from ats-resume-agent `v1.3.0` (`94b45005e19c6cf35ab09aaee872113708078600`), the revision pinned by jobhunter-framework.

The validator pairs adjacent `\headingBf` and `\headingIt` commands and looks up their labels in one Markdown entry. It checks both endpoints of a range in order and recognizes the existing month abbreviations, numeric months, and aliases for `Present`.

Save the diff below as `resume-date-binding.patch` and run these commands from the ats-resume-agent repository root.

```bash
git apply --check resume-date-binding.patch
git apply resume-date-binding.patch
bun test tools/date-binding.test.ts
```

```diff
diff --git a/tools/date-binding.test.ts b/tools/date-binding.test.ts
new file mode 100644
index 0000000..b4ed65d
--- /dev/null
+++ b/tools/date-binding.test.ts
@@ -0,0 +1,69 @@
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
+const findings = (careerDoc: string, ...headings: string[]) =>
+  validate(["\\begin{document}", ...headings, "\\end{document}"].join("\n"), careerDoc).findings;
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
diff --git a/tools/validate.ts b/tools/validate.ts
index 61bba06..65e44b3 100644
--- a/tools/validate.ts
+++ b/tools/validate.ts
@@ -377,6 +377,7 @@ function sentenceWords(text: string, index: number): Set<string> {
 interface Scope {
   start: number;
   end: number;
+  label: string;
   text: string;
 }

@@ -386,7 +387,11 @@ interface Scope {
 function scopes(text: string): { sections: Scope[]; entries: Scope[] } {
   const lines = text.split("\n");
   const indent = (l: string) => l.search(/\S/);
-  const make = (start: number, end: number) => ({ start, end, text: normalize(lines.slice(start, end).join(" ")) });
+  const make = (start: number, end: number) => ({
+    start, end,
+    label: normalize(lines[start] ?? ""),
+    text: normalize(lines.slice(start, end).join(" ")),
+  });
   const sections: Scope[] = [make(0, lines.length)];
   const entries: Scope[] = [];
   lines.forEach((line, i) => {
@@ -439,7 +444,6 @@ export function validate(resume: string, mcd: string, options: Options = {}): Re
   // issuer, and year from one bullet entry, so adjacent certs can't swap years.
   const { sections: sourceSections, entries: sourceEntries } = scopes(all);
   const corpus = normalize(`${all}\n${expandParentheticals(all)}`);
-  const dateCorpus = normalize(canonDates(all));
   const numbers = collectNumbers(cleaned);
   // Each job-description number with the words of its sentence.
   const extraOccurrences = extraCleaned
@@ -541,11 +545,33 @@ export function validate(resume: string, mcd: string, options: Options = {}): Re
     else if (!inOneScope(parts, sourceSections)) flag("heading", text, line);
   };

-  const checkDate = (raw: string, line: number) => {
-    for (const part of stripLatex(raw).split(/\s*-\s*|\s+to\s+/).map((s) => s.trim()).filter(Boolean)) {
-      checked.dates++;
-      if (!containsTerm(dateCorpus, canonDates(part))) flag("date", part, line);
+  const dateScopes = [...sourceEntries, ...sourceSections.slice(1)];
+  const checkDate = (raw: string, labels: string[], line: number) => {
+    const text = stripLatex(raw);
+    const parts = text.replace(/[‒-―]/g, "-").split(/\s*-\s*|\s+to\s+/i).map((s) => s.trim()).filter(Boolean);
+    checked.dates += parts.length;
+    if (!parts.length) return;
+
+    // A role label may be nested under an employer label. Only consider an
+    // entry if its own label and its ancestors identify the resume heading.
+    const identity = labels.flatMap((label) => headingParts(stripLatex(label))).map(term);
+    const homes = dateScopes.filter((scope) => identity.some((p) => containsTerm(scope.label, p)) &&
+      identity.every((p) => dateScopes.some((ancestor) =>
+        ancestor.start <= scope.start && ancestor.end >= scope.end && containsTerm(ancestor.label, p),
+      )),
+    );
+    const dates = homes.map((scope) => normalize(canonDates(scope.text)));
+    const wanted = parts.map((part) => normalize(canonDates(part)));
+    // Match both endpoints in order. A year-only heading may omit a source month.
+    if (wanted.length === 2) {
+      const endpoint = (part: string) => /^\d{4}$/.test(part) ? `(?:mo\\d{1,2} )?${part}` : escapeRegex(part);
+      const range = new RegExp(`(?<![a-z0-9])${endpoint(wanted[0])}(?:\\s*-\\s*| to )${endpoint(wanted[1])}(?![a-z0-9])`);
+      if (dates.some((corpus) => range.test(corpus))) return;
+    } else if (dates.some((corpus) => wanted.every((part) => containsTerm(corpus, part)))) {
+      return;
     }
+    const missing = parts.filter((_, i) => !dates.some((corpus) => containsTerm(corpus, wanted[i])));
+    for (const part of missing.length ? missing : [text]) flag("date", part, line);
   };

   const checkCert = (cert: string, line: number) => {
@@ -584,12 +610,23 @@ export function validate(resume: string, mcd: string, options: Options = {}): Re
   }

   // Employers, titles, degrees, and their dates, in any spacing or nesting.
-  const headings = ["headingBf", "headingIt", "heading"].flatMap((c) => findCommands(body, c, 2));
-  for (const h of headings) {
+  const headings = ["headingBf", "headingIt", "heading"]
+    .flatMap((command) => findCommands(body, command, 2).map((h) => ({ ...h, command })))
+    .sort((a, b) => a.at - b.at);
+  headings.forEach((h, i) => {
     checkHeading(h.args[0], at(h.at));
-    if (stripLatex(h.args[1])) checkDate(h.args[1], at(h.at));
+    const labels = [h.args[0]];
+    const previous = headings[i - 1];
+    const next = headings[i + 1];
+    if (h.command === "headingBf" && next?.command === "headingIt" && !body.slice(h.end, next.at).trim()) {
+      labels.push(next.args[0]);
+    }
+    if (h.command === "headingIt" && previous?.command === "headingBf" && !body.slice(previous.end, h.at).trim()) {
+      labels.push(previous.args[0]);
+    }
+    if (stripLatex(h.args[1])) checkDate(h.args[1], labels, at(h.at));
     blank(h.at, h.end);
-  }
+  });
   // Client and sub-project titles inside a role are employer-class claims.
   for (const t of findCommands(body, "itemTitle", 1)) {
     checkHeading(t.args[0].replace(/^\s*(client|customer|account|engagement)\s*:\s*/i, ""), at(t.at));
```

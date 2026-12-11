import { expect, test } from "bun:test";
import { gluedNumberFindings } from "./pdf-numbers";

const mcd = "Led a 32-bed telemetry unit. Used AWS EC2 and S3. Cut errors by 40% and precepted 18 nurses. Budget $1,200,000. Version 2.5.1 of the tool.";
const found = (text: string) => gluedNumberFindings(text, [mcd]).map((f) => f.token);

// Opus finding 1: the validator's NUMBER lookbehind skips a number glued to a letter or a comma.
test("a hidden letter glued to a number: the page reads 120, the extractor returns x120", () => {
  expect(found("Led a team of x120 nurses and cut costs by x45%")).toEqual(["x120", "x45"]);
});

test("a hidden comma: the page reads 120, the extractor returns 1,20", () => {
  expect(found("Led a team of 1,20 nurses")).toEqual(["1,20"]);
});

test("a hidden dot between digits: the extractor returns 1.2.0", () => {
  expect(found("Led 1.2.0 nurses")).toEqual(["1.2.0"]);
});

test("a glued token the career document contains whole is allowed", () => {
  expect(found("Used AWS EC2 and S3, plus ec2.")).toEqual([]);
  expect(found("Version 2.5.1 of the tool")).toEqual([]);
});

test("a glued token the career document only partly contains is refused (S3 is there, S35 and EC20 are not)", () => {
  expect(found("Used S35 and EC20")).toEqual(["S35", "EC20"]);
});

test("numbers the validator already reads are left to it", () => {
  expect(found("Cut errors by 999% and led 77 nurses, $9,999 and 12,345")).toEqual([]);
  expect(found("1,200,000 and 2020-2023")).toEqual([]);
});

test("a decimal with a comma group has its fraction checked", () => {
  expect(found("Budget $1,200,000.50")).toEqual(["1,200,000.50"]);
});

test("reports the line and the context", () => {
  const [f] = gluedNumberFindings("line one\nLed x120 nurses\n", [mcd]);
  expect(f).toMatchObject({ kind: "number", token: "x120", line: 2 });
  expect(f.context).toBe("Led x120 nurses");
});

test("the job description counts as a source for a cover letter", () => {
  expect(gluedNumberFindings("We use K8s daily", [mcd, "Kubernetes (K8s)"])).toEqual([]);
  expect(gluedNumberFindings("We use K8s daily", [mcd]).map((f) => f.token)).toEqual(["K8s"]);
});

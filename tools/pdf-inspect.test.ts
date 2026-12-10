import { describe, expect, test } from "bun:test";
import { deflateSync } from "node:zlib";
import { extractPdfText, scanPdfActions } from "./pdf-inspect";

// PDFs built by hand, so none of this needs a TeX installation (CI has none).

interface Body {
  dict: string;
  stream?: Buffer | string;
}
const pdf = (objs: (string | Body)[], trailer = "<< /Root 1 0 R >>") => {
  let out = "%PDF-1.5\n%\xE2\xE3\xCF\xD3\n";
  objs.forEach((o, i) => {
    const b: Body = typeof o === "string" ? { dict: o } : o;
    out += `${i + 1} 0 obj\n${b.dict}\n`;
    if (b.stream !== undefined) {
      const data = Buffer.isBuffer(b.stream) ? b.stream.toString("latin1") : b.stream;
      out += `stream\n${data}\nendstream\n`;
    }
    out += "endobj\n";
  });
  return Buffer.from(`${out}trailer\n${trailer}\n%%EOF\n`, "latin1");
};
const flate = (s: string) => deflateSync(Buffer.from(s, "latin1"));
const catalog = (extra = "") => `<< /Type /Catalog /Pages 2 0 R ${extra} >>`;
const pages = "<< /Type /Pages /Kids [3 0 R] /Count 1 >>";
const page = "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 100 100] >>";
const base = (extra = "") => [catalog(extra), pages, page];

/** A catalog object stored inside a compressed object stream, as pdfTeX does with \pdfobjcompresslevel. */
const withObjStm = (inner: string) => {
  const body = `${inner}\n`;
  const header = `1 0 `;
  const stream = flate(header + body);
  return pdf([{ dict: `<< /Type /ObjStm /N 1 /First ${header.length} /Filter /FlateDecode /Length ${stream.length} >>`, stream }, pages, page]);
};

describe("scanPdfActions: a clean file", () => {
  test("links to http, https, mailto and tel, and the hyperref opening view, pass", () => {
    const annot = (uri: string) => `<< /Type /Annot /Subtype /Link /Rect [0 0 1 1] /A << /Type /Action /S /URI /URI (${uri}) >> >>`;
    const bytes = pdf([
      catalog("/OpenAction 4 0 R /Names << /Dests 5 0 R >>"),
      pages,
      "<< /Type /Page /Parent 2 0 R /Annots [6 0 R 7 0 R 8 0 R 9 0 R] >>",
      "<< /S /GoTo /D [3 0 R /Fit] >>",
      "<< /Limits [(a) (b)] /Names [(a) 10 0 R] >>",
      annot("https://example.com/a"), annot("http://example.com"), annot("mailto:a@example.com"), annot("tel:5550142"),
      "<< /Type /Font /BaseFont /AABCDE+Charter /Subtype /Type1 /FontDescriptor << /FontName /AA#42CDE+Charter >> >>",
    ]);
    expect(scanPdfActions(bytes)).toEqual([]);
  });

  test("a font subset tag that starts with AA or JS, and a string that holds /JS, are not names", () => {
    const bytes = pdf([
      ...base(),
      "<< /Type /Font /BaseFont /AAJSXX+Charter /Subtype /Type1 >>",
      "<< /Title (see /JavaScript and /Launch and /AA here) >>",
    ]);
    expect(scanPdfActions(bytes)).toEqual([]);
  });

  test("binary stream data is never searched for names", () => {
    const junk = Buffer.from("/JavaScript /Launch /OpenAction /AA /EmbeddedFile obj endobj stream", "latin1");
    expect(scanPdfActions(pdf([...base(), { dict: `<< /Length ${junk.length} /Length1 5 >>`, stream: junk }]))).toEqual([]);
  });
});

describe("scanPdfActions: things that must be refused", () => {
  test.each([
    ["OpenAction JavaScript", catalog("/OpenAction << /S /JavaScript /JS (app.alert(1)) >>"), "OpenAction"],
    ["the same, with the name written as /Java#53cript", catalog("/OpenAction << /S /Java#53cript /J#53 (x) >>"), "JavaScript"],
    ["OpenAction by reference to a Launch action", catalog("/OpenAction 4 0 R"), "OpenAction"],
    ["a document-level additional action", catalog("/AA << /WC << /S /JavaScript /JS (x) >> >>"), "AA"],
    ["an embedded file", catalog("/Names << /EmbeddedFiles << /Names [(a) 5 0 R] >> >>"), "EmbeddedFiles"],
    ["a form", catalog("/AcroForm << /Fields [] >>"), "AcroForm"],
  ])("%s", (_, cat, name) => {
    const found = scanPdfActions(pdf([cat, pages, page, "<< /S /Launch /F (calc.exe) >>"]));
    expect(found.some((f) => f.includes(`/${name}`))).toBe(true);
  });

  test.each([
    ["Launch", "<< /Type /Annot /Subtype /Link /A << /S /Launch /F (calc.exe) >> >>", "Launch"],
    ["SubmitForm", "<< /Type /Annot /Subtype /Link /A << /S /SubmitForm /F (http://x) >> >>", "SubmitForm"],
    ["GoToR", "<< /Type /Annot /Subtype /Link /A << /S /GoToR /F (x.pdf) >> >>", "GoToR"],
    ["an annotation's additional action", "<< /Type /Annot /Subtype /Link /AA << /E << /S /URI /URI (http://x) >> >> >>", "AA"],
    ["an EmbeddedFile stream", "<< /Type /EmbeddedFile /Length 0 >>", "EmbeddedFile"],
  ])("%s in an annotation or object", (_, obj, name) => {
    const found = scanPdfActions(pdf([...base(), obj]));
    expect(found.some((f) => f.includes(`/${name}`))).toBe(true);
  });

  test.each([
    ["javascript:", "javascript:alert(1)"],
    ["file:", "file:///C:/Windows/system32/calc.exe"],
    ["a relative path", "../../x"],
    ["ftp:", "ftp://example.com"],
  ])("a link to %s", (_, uri) => {
    const found = scanPdfActions(pdf([...base(), `<< /Type /Annot /Subtype /Link /A << /S /URI /URI (${uri}) >> >>`]));
    expect(found.some((f) => f.includes("not http, https, mailto or tel"))).toBe(true);
  });

  test("a URI action that is not inside a link annotation (a beacon on open)", () => {
    const found = scanPdfActions(pdf([...base(), "<< /S /URI /URI (https://example.com/beacon) >>"]));
    expect(found.some((f) => f.includes("outside a link annotation"))).toBe(true);
  });

  test("the trailer is scanned too", () => {
    const found = scanPdfActions(pdf(base(), "<< /Root 1 0 R /Encrypt 9 0 R >>"));
    expect(found.some((f) => f.includes("/Encrypt"))).toBe(true);
  });

  test("a payload inside a compressed object stream is found", () => {
    const found = scanPdfActions(withObjStm(catalog("/OpenAction << /S /JavaScript /JS (x) >>")));
    expect(found.some((f) => f.includes("/JavaScript"))).toBe(true);
    // The same stream without the payload is clean, so the finding comes from inside it.
    expect(scanPdfActions(withObjStm(catalog("/PageMode /UseOutlines")))).toEqual([]);
  });
});

describe("scanPdfActions: fails closed on what it cannot read", () => {
  test("not a PDF", () => {
    expect(scanPdfActions(Buffer.from("hello"))[0]).toContain("not a PDF");
  });

  test("an object stream with a filter it does not support", () => {
    const bytes = pdf([...base(), { dict: "<< /Type /ObjStm /N 1 /First 4 /Filter /LZWDecode >>", stream: "xxxx" }]);
    expect(scanPdfActions(bytes).some((f) => f.includes("unsupported filter"))).toBe(true);
  });

  test("an object stream that does not inflate", () => {
    const bytes = pdf([...base(), { dict: "<< /Type /ObjStm /N 1 /First 4 /Filter /FlateDecode >>", stream: "not zlib data" }]);
    expect(scanPdfActions(bytes).some((f) => f.includes("cannot inflate"))).toBe(true);
  });

  test("a stream with no endstream", () => {
    const bytes = Buffer.from("%PDF-1.5\n1 0 obj\n<< /Length 5 >>\nstream\nabcde", "latin1");
    expect(scanPdfActions(bytes).some((f) => f.includes("endstream"))).toBe(true);
  });
});

describe("extractPdfText", () => {
  // Font /F1 maps its codes through a ToUnicode CMap; /F2 has none (plain codes).
  const cmap = [
    "/CIDInit /ProcSet findresource begin 12 dict begin begincmap",
    "2 beginbfchar <01> <0031> <02> <0066006900> endbfchar",
    "1 beginbfrange <41> <43> <0061> endbfrange",
    "endcmap end end",
  ].join("\n");
  const content = [
    "BT /F1 10 Tf 72 700 Td [(\\001\\001)-20(AB)] TJ 0 -12 Td (C) Tj ET",
    "BT /F2 10 Tf 72 680 Td [(Led )-300(a team of 9)] TJ ET",
  ].join("\n");
  const objs = (c: Buffer | string, cm: Buffer | string) => [
    catalog(),
    pages,
    "<< /Type /Page /Parent 2 0 R /Contents 5 0 R /Resources << /Font << /F1 4 0 R /F2 7 0 R >> >> >>",
    "<< /Type /Font /Subtype /Type1 /BaseFont /X /ToUnicode 6 0 R >>",
    { dict: `<< /Filter /FlateDecode /Length ${(c as Buffer).length ?? 0} >>`, stream: c },
    { dict: `<< /Filter /FlateDecode /Length ${(cm as Buffer).length ?? 0} >>`, stream: cm },
    "<< /Type /Font /Subtype /Type1 /BaseFont /Y >>",
  ];

  test("decodes strings through ToUnicode, spaces a wide kern, and keeps plain codes", () => {
    const { text, errors } = extractPdfText(pdf(objs(flate(content), flate(cmap))));
    expect(errors).toEqual([]);
    expect(text).toContain("11ab"); // codes 1, 1 -> "1" "1"; a -20 kern is no space; 41, 42 -> a, b
    expect(text).toContain("c"); // 0x43 -> 0x63 by the bfrange
    expect(text).toContain("Led a team of 9"); // -300 kern is a word space
  });

  test("shows a computed digit as the reader sees it, not as the source spells it", () => {
    const shown = "BT /F1 10 Tf 72 700 Td (\\001) Tj ET";
    const { text } = extractPdfText(pdf(objs(flate(shown), flate(cmap))));
    expect(text.trim()).toBe("1");
  });

  test("a normal line step is a line break and a wide gap is a blank line (the validator's letter-date rule needs it)", () => {
    const lines = "BT /F2 10 Tf 72 700 Td (one) Tj 0 -12 Td (two) Tj 0 -40 Td (three) Tj 30 0 Td (four) Tj ET";
    const { text } = extractPdfText(pdf(objs(flate(lines), flate(cmap))));
    expect(text.trim()).toBe("one\ntwo\n\nthree four");
  });

  test("a code the font's map does not cover shows as U+FFFD, never as a guess", () => {
    const { text } = extractPdfText(pdf(objs(flate("BT /F1 10 Tf (\\200) Tj ET"), flate(cmap))));
    expect(text.trim()).toBe("\uFFFD");
  });

  test("reports an unreadable content stream instead of skipping it", () => {
    const bytes = pdf(objs(Buffer.from("garbage"), flate(cmap)));
    expect(extractPdfText(bytes).errors.some((e) => e.includes("cannot inflate"))).toBe(true);
  });
});

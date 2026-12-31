/**
 * This guard checks text for the ordinary ways of writing a glyph. It is
 * not a parser. It favours a visible false report over a silent miss.
 * Code review covers these limits.
 *
 * - The guard misses glyphs supplied through CSS custom properties.
 * - It misses calls written as String["fromCodePoint"] or String["fromCharCode"].
 * - An unknown expression counts as text, so it can supply an arrow operand
 *   even when it renders nothing.
 * - A code-point call with numeric literals counts as text beside an arrow
 *   even when it renders punctuation.
 * - No text crosses an element boundary. The guard reports arrows inside
 *   nested markup or beside an element when the words they need lie across
 *   that boundary, as in `<span>Source <strong>→</strong> Destination</span>`
 *   and `<span><b>Source</b> → x</span>`.
 * - The guard reports a CSS prose arrow split across adjacent content strings.
 */
import { readdirSync, readFileSync } from "fs";
import { sep } from "node:path";
import { inflateSync } from "node:zlib";
import postcss from "postcss";
import valueParser from "postcss-value-parser";
import ts from "typescript";
import { expect, it } from "vitest";

function readCmap(file: string): Buffer {
  const woff = readFileSync(file);
  if (woff.toString("ascii", 0, 4) !== "wOFF") throw new Error(`Expected WOFF1 in ${file}`);
  const tables = woff.readUInt16BE(12);
  for (let i = 0; i < tables; i++) {
    const entry = 44 + 20 * i;
    if (woff.toString("ascii", entry, entry + 4) !== "cmap") continue;
    const offset = woff.readUInt32BE(entry + 4);
    const length = woff.readUInt32BE(entry + 8);
    const bytes = woff.subarray(offset, offset + length);
    return length === woff.readUInt32BE(entry + 12) ? bytes : inflateSync(bytes);
  }
  throw new Error(`Missing cmap in ${file}`);
}

function addFormat4(table: Buffer, chars: Set<string>): void {
  // Parallel segment arrays. Each range offset is relative to its own word.
  const count = table.readUInt16BE(6) / 2;
  for (let i = 0; i < count; i++) {
    const end = table.readUInt16BE(14 + 2 * i);
    const startPos = 16 + 2 * count + 2 * i;
    const start = table.readUInt16BE(startPos);
    const delta = table.readInt16BE(startPos + 2 * count);
    const rangePos = startPos + 4 * count;
    const range = table.readUInt16BE(rangePos);
    for (let code = start; code <= end; code++) {
      const glyph = range === 0 ? code : table.readUInt16BE(rangePos + range + 2 * (code - start));
      if (range !== 0 && glyph === 0) continue;
      if (((glyph + delta) & 0xffff) !== 0) chars.add(String.fromCodePoint(code));
    }
  }
}

function addFormat12(table: Buffer, chars: Set<string>): void {
  const groups = table.readUInt32BE(12);
  for (let i = 0; i < groups; i++) {
    const pos = 16 + i * 12;
    const start = table.readUInt32BE(pos);
    const end = table.readUInt32BE(pos + 4);
    const firstGlyph = table.readUInt32BE(pos + 8);
    for (let code = start; code <= end; code++) {
      if (code !== start || firstGlyph !== 0) chars.add(String.fromCodePoint(code));
    }
  }
}

function fontCharacters(file: string): Set<string> {
  const cmap = readCmap(file);
  const chars = new Set<string>();
  const records = cmap.readUInt16BE(2);
  for (let i = 0; i < records; i++) {
    const pos = 4 + i * 8;
    const platform = cmap.readUInt16BE(pos);
    const encoding = cmap.readUInt16BE(pos + 2);
    if (platform !== 0 && !(platform === 3 && (encoding === 1 || encoding === 10))) continue;
    const table = cmap.subarray(cmap.readUInt32BE(pos + 4));
    const format = table.readUInt16BE(0);
    if (format === 4) addFormat4(table, chars);
    if (format === 12) addFormat12(table, chars);
  }
  if (!chars.size) throw new Error(`No Unicode format 4 or 12 mappings in ${file}`);
  return chars;
}

function sansCoverage(): Set<string> {
  const sans = new Set<string>();
  postcss.parse(readFileSync("src/styles/tokens.css", "utf8")).walkDecls("--font-sans", ({ value }) => {
    for (const name of postcss.list.comma(value)) {
      sans.add(name.replace(/["']/g, "").toLowerCase().replace(/\s+/g, "-"));
    }
  });

  const families = new Map<string, Set<string>[]>();
  postcss.parse(readFileSync("src/styles/fonts.css", "utf8")).walkAtRules("import", ({ params }) => {
    const match = /^["']@fontsource\/([^/]+)\/([\w-]+)-(\d+)\.css["']$/.exec(params);
    if (!match) throw new Error(`Unsupported font import ${params}`);
    const [, family, subset, weight] = match;
    if (!sans.has(family)) return;
    const weights = families.get(family) ?? [];
    weights.push(fontCharacters(`node_modules/@fontsource/${family}/files/${family}-${subset}-${weight}-normal.woff`));
    families.set(family, weights);
  });

  if (!families.size) throw new Error("No bundled --font-sans imports");
  return familyCoverage(families.values());
}

function familyCoverage(families: Iterable<Set<string>[]>): Set<string> {
  const result = new Set<string>();
  for (const weights of families) {
    for (const char of weights[0]) {
      if (weights.every((font) => font.has(char))) result.add(char);
    }
  }
  return result;
}

const covered = sansCoverage();

function decodeCss(text: string): string {
  // A hex escape consumes one optional space. Escaped newlines disappear.
  return text.replace(/\\(?:([0-9a-f]{1,6})(?:\r\n|[ \t\n\r\f])?|\r\n|[\n\r\f]|(.))/gi,
    (_, hex, simple) => {
      if (!hex) return simple ?? "";
      const code = parseInt(hex, 16);
      return code === 0 || code > 0x10ffff || (code >= 0xd800 && code <= 0xdfff)
        ? "\ufffd" : String.fromCodePoint(code);
    });
}

function uncoveredGlyphs(file: string, source: string): string[] {
  const hits: string[] = [];
  const letterOrNumber = /[\p{L}\p{N}]/u;

  function check(text: string, line: number, before = "", after = ""): void {
    let offset = 0;
    for (const char of text) {
      const start = offset;
      offset += char.length;
      // Controls such as line breaks and NUL separators draw no glyph.
      if (covered.has(char) || /\p{Cc}/u.test(char)) continue;
      if (char === "→") {
        const left = before + text.slice(0, start);
        const right = text.slice(offset) + after;
        if (letterOrNumber.test(left.slice(left.lastIndexOf("→") + 1))
          && letterOrNumber.test(right.split("→", 1)[0])) continue;
      }
      hits.push(`${file}:${line} ${char}`);
    }
  }

  if (file.endsWith(".css")) {
    postcss.parse(source, { from: file }).walkDecls(/^content$/i, (decl) => {
      valueParser(decl.value).walk((part) => {
        if (part.type === "function" && part.value === "url") return false;
        if (part.type === "string") check(decodeCss(part.value), decl.source!.start!.line);
      });
    });
    return hits;
  }

  const tree = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true);
  const decoder = document.createElement("textarea");

  function literal(node: ts.Node): string | undefined {
    if (!ts.isJsxText(node) && !ts.isStringLiteral(node) && !ts.isTemplateLiteralToken(node)) return;
    if ((ts.isJsxText(node) || ts.isJsxAttribute(node.parent)) && node.text.includes("&")) {
      decoder.innerHTML = node.text;
      return decoder.value;
    }
    return node.text;
  }

  // A choice supplies text only if both alternatives supply it.
  function alternatives(first: ts.Node, second: ts.Node): string {
    return letterOrNumber.test(operand(first, "")) && letterOrNumber.test(operand(second, "")) ? "x" : "";
  }

  function operand(node: ts.Node, unknownText = "x"): string {
    if (ts.isJsxExpression(node)) return node.expression ? operand(node.expression, unknownText) : "";
    if (ts.isJsxFragment(node)) {
      return node.children.map((child) => operand(child, unknownText)).join("");
    }
    if (ts.isJsxElement(node) || ts.isJsxSelfClosingElement(node)) return "";
    if (ts.isParenthesizedExpression(node)) return operand(node.expression, unknownText);
    if (ts.isIdentifier(node) && node.text === "undefined") return "";
    if (node.kind === ts.SyntaxKind.NullKeyword || node.kind === ts.SyntaxKind.FalseKeyword
      || node.kind === ts.SyntaxKind.TrueKeyword) return "";
    if (ts.isNumericLiteral(node)) return node.text;
    if (ts.isConditionalExpression(node)) return alternatives(node.whenTrue, node.whenFalse);
    if (ts.isBinaryExpression(node)) {
      const operator = node.operatorToken.kind;
      if (operator === ts.SyntaxKind.AmpersandAmpersandToken) return "";
      if (operator === ts.SyntaxKind.QuestionQuestionToken || operator === ts.SyntaxKind.BarBarToken) {
        return alternatives(node.left, node.right);
      }
    }
    return literal(node) ?? unknownText;
  }

  function sequence(parts: readonly ts.Node[], before = "", after = ""): void {
    const text = parts.map((part) => operand(part));
    const context = before + text.join("") + after;
    let offset = before.length;
    for (let i = 0; i < parts.length; i++) {
      const end = offset + text[i].length;
      visit(parts[i], context.slice(0, offset), context.slice(end));
      offset = end;
    }
  }

  function visit(node: ts.Node, before = "", after = ""): void {
    const text = literal(node);
    if (text !== undefined) {
      check(text, tree.getLineAndCharacterOfPosition(node.getStart(tree)).line + 1, before, after);
      return;
    }
    if (ts.isJsxElement(node) || ts.isJsxFragment(node)) {
      if (ts.isJsxElement(node)) visit(node.openingElement);
      sequence(node.children);
      return;
    }
    if (ts.isJsxExpression(node) || ts.isParenthesizedExpression(node)) {
      if (node.expression) visit(node.expression, before, after);
      return;
    }
    if (ts.isConditionalExpression(node)) {
      visit(node.condition);
      visit(node.whenTrue, before, after);
      visit(node.whenFalse, before, after);
      return;
    }
    if (ts.isTemplateExpression(node)) {
      sequence([node.head, ...node.templateSpans.flatMap((span) => [span.expression, span.literal])], before, after);
      return;
    }
    if (ts.isCallExpression(node) && ts.isPropertyAccessExpression(node.expression)) {
      const { expression, name } = node.expression;
      const method = name.text;
      if (ts.isIdentifier(expression) && expression.text === "String"
        && (method === "fromCodePoint" || method === "fromCharCode")) {
        const line = tree.getLineAndCharacterOfPosition(node.getStart(tree)).line + 1;
        const args = [...node.arguments];
        if (args.every(ts.isNumericLiteral)) {
          check(String[method](...args.map((arg) => Number(arg.text))), line, before, after);
        } else {
          hits.push(`${file}:${line} use numeric literals for String.${method}`);
        }
      }
    }
    ts.forEachChild(node, (child) => visit(child));
  }

  visit(tree);
  return hits;
}

it("checks coverage across every weight of either bundled sans family", () => {
  expect(covered.has("A")).toBe(true);
  expect(covered.has("✎")).toBe(false);
  // Only Instrument Sans has Ă and only Inter has ¼ in the bundled subsets.
  expect(covered.has("Ă")).toBe(true);
  expect(covered.has("¼")).toBe(true);
  // Complementary gaps in two families do not provide a complete set of weights.
  expect(familyCoverage([
    [new Set("AX"), new Set("A")],
    [new Set("B"), new Set("BX")],
  ])).toEqual(new Set("AB"));
});

it("flags uncovered JSX, strings, template segments, entities and escapes", () => {
  for (const source of [
    "<span>★</span>",
    'const label = "★";',
    'const label = `${name} ★`;',
    "<span>&#9733;</span>",
    '<span title="&#x2605;" />',
    'const label = "\\u2605";',
  ]) {
    expect(uncoveredGlyphs("control.tsx", source), source).toEqual(["control.tsx:1 ★"]);
  }
  expect(uncoveredGlyphs("control.ts", '// ✎\nconst text = "× ↑ ↓ — – …";')).toEqual([]);
});

it("requires operands on both sides of a prose arrow", () => {
  for (const source of [
    '"→"',
    '"Next →"',
    '"→ Next"',
    '`${label} →`',
    '`→ ${label}`',
    "<span>→</span>",
    "<span>Source <strong>→</strong></span>",
    "<span><strong>→</strong> Destination</span>",
    "<span>Source <strong>→</strong> Destination</span>",
    "<span><b>Source</b> → Destination</span>",
    "<span>{label} →</span>",
    "<span>→ {/* comment */}</span>",
    "<span>{label} → {/* comment */}</span>",
    '<span>{label}{" → "}{" "}</span>',
    "<span>{label} → <em /></span>",
    "<button>Next → {undefined}</button>",
    "<button>Next → {null}</button>",
    "<button>Next → {true}</button>",
    "<button>Next → {false}</button>",
    "<button>Next → {enabled && <span>Details</span>}</button>",
    "<button>Next → {label ?? fallback}</button>",
    '<button>Next → {label ?? ""}</button>',
    '<button>{"" ?? label} → Details</button>',
    '<button>Next → {label || ""}</button>',
    '<button>Next → {enabled ? "Details" : null}</button>',
    "<button>[→]</button>",
    "<button>Next → ...</button>",
    "<button>... → Details</button>",
    "<div><Button>Next →</Button><Button>Cancel</Button></div>",
    "<div><button>Next →</button><button>Cancel</button></div>",
    "<div><Button>Back</Button><Button>→</Button><Button>Next</Button></div>",
    "<span>Next → <Button>Cancel</Button></span>",
    "<span><Button>Back</Button> → Next</span>",
    "<div><span>Next →</span><Button>Cancel</Button><span>Help</span></div>",
  ]) {
    expect(uncoveredGlyphs("control.tsx", source), source).toEqual(["control.tsx:1 →"]);
  }
  for (const source of [
    '"a → b"',
    '"(Ă) → 42"',
    '<span>{0} → {enabled ? "Details" : "Summary"}</span>',
    '`${a} → ${b}`',
    "<span>{source} → {target}</span>",
    '<span>{source}{" → "}{target}</span>',
    '<span>{start}{done ? ` → ${end}` : ""}</span>',
  ]) {
    expect(uncoveredGlyphs("control.tsx", source), source).toEqual([]);
  }
});

it("decodes literal and escaped CSS content", () => {
  const css = '/* ✎ */ .a { color: red; }\n.b::after { content: "★" "\\270e " "\\01f680"; }';
  expect(uncoveredGlyphs("control.css", css)).toEqual([
    "control.css:2 ★", "control.css:2 ✎", "control.css:2 🚀",
  ]);
  expect(uncoveredGlyphs("control.css", '.a::before { content: "\\41 B"; }')).toEqual([]);
});

it("checks code point and character code calls and requires numeric literals", () => {
  for (const method of ["fromCharCode", "fromCodePoint"]) {
    const call = `String.${method}`;
    expect(uncoveredGlyphs("control.ts", `${call}(65, 0x270e)`)).toEqual(["control.ts:1 ✎"]);
    expect(uncoveredGlyphs("control.ts", `${call}(65, code)`)).toEqual([
      `control.ts:1 use numeric literals for ${call}`,
    ]);
  }
  expect(uncoveredGlyphs("control.ts", "String.fromCodePoint(0x1f680)")).toEqual(["control.ts:1 🚀"]);
});

it("uses SVG icons for glyphs outside the bundled fonts", () => {
  const files = readdirSync("src", { recursive: true, encoding: "utf8" })
    .map((file) => file.split(sep).join("/"))
    .filter((file) => file.endsWith(".css") || (/\.tsx?$/.test(file) && !/\.test\.tsx?$/.test(file)));
  expect(files).toContain("components/ui/Icon.tsx");
  expect(files).toContain("styles/fonts.css");
  const hits = files.flatMap((file) => uncoveredGlyphs(file, readFileSync(`src/${file}`, "utf8")));
  expect(hits).toEqual([]);
});

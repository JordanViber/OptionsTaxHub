import fs from "node:fs";
import path from "node:path";

const FORBIDDEN = ["ready for your CPA", "CPA-ready"];
const PREVIEW_FORBIDDEN = [
  "sell instructions",
  "what to wait on",
  "harvest instructions",
  "Unlock harvest plan",
  "Harvest plan is in the $49 packet",
  "Harvest preview",
];
const SCAN_ROOTS = ["app", "lib"];
const SCAN_EXTENSIONS = new Set([".ts", ".tsx", ".js", ".jsx"]);

function collectSourceFiles(dir: string): string[] {
  const entries = fs.readdirSync(dir, { withFileTypes: true });
  const files: string[] = [];
  for (const entry of entries) {
    const fullPath = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      files.push(...collectSourceFiles(fullPath));
      continue;
    }
    if (SCAN_EXTENSIONS.has(path.extname(entry.name))) {
      files.push(fullPath);
    }
  }
  return files;
}

describe("DIY checkout copy", () => {
  it("keeps CPA packet phrases out of app and lib strings", () => {
    const clientRoot = path.resolve(__dirname, "../..");
    const hits: string[] = [];
    for (const root of SCAN_ROOTS) {
      for (const file of collectSourceFiles(path.join(clientRoot, root))) {
        const text = fs.readFileSync(file, "utf8").toLowerCase();
        for (const phrase of FORBIDDEN) {
          if (text.includes(phrase.toLowerCase())) {
            hits.push(`${path.relative(clientRoot, file)}: ${phrase}`);
          }
        }
      }
    }
    expect(hits).toEqual([]);
  });

  it("keeps removed sell and harvest preview phrases out of app and lib strings", () => {
    const clientRoot = path.resolve(__dirname, "../..");
    const hits: string[] = [];
    for (const root of SCAN_ROOTS) {
      for (const file of collectSourceFiles(path.join(clientRoot, root))) {
        const text = fs.readFileSync(file, "utf8").toLowerCase();
        for (const phrase of PREVIEW_FORBIDDEN) {
          if (text.includes(phrase.toLowerCase())) {
            hits.push(`${path.relative(clientRoot, file)}: ${phrase}`);
          }
        }
      }
    }
    expect(hits).toEqual([]);
  });
});

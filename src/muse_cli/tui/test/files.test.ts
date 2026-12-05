import { expect, test } from "bun:test"
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { atToken, listFiles, matchFiles } from "../src/files"

test("atToken finds an @token before the cursor", () => {
  expect(atToken("look @src/fo", 12)).toEqual({ start: 5, end: 12, query: "src/fo" })
  expect(atToken("@a b", 4)).toBeNull()
  expect(atToken("mail a@b", 8)).toBeNull()
  expect(atToken("看看@README", 9)).toEqual({ start: 2, end: 9, query: "README" })
  expect(atToken("x @a", 4)).toEqual({ start: 2, end: 4, query: "a" })
})

test("listFiles skips heavy directories and matchFiles fuzzy-matches", () => {
  const dir = mkdtempSync(join(tmpdir(), "muse-files-"))
  try {
    mkdirSync(join(dir, "src"))
    mkdirSync(join(dir, "node_modules"))
    writeFileSync(join(dir, "a.txt"), "")
    writeFileSync(join(dir, "src", "b.ts"), "")
    writeFileSync(join(dir, "node_modules", "skip.js"), "")
    const files = listFiles(dir)
    const rels = files.map((f) => f.rel)
    expect(rels).toContain(join("src", "b.ts"))
    expect(rels).toContain("a.txt")
    expect(rels).not.toContain(join("node_modules", "skip.js"))
    expect(files.find((f) => f.rel === join("src", "b.ts"))!.abs).toBe(join(dir, "src", "b.ts"))
    expect(matchFiles(files, "b").map((f) => f.rel)).toContain(join("src", "b.ts"))
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

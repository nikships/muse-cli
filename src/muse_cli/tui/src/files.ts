import { readdirSync } from "node:fs"
import { join, relative, resolve } from "node:path"
import { fuzzyScore } from "./format"

export type LocalFile = { rel: string; abs: string }

// Heavy directories that never hold the file someone means to reference.
const SKIP = new Set([".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", ".next", ".cache", "target"])

// shortcut: one bounded scan per menu opening, 4000 files and 8 levels deep;
// add paging or an fs watcher if repositories this large become common.
export function listFiles(root = process.cwd(), limit = 4000, maxDepth = 8): LocalFile[] {
  const base = resolve(root)
  const out: LocalFile[] = []
  const walk = (dir: string, depth: number) => {
    if (out.length >= limit || depth > maxDepth) return
    let entries
    try {
      entries = readdirSync(dir, { withFileTypes: true })
    } catch {
      return
    }
    for (const e of entries) {
      if (out.length >= limit) return
      if (e.isDirectory()) {
        if (!SKIP.has(e.name)) walk(join(dir, e.name), depth + 1)
      } else if (e.isFile()) {
        const abs = join(dir, e.name)
        out.push({ rel: relative(base, abs), abs })
      }
    }
  }
  walk(base, 0)
  return out.sort((a, b) => a.rel.localeCompare(b.rel))
}

export function matchFiles(files: LocalFile[], query: string, limit = 50): LocalFile[] {
  if (!query) return files.slice(0, limit)
  return files
    .map((f) => ({ f, s: fuzzyScore(query, f.rel) }))
    .filter((x) => x.s >= 0)
    .sort((a, b) => b.s - a.s || a.f.rel.length - b.f.rel.length || a.f.rel.localeCompare(b.f.rel))
    .slice(0, limit)
    .map((x) => x.f)
}

// The `@token` the cursor sits in, if any. `cursor` is a UTF-16 index.
export function atToken(text: string, cursor: number): { start: number; end: number; query: string } | null {
  const upto = text.slice(0, cursor)
  const start = upto.lastIndexOf("@")
  if (start < 0) return null
  // Leave emails alone, but allow `看下@file` and `(@file` (the @ starts a token).
  if (start > 0 && /[A-Za-z0-9._%+-]/.test(text[start - 1]!)) return null
  const query = text.slice(start + 1, cursor)
  if (/\s/.test(query)) return null
  let end = cursor
  while (end < text.length && !/\s/.test(text[end]!)) end++
  return { start, end, query }
}

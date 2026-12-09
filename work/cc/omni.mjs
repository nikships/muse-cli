// One Omni turn. First turn uploads the source clip and passes Jolly refs;
// later turns refine with previous_interaction_id. The key comes only from
// the environment (workspace secret) and is never written anywhere.
import fs from "node:fs"
import path from "node:path"
import { createRequire } from "node:module"
const require = createRequire("/home/runner/workspace/.local/custom_skills/nano-banana-parallax/scripts/package.json")
const { GoogleGenAI } = require("@google/genai")

const args = Object.fromEntries(
  process.argv.slice(2).reduce((acc, a, i, arr) => (a.startsWith("--") ? [...acc, [a.slice(2), arr[i + 1]]] : acc), []),
)
const out = args.out
const prompt = args.prompt
if (!out || !prompt) throw new Error("--out and --prompt required")
const ai = new GoogleGenAI({ apiKey: process.env.GEMINI_API_KEY, apiVersion: "v1beta" })
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

async function uploadAndWait(file, mimeType) {
  let f = await ai.files.upload({ file, config: { mimeType } })
  while (f.state === "PROCESSING") {
    await sleep(4000)
    f = await ai.files.get({ name: f.name })
  }
  if (f.state === "FAILED") throw new Error(`upload failed: ${file}`)
  return f
}

const params = { model: "gemini-omni-1.2-flash", response_format: { type: "video", resolution: args.res || "720p", aspect_ratio: "16:9", delivery: "uri" }, store: true }
if (args.prev) {
  params.previous_interaction_id = args.prev
  params.input = prompt
} else {
  const input = []
  if (args.video) {
    const v = await uploadAndWait(args.video, "video/mp4")
    console.log("video uploaded", v.uri)
    input.push({ type: "video", uri: v.uri })
  }
  for (const img of (args.refs || "").split(",").filter(Boolean)) {
    const data = fs.readFileSync(img).toString("base64")
    input.push({ type: "image", data, mime_type: img.endsWith(".png") ? "image/png" : "image/jpeg" })
  }
  input.push({ type: "text", text: prompt })
  params.input = input
}
if (args.duration) params.response_format.duration = args.duration

const t0 = Date.now()
const it = await ai.interactions.create(params)
console.log("interaction", it.id, "status", it.status, `${((Date.now() - t0) / 1000).toFixed(0)}s`)
const meta = JSON.parse(JSON.stringify(it, (k, v) => (k === "data" && typeof v === "string" && v.length > 200 ? `<${v.length} b64>` : v)))
fs.writeFileSync(out.replace(/\.mp4$/, ".json"), JSON.stringify(meta, null, 2))
let video = it.output_video
if (!video) {
  for (const s of it.steps || it.outputs || []) {
    for (const c of s.content || [s]) if (c?.type === "video") video = c
  }
}
if (!video) throw new Error("no video in response; see json")
if (video.data) {
  fs.writeFileSync(out, Buffer.from(video.data, "base64"))
} else if (video.uri) {
  const name = video.uri.split("/files/")[1]?.split(/[?:]/)[0] || video.uri.split("/").pop()
  for (let i = 0; i < 120; i++) {
    const f = await ai.files.get({ name: `files/${name}` })
    if (f.state === "ACTIVE") break
    if (f.state === "FAILED") throw new Error("generation file failed")
    await sleep(5000)
  }
  await ai.files.download({ file: video.uri, downloadPath: out })
  await sleep(1500)
}
console.log("saved", out, fs.existsSync(out) ? fs.statSync(out).size : "missing")
console.log("ID", it.id)

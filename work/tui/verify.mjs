// Replays tour.cast in the site's CastPlayer and screenshots each named mark,
// for pixel comparison with the live-terminal reference screenshots.
import fs from "node:fs"
import { chromium } from "playwright"
const marks = JSON.parse(fs.readFileSync("ref/marks.json", "utf8"))
fs.mkdirSync("play", { recursive: true })
const browser = await chromium.launch()
const page = await browser.newPage({ viewport: { width: 1600, height: 1000 }, deviceScaleFactor: 2 })
page.on("console", (m) => console.log("console:", m.text()))
page.on("pageerror", (e) => console.log("pageerror:", e.message))
await page.goto("http://localhost:8791/work/tui/play.html")
await page.waitForFunction(() => window.__ready, null, { timeout: 20000 })
for (const m of marks) {
  await page.evaluate((t) => window.__player.seek(t), m.t + Number(process.env.LAG || 0.06))
  await page.waitForTimeout(150)
  await page.locator(".cast-term .xterm-screen").screenshot({ path: `play/${m.name}.png` })
}
await browser.close()

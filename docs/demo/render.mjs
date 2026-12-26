// node docs/demo/render.mjs OUT_DIR: writes every frame of demo.html there with a headless Chrome, then docs/demo.gif.
import { execFileSync, spawn } from "node:child_process";
import { mkdirSync, writeFileSync } from "node:fs";
import { once } from "node:events";
import { fileURLToPath } from "node:url";

const out = process.argv[2];
mkdirSync(`${out}/frames`, { recursive: true });
const page = new URL("demo.html", import.meta.url).href;
const chrome = spawn("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", [
  "--headless", "--remote-debugging-port=0", "--use-mock-keychain", "--no-first-run", `--user-data-dir=${out}/profile`, "--window-size=1200,640", page]);
let log = "";
while (!/ws:\S+/.test(log)) log += (await once(chrome.stderr, "data"))[0];
const { host } = new URL(log.match(/ws:\S+/)[0]);
let target;
while (!target) target = (await (await fetch(`http://${host}/json/list`)).json()).find((t) => t.url === page);
const socket = new WebSocket(target.webSocketDebuggerUrl);
await once(socket, "open");
let id = 0;
const send = (method, params = {}) => new Promise((done) => {
  const mine = ++id;
  const hear = ({ data }) => { const m = JSON.parse(data); if (m.id === mine) { socket.removeEventListener("message", hear); done(m.result); } };
  socket.addEventListener("message", hear);
  socket.send(JSON.stringify({ id: mine, method, params }));
});
await send("Emulation.setDeviceMetricsOverride", { width: 1200, height: 640, deviceScaleFactor: 1, mobile: false });
const count = (await send("Runtime.evaluate", { expression: "document.fonts.ready.then(() => frames)", awaitPromise: true })).result.value;
for (let i = 0; i < count; i++) {
  await send("Runtime.evaluate", { expression: `frame(${i})` });
  const { data } = await send("Page.captureScreenshot");
  writeFileSync(`${out}/frames/${String(i).padStart(3, "0")}.png`, Buffer.from(data, "base64"));
}
chrome.kill();
execFileSync("ffmpeg", ["-v", "error", "-y", "-framerate", "12", "-i", `${out}/frames/%03d.png`, "-vf",
  "split[a][b];[a]palettegen=stats_mode=full[p];[b][p]paletteuse=dither=none:diff_mode=rectangle", fileURLToPath(new URL("../demo.gif", import.meta.url))]);

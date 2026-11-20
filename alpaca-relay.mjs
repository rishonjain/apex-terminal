// Relays Alpaca's free IEX trade stream to the browser as Server-Sent Events, so API keys never reach the page.
// Keys come only from the environment (APCA_API_KEY_ID / APCA_API_SECRET_KEY); never written to disk or logged.
// Started by server.py when both are set. Standalone: `node alpaca-relay.mjs`. Node 22+ (global WebSocket).
import http from "node:http";
import { pathToFileURL } from "node:url";

const MAX = 30;                 // Alpaca free plan: 30 symbols per WebSocket
const SYM = /^[A-Z]{1,5}$/;     // plain US tickers only (no indices/futures/class-share suffixes)
const PORT = 8766;
const ORIGINS = ["http://127.0.0.1:8765", "http://localhost:8765"];

// Union of every client's wanted symbols, first-come first-served, capped at max.
export function pick(sets, max) {
  const out = new Set();
  for (const s of sets) for (const x of s) if (out.size < max) out.add(x);
  return out;
}

if (import.meta.url === pathToFileURL(process.argv[1]).href) main(); // pathToFileURL: the folder name has a space

function main() {
  const assert = (c, m) => { if (!c) throw new Error("selfcheck: " + m); };
  const p = pick([new Set(["A", "B"]), new Set(["B", "C", "D"])], 3);
  assert([...p].join() === "A,B,C", "cap keeps earliest symbols, dedupes");

  const KEY = process.env.APCA_API_KEY_ID, SECRET = process.env.APCA_API_SECRET_KEY;
  if (!KEY || !SECRET) { console.error("Set APCA_API_KEY_ID and APCA_API_SECRET_KEY"); process.exit(2); }

  const clients = new Map(); // response -> Set(symbols)
  let ws, authed = false, subscribed = new Set(), status = "connecting", backoff = 1000;

  const send = (res, event, data) => res.write(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`);
  const broadcast = (event, data) => clients.forEach((_, res) => send(res, event, data));
  const setStatus = s => { status = s; broadcast("status", {status}); };

  function sync() {
    if (!authed) return;
    const want = pick(clients.values(), MAX);
    const add = [...want].filter(s => !subscribed.has(s)), del = [...subscribed].filter(s => !want.has(s));
    if (add.length) ws.send(JSON.stringify({action: "subscribe", trades: add}));
    if (del.length) ws.send(JSON.stringify({action: "unsubscribe", trades: del}));
    subscribed = want;
  }

  function connect() {
    authed = false; subscribed = new Set();
    ws = new WebSocket("wss://stream.data.alpaca.markets/v2/iex");
    ws.onmessage = e => {
      let msgs; try { msgs = JSON.parse(e.data); } catch { return; }
      for (const m of msgs) {
        if (m.T === "success" && m.msg === "connected") ws.send(JSON.stringify({action: "auth", key: KEY, secret: SECRET}));
        else if (m.T === "success" && m.msg === "authenticated") { authed = true; backoff = 1000; setStatus("live"); sync(); }
        else if (m.T === "error") setStatus(`${m.msg} (${m.code})`);
        else if (m.T === "t") broadcast("trade", {id: m.S, price: m.p, size: m.s, time: Date.parse(m.t)});
      }
    };
    ws.onclose = () => { authed = false; setStatus("reconnecting"); setTimeout(connect, backoff = Math.min(backoff * 2, 30000)); };
    ws.onerror = () => {}; // onclose follows and handles the retry
  }

  http.createServer((req, res) => {
    const u = new URL(req.url, "http://x"), origin = req.headers.origin;
    if (u.pathname !== "/stream" || (origin && !ORIGINS.includes(origin))) { res.writeHead(u.pathname === "/stream" ? 403 : 404).end(); return; }
    res.writeHead(200, {"Content-Type": "text/event-stream", "Cache-Control": "no-cache", ...(origin && {"Access-Control-Allow-Origin": origin})});
    clients.set(res, new Set((u.searchParams.get("symbols") || "").split(",").filter(s => SYM.test(s)))); // validated: only matches go upstream
    send(res, "status", {status});
    sync();
    const beat = setInterval(() => res.write(": ping\n\n"), 15000);
    res.on("close", () => { clearInterval(beat); clients.delete(res); sync(); });
  }).listen(PORT, "127.0.0.1", () => console.log(`alpaca relay on 127.0.0.1:${PORT}`));

  connect();
}

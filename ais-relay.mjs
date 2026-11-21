// Holds one WebSocket to AISStream (free global AIS feed) and keeps a live table of every vessel it hears about.
// server.py asks this process for vessels over loopback HTTP; the browser never talks to it and never sees the key.
// The key comes only from the environment (AISSTREAM_API_KEY): never written to disk, never logged.
// Started by server.py when the variable is set. Standalone: `node ais-relay.mjs` (Node 22+, global WebSocket).
import crypto from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import zlib from "node:zlib";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const PORT = Number(process.env.PORT || process.env.AIS_RELAY_PORT || 8767); // hosts hand out PORT
const HOST = process.env.AIS_RELAY_HOST || "127.0.0.1";                        // 0.0.0.0 in the container
const TOKEN = process.env.AIS_RELAY_TOKEN || "";
const LOOPBACK = new Set(["127.0.0.1", "::1", "localhost"]);
const MAX_VESSELS = 300000;          // memory guard
const STALE_MS = 24 * 3600e3;        // keep a ship's last known position for a day; the map dims it after an hour
const MAX_RETURN = 20000;
const DATA_FILE = process.env.AIS_DATA_FILE || path.join(path.dirname(fileURLToPath(import.meta.url)), "data", "ais-vessels.json"); // positions only, never the key

const trim = s => (typeof s === "string" ? s.replace(/[@\s]+$/g, "").trim() : "") || undefined; // AIS pads text with spaces and '@'
const num = v => (typeof v === "number" && Number.isFinite(v) ? v : undefined);

// AISStream's time_utc looks like "2022-12-29 18:22:32.318353 +0000 UTC"
export function parseTime(s, fallback) {
  const t = Date.parse(String(s || "").replace(" +0000 UTC", "Z").replace(" ", "T"));
  return Number.isFinite(t) ? t : fallback;
}

// Fold one AISStream message into the vessel table. Positions and static data arrive separately.
export function applyMessage(table, m, now = Date.now()) {
  const md = m && m.MetaData, body = m && m.Message;
  if (!md || !body) return;
  const mmsi = md.MMSI;
  if (!Number.isInteger(mmsi) || mmsi < 1e6) return;
  const v = table.get(mmsi) || {mmsi};
  const name = trim(md.ShipName); if (name) v.name = name;
  const kind = m.MessageType, pos = body[kind];
  if ((/PositionReport$/.test(kind) || kind === "LongRangeAisBroadcastMessage") && pos) { // msg 27 = satellite-relayed long range
    const lat = num(pos.Latitude ?? md.latitude), lon = num(pos.Longitude ?? md.longitude);
    if (lat === undefined || lon === undefined || Math.abs(lat) > 90 || Math.abs(lon) > 180 || (lat === 0 && lon === 0)) return; // 91 / 181 mean "not available"
    v.lat = lat; v.lon = lon;
    const longRange = kind === "LongRangeAisBroadcastMessage";             // its speed is whole knots (63 = n/a) and course 511 = n/a
    v.sog = (longRange ? pos.Sog === 63 : pos.Sog === 102.3) ? null : num(pos.Sog) ?? null;  // 102.3 = speed not available
    v.cog = (longRange ? pos.Cog === 511 : pos.Cog === 360) ? null : num(pos.Cog) ?? null;   // 360 = course not available
    v.heading = pos.TrueHeading === 511 ? null : num(pos.TrueHeading) ?? null;
    v.navStat = num(pos.NavigationalStatus);
    v.ts = parseTime(md.time_utc, now);
  } else if (kind === "StaticDataReport" && body.StaticDataReport) { // class B: name in part A, type and dimensions in part B
    const r = body.StaticDataReport, a = r.ReportA || {}, b = r.ReportB || {}, d = b.Dimension || {};
    const nm = trim(a.Name); if (nm) v.name = nm;
    if (num(b.ShipType) !== undefined) v.type = b.ShipType;
    v.callsign = trim(b.CallSign) ?? v.callsign;
    if (num(d.A) !== undefined && num(d.B) !== undefined && d.A + d.B > 0) v.length = d.A + d.B;
    if (num(d.C) !== undefined && num(d.D) !== undefined && d.C + d.D > 0) v.beam = d.C + d.D;
  } else if (kind === "ShipStaticData" && body.ShipStaticData) {
    const s = body.ShipStaticData, d = s.Dimension || {};
    if (num(s.ImoNumber) > 0) v.imo = s.ImoNumber;
    v.callsign = trim(s.CallSign) ?? v.callsign;
    v.type = num(s.Type) ?? v.type;
    v.destination = trim(s.Destination) ?? v.destination;
    if (num(s.MaximumStaticDraught) > 0) v.draught = s.MaximumStaticDraught;
    if (num(d.A) !== undefined && num(d.B) !== undefined && d.A + d.B > 0) v.length = d.A + d.B;
    if (num(d.C) !== undefined && num(d.D) !== undefined && d.C + d.D > 0) v.beam = d.C + d.D;
    if (s.Eta && s.Eta.Month >= 1 && s.Eta.Month <= 12 && s.Eta.Day >= 1 && s.Eta.Day <= 31) v.eta = {month: s.Eta.Month, day: s.Eta.Day, hour: s.Eta.Hour, minute: s.Eta.Minute};
  } else return;
  if (!table.has(mmsi) && table.size >= MAX_VESSELS) return;
  table.set(mmsi, v);
}

// "Authorization: Bearer <token>"; compared in constant time. No token configured = open (loopback only: see the startup guard).
export function authorized(header, token) {
  if (!token) return true;
  const m = /^Bearer (.+)$/.exec(header || "");
  if (!m) return false;
  const a = Buffer.from(m[1]), b = Buffer.from(token);
  return a.length === b.length && crypto.timingSafeEqual(a, b);
}

// Save and reload the table so coverage builds up across restarts. Atomic write: a crash can't leave half a file.
export function saveTable(table, file = DATA_FILE, now = Date.now()) {
  const rows = [...table.values()].filter(v => v.lat !== undefined && now - (v.ts || 0) <= STALE_MS);
  fs.mkdirSync(path.dirname(file), {recursive: true});
  fs.writeFileSync(file + ".tmp", JSON.stringify(rows));
  fs.renameSync(file + ".tmp", file);
  return rows.length;
}
export function loadTable(table, file = DATA_FILE, now = Date.now()) {
  let rows;
  try { rows = JSON.parse(fs.readFileSync(file, "utf8")); } catch { return 0; } // no file yet, or unreadable: start empty
  let n = 0;
  for (const v of Array.isArray(rows) ? rows : [])
    if (Number.isInteger(v && v.mmsi) && v.lat !== undefined && Number.isFinite(v.lon) && now - (v.ts || 0) <= STALE_MS) { table.set(v.mmsi, v); n++; }
  return n;
}

// bbox = [minLon, minLat, maxLon, maxLat]; q matches name / MMSI / IMO / call sign / destination across the whole table.
export function query(table, {bbox, q, limit = MAX_RETURN}, now = Date.now()) {
  const needle = (q || "").trim().toLowerCase(), out = [];
  let total = 0;
  for (const v of table.values()) {
    if (v.lat === undefined || now - v.ts > STALE_MS) continue;
    if (needle) {
      if (![v.name, v.mmsi, v.imo, v.callsign, v.destination].some(x => x !== undefined && String(x).toLowerCase().includes(needle))) continue;
    } else if (bbox && !(v.lon >= bbox[0] && v.lon <= bbox[2] && v.lat >= bbox[1] && v.lat <= bbox[3])) continue;
    total++; out.push(v);
  }
  out.sort((a, b) => b.ts - a.ts); // freshest first, so truncation drops the stalest
  return {matches: total, vessels: out.slice(0, limit)};
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) main(); // false when imported (tests)

function main() {
  const KEY = process.env.AISSTREAM_API_KEY;
  if (!KEY) { console.error("Set AISSTREAM_API_KEY"); process.exit(2); }
  if (!LOOPBACK.has(HOST) && !TOKEN) { // the table is the whole point of this process: never serve it to the internet unauthenticated
    console.error("Refusing to listen on " + HOST + " without AIS_RELAY_TOKEN"); process.exit(2);
  }
  const table = new Map(), state = {connected: false, receiving: false, error: null, lastMessageAt: null, since: Date.now()};
  let ws, backoff = 1000, subscribedAt = 0;

  function connect() {
    state.connected = false;
    ws = new WebSocket("wss://stream.aisstream.io/v0/stream");
    ws.onopen = () => { // AISStream wants the subscription within 3 seconds of connecting
      backoff = 1000; state.connected = true; subscribedAt = Date.now();
      ws.send(JSON.stringify({APIKey: KEY, BoundingBoxes: [[[-90, -180], [90, 180]]],
        FilterMessageTypes: ["PositionReport", "StandardClassBPositionReport", "ExtendedClassBPositionReport", "LongRangeAisBroadcastMessage", "ShipStaticData", "StaticDataReport"]}));
    };
    ws.onmessage = async e => {
      let text;
      try { text = typeof e.data === "string" ? e.data : e.data instanceof Blob ? await e.data.text() : Buffer.from(e.data).toString(); } catch { return; }
      let m; try { m = JSON.parse(text); } catch { return; }
      if (m.error) { state.error = String(m.error).slice(0, 200); return; } // e.g. "Api Key Is Not Valid"
      state.error = null; state.receiving = true; state.lastMessageAt = Date.now();
      applyMessage(table, m);
    };
    ws.onclose = () => {
      state.connected = false;
      // AISStream gives no error text for a bad key: it just drops the socket right after the subscription
      if (!state.receiving && subscribedAt && Date.now() - subscribedAt < 10000 && !state.error)
        state.error = "AISStream closed the connection right after the subscription (usually an invalid or revoked API key)";
      subscribedAt = 0;
      setTimeout(connect, backoff = Math.min(backoff * 2, 60000));
    };
    ws.onerror = () => {}; // onclose follows and handles the retry
  }

  const loaded = loadTable(table);
  if (loaded) console.log(`restored ${loaded} vessels from ${DATA_FILE}`);
  setInterval(() => { const now = Date.now(); for (const [k, v] of table) if (now - (v.ts || 0) > STALE_MS && v.lat !== undefined) table.delete(k); }, 60000);
  setInterval(() => { try { saveTable(table); } catch (e) { console.error("save failed:", e.message); } }, 60000);
  const bye = () => { try { saveTable(table); } catch {} process.exit(0); };
  process.on("SIGTERM", bye); process.on("SIGINT", bye); // a clean stop keeps the latest table

  http.createServer((req, res) => {
    const u = new URL(req.url, "http://x");
    const send = (code, body) => { // big ship lists are sent gzipped to callers that ask: about 5x smaller over a home connection
      const buf = Buffer.from(JSON.stringify(body)), gz = buf.length > 1024 && /\bgzip\b/.test(req.headers["accept-encoding"] || "");
      res.writeHead(code, {"Content-Type": "application/json", Vary: "Accept-Encoding", ...(gz && {"Content-Encoding": "gzip"})});
      res.end(gz ? zlib.gzipSync(buf, {level: 5}) : buf);
    };
    if (u.pathname === "/healthz") return send(200, {ok: true}); // for the host's health check: no data
    if (u.pathname !== "/status" && u.pathname !== "/vessels") return send(404, {error: "not found"});
    // A tunnel delivers requests from this same machine, so "local" proves nothing. Anything that came through a proxy needs a token configured.
    const proxied = "cf-connecting-ip" in req.headers || "x-forwarded-for" in req.headers;
    if (proxied && !TOKEN) return send(403, {error: "set AIS_RELAY_TOKEN before exposing this relay through a tunnel"});
    if (!authorized(req.headers.authorization, TOKEN)) return send(401, {error: "unauthorized"});
    if (u.pathname === "/status") return send(200, {...state, vessels: table.size});
    let bbox = null;
    const raw = (u.searchParams.get("bbox") || "").split(",").map(Number);
    if (raw.length === 4 && raw.every(Number.isFinite)) bbox = raw;
    const limit = Math.min(Math.max(parseInt(u.searchParams.get("limit"), 10) || MAX_RETURN, 1), MAX_RETURN); // callers with smaller limits get smaller payloads
    send(200, {...query(table, {bbox, q: (u.searchParams.get("q") || "").slice(0, 60), limit}), total: table.size, state});
  }).listen(PORT, HOST, () => console.log(`ais relay on ${HOST}:${PORT}${TOKEN ? " (token required)" : ""}`));

  connect();
}

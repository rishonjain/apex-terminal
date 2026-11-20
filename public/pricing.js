// Decoder for Yahoo's streaming quote messages (unofficial, base64 protobuf "PricingData").
// shortcut: decodes only the fields the terminal shows; add more by number if the UI needs them.
const PRICING_FIELDS = {1: "id", 2: "price", 3: "time", 4: "currency", 5: "exchange", 6: "quoteType", 7: "marketHours",
  8: "changePercent", 9: "dayVolume", 10: "dayHigh", 11: "dayLow", 12: "change"};
const SINT = new Set(["time", "dayVolume"]); // zigzag-encoded sint64
const MARKET_HOURS = ["PRE", "REG", "POST", "EXT"];

function decodePricing(b64) {
  const b = Uint8Array.from(atob(b64), c => c.charCodeAt(0)), dv = new DataView(b.buffer);
  let i = 0;
  const out = {};
  const varint = () => { let r = 0n, s = 0n, x; do { x = b[i++]; r |= BigInt(x & 0x7f) << s; s += 7n; } while (x & 0x80 && i < b.length); return r; };
  while (i < b.length) {
    const tag = Number(varint()), name = PRICING_FIELDS[tag >> 3];
    let v;
    switch (tag & 7) {
      case 0: v = varint(); break;
      case 1: v = dv.getFloat64(i, true); i += 8; break;
      case 2: { const n = Number(varint()); v = new TextDecoder().decode(b.subarray(i, i + n)); i += n; break; }
      case 5: v = dv.getFloat32(i, true); i += 4; break;
      default: return out; // unknown wire type: stop rather than misread
    }
    if (!name) continue;
    if (typeof v === "bigint") v = Number(SINT.has(name) ? (v >> 1n) ^ -(v & 1n) : v);
    out[name] = v;
  }
  return out;
}

// 0 PRE (4:00-9:30 ET), 1 REG (9:30-16:00), 2 POST (16:00-20:00); weekends/holidays are not special-cased.
function sessionOf(ms) {
  const [h, m] = new Intl.DateTimeFormat("en-US", {timeZone: "America/New_York", hour: "2-digit", minute: "2-digit", hourCycle: "h23"})
    .format(ms).split(":").map(Number), min = h * 60 + m;
  return min < 570 ? 0 : min < 960 ? 1 : 2;
}

if (typeof window === "undefined") { // node self-check with real messages captured from the stream
  const assert = (c, m) => { if (!c) throw new Error(m); };
  const nvda = decodePricing("CgROVkRBFcN1D0MYgPHpiL9oKgNOTVMwCDgARfj13L9lgEchwNgBBPUCgEchwP0C+PXcvw==");
  assert(nvda.id === "NVDA" && Math.abs(nvda.price - 143.46) < 0.01 && nvda.exchange === "NMS" && nvda.marketHours === 0, JSON.stringify(nvda));
  assert(Math.abs(nvda.time - 1795171389000) < 86400000, "time is epoch ms: " + nvda.time);
  assert(sessionOf(Date.UTC(2026, 10, 20, 13, 0)) === 0, "8:00 ET is pre");
  assert(sessionOf(Date.UTC(2026, 10, 20, 14, 45)) === 1, "9:45 ET is regular");
  assert(sessionOf(Date.UTC(2026, 6, 20, 20, 30)) === 2, "20:30 UTC in July (EDT) is 16:30 ET: after-hours");
  assert(sessionOf(Date.UTC(2026, 6, 20, 19, 30)) === 1, "19:30 UTC in July (EDT) is 15:30 ET: regular");
  console.log("pricing.js ok", nvda.id, nvda.price);
}

/**
 * Cloudflare Worker — HKJC Live Odds GraphQL Proxy (Football + Horse Racing)
 *
 * Free tier: 100,000 requests/day, zero credit card required.
 * Deploy via Cloudflare Dashboard -> Workers & Pages -> Create Worker -> Paste this file -> Deploy.
 */

const HKJC_GRAPHQL_ENDPOINT = "https://info.cld.hkjc.com/graphql/base/";

// Restrict CORS strictly to your GitHub Pages origin and local preview servers
const ALLOWED_ORIGINS = [
  "https://appleboyapplegirl12-pixel.github.io",
  "http://127.0.0.1:8765",
  "http://127.0.0.1:8766",
  "http://localhost:8765",
  "http://localhost:8766",
];

function isOriginAllowed(origin) {
  return Boolean(
    origin &&
      (ALLOWED_ORIGINS.includes(origin) ||
        /^http:\/\/(127\.0\.0\.1|localhost)(:\d+)?$/.test(origin))
  );
}

function getCorsHeaders(origin) {
  const allowed = isOriginAllowed(origin);
  return {
    "Access-Control-Allow-Origin": allowed ? origin : ALLOWED_ORIGINS[0],
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, X-Normalize-Scratchings, X-Proxy-Token",
    "Access-Control-Expose-Headers":
      "X-Scratched-Hash, X-Scratched-Nos, X-Snapshot-Timestamp, X-Race-Date, X-Venue-Code, X-Proxy-Updated-At",
    "Access-Control-Max-Age": "86400",
    Vary: "Origin",
  };
}

const EXPLICIT_SCRATCHED_RE =
  /(退出|退賽|已退出|退出競賽|停售|取消|SCRATCHED|WITHDRAWN|NON[- ]?RUNNER|SUSPENDED|\bSCR\b|\bWD\b|\bNR\b|\bSUSP\b)/i;

function isExplicitScratchedValue(val) {
  if (val === null || val === undefined) return false;
  const s = String(val).trim();
  if (!s) return false;
  return EXPLICIT_SCRATCHED_RE.test(s);
}

function isEmptyOrDashOdds(val) {
  if (val === null || val === undefined) return true;
  const s = String(val).trim().toUpperCase();
  return s === "" || s === "-" || s === "---" || s === "N/A" || s === "NULL";
}

function parseHorseNo(raw) {
  const m = String(raw ?? "").trim().match(/^0*(\d{1,2})$/);
  return m ? Number(m[1]) : null;
}

function parseValidOdd(val) {
  if (val === null || val === undefined) return null;
  const s = String(val).trim().toUpperCase();
  if (!s || isEmptyOrDashOdds(s) || isExplicitScratchedValue(s)) return null;
  const n = Number(s);
  return Number.isFinite(n) && n >= 1.01 && n <= 999 ? n : null;
}

// Synchronous pure-JS SHA-256 (returns lowercase hex; matches Python hashlib.sha256)
function sha256Hex(ascii) {
  const rightRotate = (v, amt) => (v >>> amt) | (v << (32 - amt));
  const maxWord = 4294967296;
  let result = "";
  const words = [];
  const utf8 = new TextEncoder().encode(ascii);
  const bitLen = utf8.length * 8;
  const hash = [
    0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
    0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
  ];
  const k = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
  ];
  for (let i = 0; i < utf8.length; i++) {
    words[i >> 2] |= utf8[i] << ((3 - (i % 4)) * 8);
  }
  words[utf8.length >> 2] |= 0x80 << ((3 - (utf8.length % 4)) * 8);
  const paddedLen = (((utf8.length + 8) >> 6) + 1) * 16;
  while (words.length < paddedLen) words.push(0);
  words[paddedLen - 2] = Math.floor(bitLen / maxWord);
  words[paddedLen - 1] = bitLen >>> 0;

  for (let j = 0; j < words.length; j += 16) {
    const w = words.slice(j, j + 16);
    for (let i = 16; i < 64; i++) {
      const s0 = rightRotate(w[i - 15], 7) ^ rightRotate(w[i - 15], 18) ^ (w[i - 15] >>> 3);
      const s1 = rightRotate(w[i - 2], 17) ^ rightRotate(w[i - 2], 19) ^ (w[i - 2] >>> 10);
      w[i] = (w[i - 16] + s0 + w[i - 7] + s1) >>> 0;
    }
    let [a, b, c, d, e, f, g, h] = hash;
    for (let i = 0; i < 64; i++) {
      const S1 = rightRotate(e, 6) ^ rightRotate(e, 11) ^ rightRotate(e, 25);
      const ch = (e & f) ^ (~e & g);
      const temp1 = (h + S1 + ch + k[i] + w[i]) >>> 0;
      const S0 = rightRotate(a, 2) ^ rightRotate(a, 13) ^ rightRotate(a, 22);
      const maj = (a & b) ^ (a & c) ^ (b & c);
      const temp2 = (S0 + maj) >>> 0;
      h = g;
      g = f;
      f = e;
      e = (d + temp1) >>> 0;
      d = c;
      c = b;
      b = a;
      a = (temp1 + temp2) >>> 0;
    }
    hash[0] = (hash[0] + a) >>> 0;
    hash[1] = (hash[1] + b) >>> 0;
    hash[2] = (hash[2] + c) >>> 0;
    hash[3] = (hash[3] + d) >>> 0;
    hash[4] = (hash[4] + e) >>> 0;
    hash[5] = (hash[5] + f) >>> 0;
    hash[6] = (hash[6] + g) >>> 0;
    hash[7] = (hash[7] + h) >>> 0;
  }
  for (let i = 0; i < 8; i++) {
    result += hash[i].toString(16).padStart(8, "0");
  }
  return result;
}

function computeScratchedHash(scratchedByRace) {
  const entries = Object.entries(scratchedByRace || {})
    .map(([rno, nos]) => [
      Number(rno),
      Array.from(new Set((nos || []).map(Number).filter((n) => Number.isInteger(n) && n > 0))).sort(
        (a, b) => a - b
      ),
    ])
    .filter(([rno, nos]) => Number.isInteger(rno) && rno > 0 && nos.length > 0)
    .sort((a, b) => a[0] - b[0]);
  const canonical = entries.length
    ? entries.map(([rno, nos]) => `R${rno}:${nos.join(",")}`).join(";")
    : "NONE";
  return sha256Hex(canonical).slice(0, 12);
}

function extractScratchingsFromGraphQL(respJson, raceNoHint) {
  const meetings = respJson?.data?.raceMeetings || [];
  const raceNo = Number(raceNoHint) || 1;
  const activeWin = new Set();
  const explicitScratched = new Set();
  const emptyCandidates = new Set();
  let poolIsOpen = false;

  for (const m of meetings) {
    if (!m || typeof m !== "object") continue;
    for (const pool of m.pmPools || []) {
      if (!pool || typeof pool !== "object") continue;
      const ot = String(pool.oddsType || "").toUpperCase();
      if (ot !== "WIN" && ot !== "PLA") continue;
      const sellSt = String(pool.sellStatus || "").toUpperCase();
      const poolSt = String(pool.status || "").toUpperCase();
      if (
        sellSt === "SELLING" ||
        sellSt === "SELLINGSTARTED" ||
        sellSt === "OPEN" ||
        poolSt === "SELLINGSTARTED" ||
        poolSt === "OPEN"
      ) {
        poolIsOpen = true;
      }
      for (const node of pool.oddsNodes || []) {
        if (!node || typeof node !== "object") continue;
        const hno = parseHorseNo(node.combString);
        if (!hno) continue;
        const rawVal = node.oddsValue;
        const validOdd = parseValidOdd(rawVal);
        if (validOdd !== null) {
          if (ot === "WIN") activeWin.add(hno);
          continue;
        }
        if (
          node.scratched === true ||
          isExplicitScratchedValue(rawVal) ||
          isExplicitScratchedValue(node.status) ||
          isExplicitScratchedValue(node.sellStatus)
        ) {
          explicitScratched.add(hno);
        } else if (ot === "WIN" && isEmptyOrDashOdds(rawVal)) {
          emptyCandidates.add(hno);
        }
      }
    }
    // Also inspect runner status objects if included in a raceMeetings.races query
    for (const r of m.races || []) {
      const rno = Number(r?.no || r?.raceNo || raceNo);
      if (rno !== raceNo) continue;
      for (const runner of r?.runners || []) {
        const hno = parseHorseNo(runner?.no || runner?.horseNo || runner?.horse_no);
        if (!hno) continue;
        if (
          runner?.scratched === true ||
          isExplicitScratchedValue(runner?.status) ||
          isExplicitScratchedValue(runner?.name_ch) ||
          isExplicitScratchedValue(runner?.name_en)
        ) {
          explicitScratched.add(hno);
        }
      }
    }
  }

  const scratchedSet = new Set(explicitScratched);
  if (poolIsOpen || activeWin.size >= 2) {
    for (const hno of emptyCandidates) {
      if (!activeWin.has(hno)) scratchedSet.add(hno);
    }
  }
  for (const hno of activeWin) {
    scratchedSet.delete(hno);
  }
  const scratchedNos = Array.from(scratchedSet).sort((a, b) => a - b);
  const scratchedHash = computeScratchedHash(scratchedNos.length ? { [raceNo]: scratchedNos } : {});
  return { raceNo, scratchedNos, scratchedHash };
}

const MAX_REQUEST_BODY_BYTES = 65536;

export default {
  async fetch(request, env) {
    const origin = request.headers.get("Origin") || "";
    const cors = getCorsHeaders(origin);

    // 1. Handle browser CORS preflight
    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: cors });
    }

    // 2. Simple health-check endpoint (open Worker URL in browser to verify it's live)
    if (request.method === "GET") {
      return new Response(
        JSON.stringify({
          ok: true,
          service: "HKJC Quant Live Odds Proxy (Football + Racing)",
          endpoint: HKJC_GRAPHQL_ENDPOINT,
        }),
        {
          status: 200,
          headers: { ...cors, "Content-Type": "application/json; charset=utf-8" },
        }
      );
    }

    if (request.method !== "POST") {
      return new Response(JSON.stringify({ error: "Method Not Allowed" }), {
        status: 405,
        headers: { ...cors, "Content-Type": "application/json; charset=utf-8" },
      });
    }

    // Block cross-origin POST requests from untrusted web origins.
    // Server-side Python clients should omit `Origin` (this Worker injects HKJC's Origin upstream),
    // or authenticate with optional `env.PROXY_TOKEN` via `X-Proxy-Token`.
    const configuredToken = String(env?.PROXY_TOKEN || "").trim();
    const reqToken = String(request.headers.get("X-Proxy-Token") || "").trim();
    const hasValidProxyToken = Boolean(configuredToken && reqToken && reqToken === configuredToken);
    if (origin && !isOriginAllowed(origin) && !hasValidProxyToken) {
      return new Response(JSON.stringify({ error: "Origin Not Allowed" }), {
        status: 403,
        headers: { ...cors, "Content-Type": "application/json; charset=utf-8" },
      });
    }

    try {
      const bodyText = await request.text();
      if (bodyText.length > MAX_REQUEST_BODY_BYTES) {
        return new Response(JSON.stringify({ error: "Payload Too Large" }), {
          status: 413,
          headers: { ...cors, "Content-Type": "application/json; charset=utf-8" },
        });
      }
      let parsed;
      try {
        parsed = JSON.parse(bodyText);
      } catch {
        return new Response(JSON.stringify({ error: "Invalid JSON body" }), {
          status: 400,
          headers: { ...cors, "Content-Type": "application/json; charset=utf-8" },
        });
      }

      // 3. Guardrail: only forward HKJC football `matches` or racing `raceMeetings` queries
      const q = String(parsed?.query || "");
      if (!q.includes("matches(") && !q.includes("raceMeetings(")) {
        return new Response(JSON.stringify({ error: "Unsupported GraphQL query" }), {
          status: 403,
          headers: { ...cors, "Content-Type": "application/json; charset=utf-8" },
        });
      }

      // 4. Forward to HKJC GraphQL with required HKJC frontend headers (bypass edge cache for live scratchings)
      const fetchInit = {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Accept: "application/json",
          "Cache-Control": "no-cache",
          Pragma: "no-cache",
          Origin: "https://bet.hkjc.com",
          Referer: "https://bet.hkjc.com/",
          "User-Agent":
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
        },
        body: bodyText,
        cf: { cacheTtl: 0, cacheEverything: false },
      };
      if (typeof AbortSignal !== "undefined" && typeof AbortSignal.timeout === "function") {
        fetchInit.signal = AbortSignal.timeout(15000);
      }
      const upstream = await fetch(HKJC_GRAPHQL_ENDPOINT, fetchInit);

      let respBody = await upstream.text();
      const nowIso = new Date().toISOString();
      const extraHeaders = {
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        Pragma: "no-cache",
        "X-Proxy-Updated-At": nowIso,
        "X-Snapshot-Timestamp": nowIso,
      };

      if (upstream.ok && q.includes("raceMeetings(")) {
        try {
          const respJson = JSON.parse(respBody);
          const raceNoHint = parsed?.variables?.raceNo;
          const raceDateHint = String(parsed?.variables?.date || "").trim();
          const venueCodeHint = String(parsed?.variables?.venueCode || "").trim().toUpperCase();
          const scrInfo = extractScratchingsFromGraphQL(respJson, raceNoHint);
          extraHeaders["X-Scratched-Hash"] = scrInfo.scratchedHash;
          extraHeaders["X-Scratched-Nos"] = scrInfo.scratchedNos.join(",");
          if (raceDateHint) extraHeaders["X-Race-Date"] = raceDateHint;
          if (venueCodeHint) extraHeaders["X-Venue-Code"] = venueCodeHint;
          if (request.headers.get("X-Normalize-Scratchings") === "1" && respJson && typeof respJson === "object") {
            respJson._proxy_scratchings = {
              race_date: raceDateHint,
              venue_code: venueCodeHint,
              race_no: scrInfo.raceNo,
              scratched_nos: scrInfo.scratchedNos,
              scratched_hash: scrInfo.scratchedHash,
              cache_key: raceDateHint ? `${raceDateHint}_${venueCodeHint || "HK"}_${scrInfo.scratchedHash}` : "",
              snapshot_timestamp: nowIso,
              updated_at: nowIso,
            };
            respBody = JSON.stringify(respJson);
          }
        } catch {
          // Keep raw upstream text if non-JSON
        }
      }

      return new Response(respBody, {
        status: upstream.status,
        headers: {
          ...cors,
          ...extraHeaders,
          "Content-Type": "application/json; charset=utf-8",
        },
      });
    } catch (err) {
      return new Response(
        JSON.stringify({ error: `Proxy upstream error: ${String(err?.message || err)}` }),
        {
          status: 502,
          headers: { ...cors, "Content-Type": "application/json; charset=utf-8" },
        }
      );
    }
  },
};

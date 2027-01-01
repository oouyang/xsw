/**
 * Octile Score Proxy — Cloudflare Worker
 *
 * Sits between the client and backend to provide:
 *   1. Turnstile verification (proves real browser, not curl/bot)
 *   2. IP-based rate limiting via KV (fast, no DB query)
 *   3. HMAC request signing (backend trusts only Worker-signed requests)
 *   4. Cookie-based player UUID (HttpOnly, Secure — replaces client-side browser_uuid)
 *
 * Environment variables (set via wrangler secret put):
 *   CF_TURNSTILE_SECRET  — Turnstile secret key
 *   WORKER_HMAC_SECRET   — shared secret for HMAC signing
 *   BACKEND_ORIGIN       — fallback backend URL (e.g. https://m.taleon.work.gd)
 *   BACKEND_CN           — primary backend URL for China route (e.g. https://cn-api.octile.eu.cc)
 *
 * KV namespace binding:
 *   RATE_LIMIT — for IP-based rate limiting
 *
 * Environment variables:
 *   METRICS_SECRET   — optional secret for GET /metrics access
 *   METRICS_PUSH_URL — optional endpoint to receive pushed metrics payloads
 *
 * Push behavior:
 *   When /metrics is requested with METRICS_SECRET, the worker also POSTs the
 *   same JSON payload to METRICS_PUSH_URL (if configured) in a fire-and-forget call.
 */

// Endpoints exempt from force-update version gate (minimum viable path)
const VERSION_GATE_WHITELIST = ["/health", "/version", "/auth/magic-link/verify"];

const COOKIE_NAME = "octile_uid";
const COOKIE_MAX_AGE = 10 * 365 * 24 * 3600; // ~10 years

const ALLOWED_ORIGINS = new Set([
  "https://app.octile.eu.cc",
  "https://octileapp.gitlab.io",
  "https://mtaleon.github.io",
  "https://sol.octile.eu.cc",
  "https://2048.octile.eu.cc",
  "https://mine.octile.eu.cc",
  "https://mj.octile.eu.cc",
  "https://map.octile.eu.cc",
  // Transport PWAs (10 apps)
  "https://iilha.github.io",
  "https://bus.transport-pwa.com",
  "https://etf.transport-pwa.com",
  "https://mrt.transport-pwa.com",
  "https://oil.transport-pwa.com",
  "https://rail.transport-pwa.com",
  "https://stock.transport-pwa.com",
  "https://thsr.transport-pwa.com",
  "https://youbike.transport-pwa.com",
  "https://weather.transport-pwa.com",
  "https://earthquake.transport-pwa.com",
  // Dev origins
  "http://localhost:8080",
  "http://localhost:8371",
  "http://127.0.0.1:8080",
  "http://127.0.0.1:8371",
]);

const HEALTH_CACHE_KEY = new Request("https://cache.internal/health", { method: "GET" });
const METRIC_BASE_URL = "https://metrics.internal/";
const FMP_API_KEY = "F1ySHAiguY0hZg89rrfpxywOZOqFg1bM";
const METRIC_WINDOW_MS = 60 * 1000;
const proxyUrl = 'http://158.101.65.52:55128';
let cachedHmacKeyPromise = null;
let cachedHmacSecret = null;

const SQUID_CONFIG = {
      host: 'opc.octile.eu.cc', // Squid 伺服器 IP 或 Domain
      port: 55128
    };
/**
 * 透過 Squid Proxy 建立 CONNECT Tunnel 並發送 HTTP/HTTPS 請求
 */
async function fetchViaSquid(targetUrl, squidConfig) {
  const url = new URL(targetUrl);
  const isHttps = url.protocol === 'https:';
  const targetHost = url.hostname;
  const targetPort = url.port || (isHttps ? '443' : '80');

  // 1. 建立 TCP 連線至外部 Squid Proxy
  const socket = connect({
    hostname: squidConfig.host,
    port: squidConfig.port,
  });

  const writer = socket.writable.getWriter();
  const reader = socket.readable.getReader();
  const encoder = new TextEncoder();
  const decoder = new TextDecoder();

  // 2. 向 Squid 發送 CONNECT 請求建立通道
  let connectReq = `CONNECT ${targetHost}:${targetPort} HTTP/1.1\r\n`;
  connectReq += `Host: ${targetHost}:${targetPort}\r\n`;

  if (squidConfig.auth) {
    const credentials = btoa(squidConfig.auth);
    connectReq += `Proxy-Authorization: Basic ${credentials}\r\n`;
  }
  connectReq += `User-Agent: CloudflareWorker\r\n\r\n`;

  await writer.write(encoder.encode(connectReq));

  // 讀取 Squid 回應 (期待 HTTP/1.1 200 Connection Established)
  let responseHeaderBuffer = '';
  while (true) {
    const { value, done } = await reader.read();
    if (done) throw new Error('Squid 代理伺服器提前中斷連線');
    responseHeaderBuffer += decoder.decode(value, { stream: true });
    if (responseHeaderBuffer.includes('\r\n\r\n')) break;
  }

  if (!responseHeaderBuffer.startsWith('HTTP/1.1 200') && !responseHeaderBuffer.startsWith('HTTP/1.0 200')) {
    throw new Error(`Squid 代理連線失敗: ${responseHeaderBuffer.split('\r\n')[0]}`);
  }

  // 釋放讀寫鎖，以便後續升級或傳輸
  writer.releaseLock();
  reader.releaseLock();

  // 3. 若目標是 HTTPS，將 TCP 通道升級為 TLS 連線
  let activeSocket = socket;
  if (isHttps) {
    activeSocket = socket.startTls({
      expectedServerHostname: targetHost
    });
  }

  // 4. 發送真正的 HTTP 請求
  const httpWriter = activeSocket.writable.getWriter();
  const httpReader = activeSocket.readable.getReader();

  const path = url.pathname + url.search;
  let httpRequest = `GET ${path} HTTP/1.1\r\n`;
  httpRequest += `Host: ${targetHost}\r\n`;
  httpRequest += `Connection: close\r\n`;
  httpRequest += `User-Agent: CloudflareWorker\r\n\r\n`;

  await httpWriter.write(encoder.encode(httpRequest));

  // 5. 讀取目標網站的回應內容
  let rawResponse = '';
  while (true) {
    const { value, done } = await httpReader.read();
    if (done) break;
    rawResponse += decoder.decode(value, { stream: true });
  }

  // 拆分 Header 與 Body
  const bodyIndex = rawResponse.indexOf('\r\n\r\n');
  return bodyIndex !== -1 ? rawResponse.slice(bodyIndex + 4) : rawResponse;
}

async function fetchStockPrice(symbols, retryCount = 0) {
    // FMP v3 經典即時報價端點
    const apiUrl = `https://financialmodelingprep.com/stable/search-exchange-variants?symbol=${symbols}&apikey=${FMP_API_KEY}`;
  
    try {
      const response = await fetchViaSquid(apiUrl, SQUID_CONFIG);
      
      if (!response.ok) {
        throw new Error(`FMP API responded with status: ${response.status}`);
      }

      const data = await response.json();
      // FMP 回傳通常為陣列 [{"symbol":"BTI", "price": 38.5, ...}]
      if (!Array.isArray(data) || data.length === 0) {
        return new Response(
          JSON.stringify({ error: "Symbol not found or no data available", symbols }), 
          {
            status: 404,
            headers: { 
              "Content-Type": "application/json", 
              "Access-Control-Allow-Origin": "*" 
            }
          }
        );
      }
      const quote = data[0];// 3. 整理輸出的 JSON 格式
      const result = {
        symbol: quote.symbol,
        name: quote.name,
        price: quote.price,
        changesPercentage: quote.changesPercentage,
        change: quote.change,
        dayLow: quote.dayLow,
        dayHigh: quote.dayHigh,
        yearHigh: quote.yearHigh,
        yearLow: quote.yearLow,
        marketCap: quote.marketCap,
        priceAvg50: quote.priceAvg50,
        priceAvg200: quote.priceAvg200,
        volume: quote.volume,
        avgVolume: quote.avgVolume,
        exchange: quote.exchange,
        open: quote.open,
        previousClose: quote.previousClose,
        eps: quote.eps,
        pe: quote.pe,
        timestamp: quote.timestamp,
      };
      return result;
    } catch (err) {
        throw new Error(`抓取 ${symbols} 股價失敗: !!!${err.message}!!!`);
    }
}

async function handleRequest(request, env) {
    const url = new URL(request.url);

    // --- Per-request context (no module-level mutable state) ---
    const reqOrigin = request.headers.get("Origin");
    const corsOrigin = (reqOrigin && (ALLOWED_ORIGINS.has(reqOrigin) || /^https:\/\/[a-z0-9-]+\.octile\.eu\.cc$/.test(reqOrigin))) ? reqOrigin : "*";
    const existingUUID = getCookieUUID(request);
    // Fallback for Android/iOS file:// protocol: extract UUID from query string
    const queryUUID = url.searchParams.get("uuid");

    // Legacy fallback: read body UUID for old Android clients (only for /score endpoint)
    // This preserves identity continuity for old APKs that don't send ?uuid or cookie
    let bodyUUID = null;
    let legacyScoreBody = null;

    // Save request.cf to ctx so it survives Request reconstruction (e.g., legacy /score transform)
    const cf = request.cf || {};

    if (request.method === "GET" && url.pathname === "/stock") {
      const ctx = { corsOrigin, cf, startTime: Date.now(), requestHeaders: request.headers };
      const cache = caches.default;
      const symbols = url.searchParams.get("symbols");
      const cacheKey = new Request(`https://cache.internal/yahoo?symbols=${symbols}`);

      let cached = await cache.match(cacheKey);
      if (cached) {
          return finalizeResponse(ctx, cached, { setCookie: false });
      }

      if (!symbols) {
          return finalizeResponse(ctx, new Response(JSON.stringify({ error: "缺少 symbols 參數" }), {
              status: 400,
              headers: { 
                  "Content-Type": "application/json", 
                  "Access-Control-Allow-Origin": "*",
                  "Cache-Control": "public, max-age=30"
              }
          }), { setCookie: false });
      }

      try {
          const results = await fetchStockPrice(symbols);
          return finalizeResponse(ctx, new Response(JSON.stringify(results), {
              status: 200,
              headers: {
                  "Content-Type": "application/json",
                  "Access-Control-Allow-Origin": "*"
              }
          }), { setCookie: false });
      } catch (err) {
          return finalizeResponse(ctx, new Response(JSON.stringify({
              error: `抓取 ${symbols} 股價失敗: ${err.message}`,
          }), {
              status: 500,
              headers: {
                  "Content-Type": "application/json",
                  "Access-Control-Allow-Origin": "*"
              }
          }), { setCookie: false });
      }
    } else if (request.method === "POST" && url.pathname === "/score" && !existingUUID && !queryUUID) {
      try {
        const body = await request.clone().json();
        legacyScoreBody = body;
        const candidateUUID = body.browser_uuid;
        // Validate UUID format (36 chars, standard UUID v4 pattern)
        if (candidateUUID && isValidUUID(candidateUUID)) {
          bodyUUID = candidateUUID;
        }
      } catch {
        // Invalid JSON or missing field - ignore and generate new UUID
      }
    }

    // Priority: cookie > query > body (legacy) > generate new
    // Consolidate UUID selection and source determination in one place
    let cookieUUID;
    let uuidSource;

    if (existingUUID) {
      cookieUUID = existingUUID;
      uuidSource = "cookie";
    } else if (queryUUID) {
      cookieUUID = queryUUID;
      uuidSource = "query";
    } else if (bodyUUID) {
      cookieUUID = bodyUUID;
      uuidSource = "body";
    } else {
      cookieUUID = crypto.randomUUID();
      uuidSource = "generated";
    }

    // isNewCookie = true if we didn't have a cookie before (includes body UUID case for migration)
    // This allows old Android clients to get a cookie set, enabling natural migration
    const isNewCookie = !existingUUID && cookieUUID !== null;
    const isAllowedOrigin = corsOrigin !== "*";

    const ctx = { corsOrigin, cookieUUID, isNewCookie, isAllowedOrigin, uuidSource, cf, startTime: Date.now(), requestHeaders: request.headers };

    // Lightweight global request counter
    try {
      await incrementRouteMetric("requests");
    } catch (_) {}

    // Debug endpoint to verify request.cf is populated (requires METRICS_SECRET)
    if (url.pathname === "/whereami") {
      const provided = request.headers.get("X-Metrics-Secret");
      if (!env.METRICS_SECRET || env.METRICS_SECRET !== provided) {
        return errorResponse(ctx, 403, "Forbidden");
      }
      return finalizeResponse(ctx, new Response(JSON.stringify({ cf: request.cf || null }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }), { setCookie: false });
    }

    // CORS preflight
    if (request.method === "OPTIONS") {
      // Special handling for /events endpoint (custom headers)
      if (url.pathname === "/events") {
        return handleEventsOptions(ctx);
      }
      return finalizeResponse(ctx, new Response(null, { status: 204 }), { setCookie: false });
    }

    // --- Force update version gate (Layer 2) ---
    // MIN_VERSION_CODE is set via wrangler secret; 0 or absent = disabled
    const minVersion = parseInt(env.MIN_VERSION_CODE || "0", 10);
    if (minVersion > 0) {
      const clientVersion = parseInt(request.headers.get("X-App-Version") || "0", 10);
      const isWhitelisted = VERSION_GATE_WHITELIST.some(p => url.pathname === p || url.pathname.startsWith(p));
      if (clientVersion > 0 && clientVersion < minVersion && !isWhitelisted) {
        return finalizeResponse(ctx, new Response(JSON.stringify({
          error: "UPDATE_REQUIRED",
          minVersionCode: minVersion,
          forceReason: env.FORCE_REASON || "",
        }), {
          status: 426,
          headers: { "Content-Type": "application/json" },
        }));
      }
    }

    // Route: GET /config/steam — feature flags for Steam client
    if (request.method === "GET" && url.pathname === "/config/steam") {
      return handleSteamConfig(env, ctx);
    }

    // Route: POST /score — submit score (proxied + validated) [Octile legacy]
    if (request.method === "POST" && url.pathname === "/score") {
      return handleScoreSubmit(request, env, ctx, legacyScoreBody);
    }

    // Route: POST /scores — unified score submission for all games
    if (request.method === "POST" && url.pathname === "/scores") {
      return handleUnifiedScoreSubmit(request, env, ctx);
    }

    // Route: POST /sudoku/score — Sudoku game score (redirects to /scores)
    if (request.method === "POST" && url.pathname === "/sudoku/score") {
      return handleUnifiedScoreSubmit(request, env, ctx, "sudoku");
    }

    // Route: POST /2048/score — 2048 game score (redirects to /scores)
    if (request.method === "POST" && url.pathname === "/2048/score") {
      return handleUnifiedScoreSubmit(request, env, ctx, "2048");
    }

    // Route: GET /health — lightweight backend health check
    if (request.method === "GET" && url.pathname === "/health") {
      return handleHealth(env, ctx);
    }

    // Route: GET /metrics — internal worker route counters
    if (request.method === "GET" && url.pathname === "/metrics") {
      return handleMetrics(env, ctx);
    }

    // Route: GET /puzzle/{n} — proxy individual puzzle
    const puzzleMatch = url.pathname.match(/^\/puzzle\/(\d+)$/);
    if (request.method === "GET" && puzzleMatch) {
      return proxyToBackend(request, env, ctx, url.pathname);
    }

    // Route: GET /levels — level counts
    if (request.method === "GET" && url.pathname === "/levels") {
      return proxyToBackend(request, env, ctx, url.pathname);
    }

    // Route: GET /level/{name}/puzzle/{slot} — level-based puzzle
    const levelMatch = url.pathname.match(/^\/level\/(easy|medium|hard|hell)\/puzzle\/(\d+)$/);
    if (request.method === "GET" && levelMatch) {
      return proxyToBackend(request, env, ctx, url.pathname);
    }

    // Route: GET /scoreboard, GET /puzzles, GET /leaderboard, GET /version — pass through to backend
    if (request.method === "GET" && (url.pathname === "/scoreboard" || url.pathname === "/puzzles" || url.pathname === "/leaderboard" || url.pathname === "/version")) {
      return proxyToBackend(request, env, ctx, url.pathname);
    }

    // Route: GET /player/{uuid}/stats, GET /player/{uuid}/elo — player stats
    const playerMatch = url.pathname.match(/^\/player\/[^/]+\/(stats|elo)$/);
    if (request.method === "GET" && playerMatch) {
      return proxyToBackend(request, env, ctx, url.pathname);
    }

    // Route: POST /auth/session — exchange Turnstile token for session JWT
    // MUST come before generic /auth/* catch-all
    if (request.method === "POST" && url.pathname === "/auth/session") {
      return handleSessionBootstrap(request, env, ctx);
    }

    // Route: /auth/*, /sync/*, /league/* — proxy auth, sync, and league endpoints
    if (url.pathname.startsWith("/auth/") || url.pathname.startsWith("/sync/") || url.pathname.startsWith("/league/") || url.pathname.startsWith("/iap/") || url.pathname.startsWith("/grandfather/")) {
      return proxyAuthToBackend(request, env, ctx, url.pathname);
    }

    // Route: GET /daily-challenge/* — daily challenge puzzle + scoreboard
    if (request.method === "GET" && url.pathname.startsWith("/daily-challenge/")) {
      return proxyToBackend(request, env, ctx, url.pathname);
    }

    // Route: POST /feedback — submit feedback
    if (request.method === "POST" && url.pathname === "/feedback") {
      return proxyAuthToBackend(request, env, ctx, url.pathname);
    }

    // Route: POST /events — event tracking for transport PWAs
    if (request.method === "POST" && url.pathname === "/events") {
      return handleEventSubmission(request, env, ctx);
    }

    return finalizeResponse(ctx, new Response(JSON.stringify({ error: "not found" }), {
      status: 404,
      headers: { "Content-Type": "application/json" },
    }), { setCookie: false });
}

export default {
  async fetch(request, env, ctx) {
    try {
      return await handleRequest(request, env);
    } catch (err) {
      console.error('[worker] uncaught', err);
      const url = new URL(request.url);
      const payload = JSON.stringify({
        message: String(err && err.message || err),
        stack: String(err && err.stack || ''),
        fingerprint: String(err && err.message || err).slice(0, 120) + ' ' + url.pathname,
        path: url.pathname,
        method: request.method,
        origin: request.headers.get('Origin'),
        time: new Date().toISOString(),
      });
      const sendAlert = (async () => {
        if (!env.WORKER_HMAC_SECRET) return;
        const ts = Math.floor(Date.now() / 1000).toString();
        const sig = await hmacSign(payload + ts, env.WORKER_HMAC_SECRET);
        const origin = env.BACKEND_ORIGIN || 'https://m.taleon.work.gd';
        await fetch(origin + '/octile/internal/alert', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json',
                     'X-Worker-Signature': sig, 'X-Worker-Timestamp': ts },
          body: payload,
        });
      })().catch(e => console.error('[worker] alert failed', e));
      if (ctx && ctx.waitUntil) ctx.waitUntil(sendAlert);
      const reqOrigin = request.headers.get('Origin') || '';
      const corsOrigin = (ALLOWED_ORIGINS.has(reqOrigin)
        || /^https:\/\/[a-z0-9-]+\.octile\.eu\.cc$/.test(reqOrigin)) ? reqOrigin : '*';
      const headers = { 'Content-Type': 'application/json',
                        'Access-Control-Allow-Origin': corsOrigin };
      if (corsOrigin !== '*') headers['Access-Control-Allow-Credentials'] = 'true';
      return new Response(JSON.stringify({ detail: 'internal error' }),
                          { status: 500, headers });
    }
  },
};

// ---------------------------------------------------------------------------
// Steam config — KV-backed feature flags with hardcoded fallback
// ---------------------------------------------------------------------------

const STEAM_CONFIG_KV_KEY = "steam_config_v1";

const DEFAULT_STEAM_FLAGS = {
  config_version: 1,
  demo: false,
  steam: {
    phase: "phase1",
    ttl_seconds: 300,
    features: {
      energy: false,
      diamond_multiplier: false,
      daily_tasks: false,
      league: false,
      inbox: false,
      elo_profile: false,
      rating_leaderboard: false,
      gamepad: true,
    }
  }
};

async function handleSteamConfig(env, ctx) {
  let flags = null;
  if (env.STEAM_CONFIG) {
    try {
      flags = await env.STEAM_CONFIG.get(STEAM_CONFIG_KV_KEY, { type: "json" });
    } catch (_) {
      flags = null;
    }
  }
  if (!flags) flags = DEFAULT_STEAM_FLAGS;
  return finalizeResponse(ctx, new Response(JSON.stringify(flags), {
    headers: {
      "Content-Type": "application/json",
      "Cache-Control": "public, max-age=300, stale-while-revalidate=60"
    }
  }), { setCookie: false });
}

// ---------------------------------------------------------------------------
// Health check — proxy to backend, return only { status }
// ---------------------------------------------------------------------------

async function handleHealth(env, ctx) {
  const cache = caches.default;
  await incrementRouteMetric("health");
  let cached = await cache.match(HEALTH_CACHE_KEY);
  if (cached) return finalizeResponse(ctx, cached.clone(), { setCookie: false });

  try {
    const versionResp = await fetchWithBackendFallback(env, "/version", { signal: AbortSignal.timeout(5000) });
    if (!versionResp.ok) {
      // Don't cache errors — bypass cache and return immediately
      await cache.delete(HEALTH_CACHE_KEY);
      return finalizeResponse(ctx, new Response(JSON.stringify({ status: "error" }), {
        status: 502,
        headers: { "Content-Type": "application/json" },
      }), { setCookie: false });
    }
    const vd = await versionResp.json();
    const body = { status: "ok" };
    if (vd.data_version) body.data_version = vd.data_version;
    if (vd.ordering_id) body.ordering_id = vd.ordering_id;
    const response = new Response(JSON.stringify(body), {
      status: 200,
      headers: {
        "Content-Type": "application/json",
        "Cache-Control": "public, max-age=60, stale-while-revalidate=30",
      },
    });
    // Only cache successful responses
    if (body.status === "ok") {
      await cache.put(HEALTH_CACHE_KEY, response.clone());
    }
    return finalizeResponse(ctx, response, { setCookie: false });
  } catch {
    // Don't cache errors
    await cache.delete(HEALTH_CACHE_KEY);
    return finalizeResponse(ctx, new Response(JSON.stringify({ status: "error" }), {
      status: 502,
      headers: { "Content-Type": "application/json" },
    }), { setCookie: false });
  }
}

// ---------------------------------------------------------------------------
// Score submission handler
// ---------------------------------------------------------------------------

async function handleScoreSubmit(request, env, ctx, legacyBody = null) {
  let body = legacyBody;
  if (!body) {
    try {
      body = await request.json();
    } catch {
      return errorResponse(ctx, 400, "invalid JSON");
    }
  }

  // Transform legacy Octile payload to unified format
  const unifiedBody = {
    game_id: "octile",
    browser_uuid: body.browser_uuid || crypto.randomUUID(),
    submission_id: body.submission_id || crypto.randomUUID(),
    score_value: body.resolve_time,
    time_seconds: body.resolve_time,
    platform: body.platform || "web",
    ota_version: body.ota_version_code || null,
    game_data: {
      puzzle_number: body.puzzle_number,
      solution: body.solution,
      moves: body.moves,
      resolve_time: body.resolve_time,
      elo_before: body.elo_before,
      elo_after: body.elo_after,
      elo_change: body.elo_change,
      app_version_code: Number.isInteger(body.app_version_code) ? body.app_version_code : null,
      native_version_code: Number.isInteger(body.native_version_code) ? body.native_version_code : null,
    },
    client_timestamp: body.timestamp_utc || new Date().toISOString(),
  };

  // Forward to unified handler (bypasses Turnstile, uses HMAC only)
  return handleUnifiedScoreSubmit(request, env, ctx, null, unifiedBody);
}

// ---------------------------------------------------------------------------
// Unified score submission (all games)
// ---------------------------------------------------------------------------

async function handleUnifiedScoreSubmit(request, env, ctx, forceGameId = null, parsedBody = null) {
  // Parse request body if not already provided
  let body = parsedBody;
  if (!body) {
    try {
      body = await request.json();
    } catch (_) {
      return errorResponse(ctx, 400, "invalid json body");
    }
  }

  // If forceGameId is provided (e.g., from /sudoku/score alias), inject it
  if (forceGameId) {
    body.game_id = forceGameId;
  }

  // Validate required fields
  if (!body.game_id || !body.browser_uuid || !body.submission_id || body.score_value === undefined) {
    return errorResponse(ctx, 400, "missing required fields (game_id, browser_uuid, submission_id, score_value)");
  }

  await incrementRouteMetric("scores");

  // Generate correlation ID for request tracing (or reuse client-provided one)
  const requestId = request.headers.get("X-Request-ID") || crypto.randomUUID();

  // Extract Cloudflare geo data from ctx.cf (survives Request reconstruction)
  const cf = ctx.cf || {};
  const geoData = {
    country: cf.country || null,       // ISO 3166-1 alpha-2 (e.g., 'US', 'CN')
    region: cf.region || null,         // Region/state (e.g., 'California', 'Beijing')
    city: cf.city || null,             // City name (e.g., 'San Francisco')
    colo: cf.colo || null,             // Cloudflare colo code (e.g., 'SJC', 'LAX')
    timezone: cf.timezone || null,     // IANA timezone (e.g., 'America/Los_Angeles')
  };

  // UUID source already determined in ctx (for backend logging)
  const uuidSource = ctx.uuidSource || "unknown";

  // Prepare payload for backend
  const payload = JSON.stringify(body);

  // CRITICAL SECURITY: Generate HMAC signature to prove request came from worker
  // Prevents direct backend bypass attacks
  if (!env.WORKER_HMAC_SECRET) {
    return errorResponse(ctx, 500, "server misconfigured (missing HMAC secret)");
  }

  const timestamp = Math.floor(Date.now() / 1000).toString();
  const signature = await hmacSign(payload + timestamp, env.WORKER_HMAC_SECRET);

  // Forward to backend unified endpoint (with CN fallback)
  const headers = buildForwardHeaders(request, ctx, { json: true, includeAuth: true }, geoData, uuidSource);

  // Add security and tracing headers
  headers["X-Request-ID"] = requestId;
  headers["X-Worker-Signature"] = signature;
  headers["X-Worker-Timestamp"] = timestamp;

  const backendResp = await fetchWithBackendFallback(env, "/scores", {
    method: "POST",
    headers,
    body: payload,
  });

  return finalizeResponse(ctx, backendResp);
}

// ---------------------------------------------------------------------------
// Turnstile verification
// ---------------------------------------------------------------------------

async function verifyTurnstile(token, secret, clientIP) {
  const resp = await fetch("https://challenges.cloudflare.com/turnstile/v0/siteverify", {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({
      secret: secret,
      response: token,
      remoteip: clientIP,
    }),
  });
  const data = await resp.json();
  return data.success === true;
}

// ---------------------------------------------------------------------------
// IP rate limiting via KV
// ---------------------------------------------------------------------------

async function checkIPRateLimit(kv, ip, maxRequests = 10, namespace = "rl") {
  const key = `${namespace}:${ip}`;
  const record = await kv.get(key);

  if (record) {
    const count = parseInt(record, 10);
    if (count >= maxRequests) {
      return true;
    }
    // NOTE: Race condition — concurrent requests may both read count < max
    // and both write count+1. KV lacks atomic increment, so occasional
    // under-counting is possible. Acceptable for a soft rate limiter.
    await kv.put(key, (count + 1).toString(), { expirationTtl: 60 });
  } else {
    await kv.put(key, "1", { expirationTtl: 60 });
  }
  return false;
}

// Convenience wrapper: only invoke KV rate-limit when configured.
async function rateLimitIfConfigured(env, ip, maxRequests = 10, namespace = "rl") {
  if (!ip) return true;
  if (!env || !env.RATE_LIMIT) return false;
  try {
    return await checkIPRateLimit(env.RATE_LIMIT, ip, maxRequests, namespace);
  } catch (e) {
    // If KV fails, conservatively allow the request (avoid accidental 5xx due to KV)
    console.error('[RateLimit] KV check failed:', e);
    return false;
  }
}

// ---------------------------------------------------------------------------
// HMAC signing
// ---------------------------------------------------------------------------

async function getHmacKey(secret) {
  if (!cachedHmacKeyPromise || cachedHmacSecret !== secret) {
    cachedHmacSecret = secret;
    const encoder = new TextEncoder();
    cachedHmacKeyPromise = crypto.subtle.importKey(
      "raw",
      encoder.encode(secret),
      { name: "HMAC", hash: "SHA-256" },
      false,
      ["sign"],
    );
  }
  return cachedHmacKeyPromise;
}

async function hmacSign(message, secret) {
  const encoder = new TextEncoder();
  const key = await getHmacKey(secret);
  const sig = await crypto.subtle.sign("HMAC", key, encoder.encode(message));
  return btoa(String.fromCharCode(...new Uint8Array(sig)));
}

// ---------------------------------------------------------------------------
// JWT helpers
// ---------------------------------------------------------------------------

// Base64url encoding (JWT standard - NOT plain base64)
function base64url(str) {
  return btoa(str)
    .replace(/\+/g, '-')
    .replace(/\//g, '_')
    .replace(/=+$/, '');
}

async function createJWT(claims, secret) {
  const header = { alg: "HS256", typ: "JWT" };
  const encodedHeader = base64url(JSON.stringify(header));
  const encodedClaims = base64url(JSON.stringify(claims));
  const data = `${encodedHeader}.${encodedClaims}`;

  const signature = await hmacSign(data, secret);
  const encodedSig = base64url(atob(signature)); // hmacSign returns base64, convert to base64url

  return `${data}.${encodedSig}`;
}

async function verifyJWT(token, secret) {
  const parts = token.split('.');
  if (parts.length !== 3) return null;

  const [encodedHeader, encodedClaims, encodedSig] = parts;
  const data = `${encodedHeader}.${encodedClaims}`;

  const expectedSig = await hmacSign(data, secret);
  const normalizedExpected = base64url(atob(expectedSig));

  // Timing-safe comparison (prevent side-channel attacks)
  const encoder = new TextEncoder();
  const sigBytes = encoder.encode(encodedSig);
  const expectedBytes = encoder.encode(normalizedExpected);

  if (sigBytes.length !== expectedBytes.length) return null;

  try {
    const isValid = await crypto.subtle.timingSafeEqual(sigBytes, expectedBytes);
    if (!isValid) return null;
  } catch {
    return null; // timingSafeEqual throws if lengths mismatch (already checked above)
  }

  try {
    // Decode base64url (convert back to base64 first)
    const base64Claims = encodedClaims
      .replace(/-/g, '+')
      .replace(/_/g, '/');
    const claims = JSON.parse(atob(base64Claims));

    // Verify standard claims
    if (claims.iss !== "octile-worker") return null;
    if (claims.aud !== "events") return null;
    if (claims.exp && claims.exp * 1000 < Date.now()) return null; // Expired

    return claims;
  } catch {
    return null;
  }
}

async function sha256(message) {
  const encoder = new TextEncoder();
  const data = encoder.encode(message);
  const hash = await crypto.subtle.digest("SHA-256", data);
  return btoa(String.fromCharCode(...new Uint8Array(hash)));
}

// ---------------------------------------------------------------------------
// Backend fetch with China route fallback
// ---------------------------------------------------------------------------

async function fetchWithBackendFallback(env, pathname, init = {}) {
  const primaryOrigin = env.BACKEND_CN || env.BACKEND_ORIGIN || "https://m.taleon.work.gd";
  const fallbackOrigin = env.BACKEND_ORIGIN || "https://m.taleon.work.gd";
  const primaryUrl = primaryOrigin + "/octile" + pathname;
  const fallbackUrl = fallbackOrigin + "/octile" + pathname;

  // Fast path: no separate CN route configured
  if (primaryUrl === fallbackUrl) {
    return fetch(primaryUrl, init);
  }

  const tap = { ...init, signal: AbortSignal.timeout(3000) };
  try {
    const resp = await fetch(primaryUrl, tap);
    if (resp.status >= 500) {
      console.warn(`[Fallback] Primary returned ${resp.status}, falling back to ${fallbackUrl}`);
      const { signal: _, ...fallbackTap } = init;
      return fetch(fallbackUrl, fallbackTap);
    }
    return resp;
  } catch (e) {
    console.warn(`[Fallback] Primary failed: ${e.message}, falling back to ${fallbackUrl}`);
    const { signal: _, ...fallbackTap } = init;
    return fetch(fallbackUrl, fallbackTap);
  }
}

// ---------------------------------------------------------------------------
// Proxy GET requests to backend
// ---------------------------------------------------------------------------

async function proxyToBackend(request, env, ctx, pathname) {
  const url = new URL(request.url);
  await incrementRouteMetric("proxy");
  const headers = buildForwardHeaders(request, ctx);
  const resp = await fetchWithBackendFallback(env, pathname + url.search, { headers });
  return finalizeResponse(ctx, resp.clone(), { setCookie: false });
}

// ---------------------------------------------------------------------------
// Proxy auth requests to backend (POST/DELETE body + Authorization header)
// ---------------------------------------------------------------------------

async function proxyAuthToBackend(request, env, ctx, pathname) {
  const url = new URL(request.url);
  await incrementRouteMetric("auth");
  const headers = buildForwardHeaders(request, ctx, { json: true, includeAuth: true });

  const init = { method: request.method, headers, redirect: "manual" };
  if (request.method !== "GET" && request.method !== "HEAD") {
    init.body = await request.text(); // buffer body for fallback retry
  }

  const resp = await fetchWithBackendFallback(env, pathname + url.search, init);

  // Pass through redirects (e.g. Google OAuth)
  if (resp.status >= 300 && resp.status < 400) {
    return finalizeResponse(ctx, new Response(null, {
      status: resp.status,
      headers: { "Location": resp.headers.get("Location") || "" },
    }), { setCookie: false });
  }

  return finalizeResponse(ctx, resp.clone());
}

// ---------------------------------------------------------------------------
// Session bootstrap (Turnstile → JWT)
// ---------------------------------------------------------------------------

async function handleSessionBootstrap(request, env, ctx) {
  try {
    const body = await request.json();
    await incrementRouteMetric("sessions");

    // Validate required fields
    if (!body.turnstile_token || !body.device_info?.browser_uuid) {
      return errorResponse(ctx, 400, "Missing turnstile_token or device_info");
    }

    // Verify Turnstile token
    const clientIP = getClientIP(request);
    if (!clientIP) {
      return errorResponse(ctx, 403, "Unable to verify request origin");
    }

    if (!env.CF_TURNSTILE_SECRET) {
      return errorResponse(ctx, 500, "Server misconfigured (missing Turnstile secret)");
    }

    const turnstileValid = await verifyTurnstile(body.turnstile_token, env.CF_TURNSTILE_SECRET, clientIP);
    if (!turnstileValid) {
      return errorResponse(ctx, 403, "Invalid Turnstile token");
    }

    // Rate limit: prevent session token farming (stricter than event rate limit)
    if (await rateLimitIfConfigured(env, clientIP, 5, "rl:session")) {
      return errorResponse(ctx, 429, "Too many session requests");
    }

    // Generate device fingerprint hash
    const fingerprintHash = await sha256(JSON.stringify(body.device_info.fingerprint || {}));

    // Create JWT (P0: 6h expiry for tighter security boundary)
    const jti = crypto.randomUUID();
    const iat = Math.floor(Date.now() / 1000);
    const exp = iat + 21600; // 6h (not 24h - reduces token leak impact)

    // Hash IP for privacy (don't store plaintext)
    const ipHash = await sha256(clientIP);

    const claims = {
      iss: "octile-worker",
      aud: "events",
      jti,
      sub: body.device_info.browser_uuid,
      ip_hash: ipHash,
      platform: body.device_info.platform || "web",
      fingerprint: fingerprintHash,
      iat,
      exp,
    };

    if (!env.WORKER_HMAC_SECRET) {
      return errorResponse(ctx, 500, "Server misconfigured (missing HMAC secret)");
    }

    const sessionToken = await createJWT(claims, env.WORKER_HMAC_SECRET);

    // Store session metadata in KV (24h TTL for device trust window)
    if (env.SESSION_STORE) {
      try {
        await env.SESSION_STORE.put(`session:${jti}`, JSON.stringify({
          browser_uuid: body.device_info.browser_uuid,
          ip: clientIP,
          platform: body.device_info.platform || "web",
          fingerprint: fingerprintHash,
          turnstile_issued_at: new Date(iat * 1000).toISOString(),
          created_at: new Date(iat * 1000).toISOString(),
          last_used: new Date(iat * 1000).toISOString(),
          risk_score: 0,
          ip_changes: 0,
        }), { expirationTtl: 86400 }); // Keep 24h for device trust
      } catch (e) {
        console.error('[Session] KV store failed:', e);
        // Continue anyway - session token still works without KV (no revocation capability)
      }
    }

    return finalizeResponse(ctx, new Response(JSON.stringify({
      session_token: sessionToken,
      expires_at: new Date(exp * 1000).toISOString(),
    }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    }));
  } catch (e) {
    console.error('[Session] Bootstrap failed:', e);
    return errorResponse(ctx, 500, "Session creation failed");
  }
}

// ---------------------------------------------------------------------------
// Event tracking (transport PWAs)
// ---------------------------------------------------------------------------

async function handleEventsOptions(ctx) {
  // CORS preflight for custom headers (session token + turnstile)
  if (!ctx.isAllowedOrigin) {
    return finalizeResponse(ctx, new Response(JSON.stringify({ detail: "Origin not allowed" }), {
      status: 403,
      headers: { "Content-Type": "application/json" },
    }), { setCookie: false });
  }

  const headers = new Headers();
  setCorsHeaders(headers, ctx);
  headers.set("Access-Control-Allow-Methods", "POST, OPTIONS");
  headers.set("Access-Control-Allow-Headers", "Content-Type, X-Player-UUID, X-Turnstile-Token, X-Session-Token");
  headers.set("Access-Control-Max-Age", "86400");

  return finalizeResponse(ctx, new Response(null, {
    status: 204,
    headers,
  }), { setCookie: false });
}

async function handleEventSubmission(request, env, ctx) {
  try {
    // --- Two-path origin gate (MUST run before parsing) ---
    const origin = request.headers.get("Origin");
    const hasOrigin = !!origin && origin !== "null"; // "null" string counts as no-origin
    const clientIP = getClientIP(request);

    if (hasOrigin) {
      // Path A: Browser with Origin → must be allowlisted
      if (!ctx.isAllowedOrigin) {
        return errorResponse(ctx, 403, "Origin not allowed");
      }

      // Standard rate limit for allowlisted origins (protects against XSS/automation)
      if (await rateLimitIfConfigured(env, clientIP, 10, "rl")) {
        return errorResponse(ctx, 429, "Rate limit exceeded");
      }
    } else {
      // Path B: No Origin (WebView/file://) → require session token or Turnstile
      const sessionToken = request.headers.get("X-Session-Token");
      const turnstileToken = request.headers.get("X-Turnstile-Token");

      if (sessionToken) {
        // New path: Verify session JWT
        if (!env.WORKER_HMAC_SECRET) {
          return errorResponse(ctx, 500, "Server misconfigured (missing HMAC secret)");
        }

        const claims = await verifyJWT(sessionToken, env.WORKER_HMAC_SECRET);
        if (!claims) {
          return errorResponse(ctx, 401, "Invalid or expired session token");
        }

        // Optional: Check session in KV (for revocation + risk scoring)
        const currentIPHash = await sha256(clientIP);
        let ipMismatch = false;

        if (env.SESSION_STORE) {
          try {
            const session = await env.SESSION_STORE.get(`session:${claims.jti}`);
            if (!session) {
              return errorResponse(ctx, 401, "Session revoked");
            }

            // Update last_used timestamp + track IP changes
            const sessionData = JSON.parse(session);
            sessionData.last_used = new Date().toISOString();

            // P1: IP mismatch → risk signal (compare hashes)
            if (claims.ip_hash !== currentIPHash) {
              ipMismatch = true;
              sessionData.ip_changes = (sessionData.ip_changes || 0) + 1;
              console.warn('[Session] IP changed (hash mismatch), total changes:', sessionData.ip_changes);
            }

            await env.SESSION_STORE.put(`session:${claims.jti}`, JSON.stringify(sessionData), {
              expirationTtl: 86400,
            });
          } catch (e) {
            console.error('[Session] KV check failed:', e);
            // Continue anyway - token is still valid even if KV fails
          }
        } else {
          // No KV available, still check IP for logging
          if (claims.ip_hash !== currentIPHash) {
            ipMismatch = true;
            console.warn('[Session] IP changed (KV unavailable, hash mismatch)');
          }
        }

        // P1: IP mismatch → stricter rate limit (10/min instead of 30/min)
        if (ipMismatch && await rateLimitIfConfigured(env, clientIP, 10, "rl:events")) {
          return errorResponse(ctx, 429, "Rate limit exceeded (IP changed)");
        }

      } else if (turnstileToken) {
        // Legacy path: Verify Turnstile directly
        if (!clientIP) {
          return errorResponse(ctx, 403, "Unable to verify request origin");
        }

        if (!env.CF_TURNSTILE_SECRET) {
          return errorResponse(ctx, 500, "Server misconfigured (missing Turnstile secret)");
        }

        const turnstileValid = await verifyTurnstile(turnstileToken, env.CF_TURNSTILE_SECRET, clientIP);
        if (!turnstileValid) {
          return errorResponse(ctx, 403, "Invalid Turnstile token");
        }

        // Stricter rate limit for no-origin requests (30/min vs 10/min for scores)
        if (await rateLimitIfConfigured(env, clientIP, 30, "rl:events")) {
          return errorResponse(ctx, 429, "Rate limit exceeded");
        }
      } else {
        return errorResponse(ctx, 403, "Authentication required (X-Session-Token or X-Turnstile-Token)");
      }
    }

    const lengthHeader = request.headers.get("Content-Length");
    if (lengthHeader) {
      const lengthValue = parseInt(lengthHeader, 10);
      if (!Number.isNaN(lengthValue) && lengthValue > 4096) {
        return errorResponse(ctx, 413, "Event payload too large (max 4KB)");
      }
    }

    const body = await request.json();
    const bodyString = JSON.stringify(body);
    const bodyBytes = new TextEncoder().encode(bodyString).length;
    if (bodyBytes > 4096) {
      return errorResponse(ctx, 413, "Event payload too large (max 4KB)");
    }

    // Validate required fields (browser_uuid is optional, worker provides it)
    if (!body.app_id || !body.event_type || !body.event_name) {
      return errorResponse(ctx, 400,
        "Missing required fields: app_id, event_type, event_name");
    }

    // --- Event shape guard (backend trusts HMAC; validation lives here) ---
    const ALLOWED_EVENT_APPS = new Set(["bus","etf","rail","thsr","mrt","oil","earthquake","youbike","weather","stock","octile"]);
    if (!ALLOWED_EVENT_APPS.has(body.app_id)) {
      return errorResponse(ctx, 400, "Unknown app_id");
    }
    if (body.app_id === "octile") {
      if (!["level_start", "level_abandon", "shop_view", "shop_click",
            "purchase_success", "purchase_fail", "grandfather_claim"].includes(body.event_name)) {
        return errorResponse(ctx, 400, "Unknown event_name");
      }
      const pr = (body.event_props && typeof body.event_props === "object") ? body.event_props : {};
      const intIn = (v, lo, hi) => Number.isInteger(v) && v >= lo && v <= hi ? v : null;
      body.event_props = {
        level: ["easy","medium","hard","hell","village"].includes(pr.level) ? pr.level : null,
        slot: intIn(pr.slot, 1, 20000),
        puzzle_number: intIn(pr.puzzle_number, 0, 1000000),
        elapsed_sec: intIn(pr.elapsed_sec, 0, 86400),
        moves: intIn(pr.moves, 0, 100000),
        ota_version: intIn(pr.ota_version, 0, 100000),
        product_id: ["world_medium","world_hard","world_hell","world_all",
          "diamonds_300","diamonds_1000","diamonds_3600"].includes(pr.product_id)
          ? pr.product_id : null,
      };
    }

    // Worker's cookie UUID is authoritative (prevents identity spoofing)
    // Fallback hierarchy: cookie (trustworthy) > client (migration) > random (new session)
    const effectiveUUID = ctx.cookieUUID || body.browser_uuid || crypto.randomUUID();

    await incrementRouteMetric("events");

    // Transform to unified score format (Fix #1: namespaced game_id)
    const scorePayload = {
      game_id: body.app_id === 'octile' ? 'game_octile' : 'tpwa_' + body.app_id,
      client_type: body.app_id === 'octile' ? 'game' : 'transport-pwa',
      browser_uuid: effectiveUUID, // Worker-controlled, not client
      submission_id: body.submission_id || crypto.randomUUID(),
      score_value: 0,
      time_seconds: 0,  // Fix #6: Not null
      platform: body.platform || 'web',
      ota_version: normalizeOtaVersion(body.event_props?.ota_version),
      game_data: normalizeGameData({
        event_type: body.event_type,
        event_name: body.event_name,
        event_props: body.event_props || {},
        client_timestamp: body.timestamp_utc,
        client_uuid: body.browser_uuid, // Keep original for migration tracking
      }),
      client_timestamp: body.timestamp_utc || new Date().toISOString()
    };

    // Forward to backend /octile/scores (with CN fallback)
    const timestamp = Math.floor(Date.now() / 1000).toString(); // Seconds (match /scores behavior)
    const hmacPayload = JSON.stringify(scorePayload);
    let signature = "";
    if (env.WORKER_HMAC_SECRET) {
      signature = await hmacSign(hmacPayload + timestamp, env.WORKER_HMAC_SECRET);
    }

    const headers = {
      "Content-Type": "application/json",
      "X-Player-UUID": effectiveUUID, // Worker-controlled
      "X-Forwarded-For": clientIP,
      "X-Real-IP": clientIP,
      "X-Worker-Signature": signature,
      "X-Worker-Timestamp": timestamp
    };

    // Add geo data if available
    if (ctx.cf) {
      if (ctx.cf.country) headers["X-Geo-Country"] = ctx.cf.country;
      if (ctx.cf.region) headers["X-Geo-Region"] = ctx.cf.region;
      if (ctx.cf.city) headers["X-Geo-City"] = ctx.cf.city;
      if (ctx.cf.colo) headers["X-Geo-Colo"] = ctx.cf.colo;
      if (ctx.cf.timezone) headers["X-Geo-Timezone"] = ctx.cf.timezone;
    }

    const response = await fetchWithBackendFallback(env, "/scores", {
      method: "POST",
      headers,
      body: hmacPayload
    });

    return finalizeResponse(ctx, response.clone());

  } catch (e) {
    console.error('Event submission error:', e);
    return errorResponse(ctx, 500, "Event submission failed");
  }
}

function normalizeOtaVersion(val) {
  if (val === null || val === undefined) return null;
  const parsed = parseInt(val);
  return isNaN(parsed) ? null : parsed;
}

function normalizeGameData(data) {
  if (typeof data !== 'object' || data === null) return {};
  if (JSON.stringify(data).length > 3000) return {};
  return data;
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function buildForwardHeaders(request, ctx, opts = {}, geoData = null, uuidSource = null) {
  const clientIP = getClientIP(request);
  const headers = {
    "User-Agent": request.headers.get("User-Agent") || "",
    "X-Forwarded-For": clientIP,
    "X-Real-IP": clientIP,
  };
  if (opts.json) {
    headers["Content-Type"] = "application/json";
  }
  if (ctx.cookieUUID) {
    headers["X-Player-UUID"] = ctx.cookieUUID;
  }
  if (opts.includeAuth) {
    const auth = request.headers.get("Authorization");
    if (auth) headers["Authorization"] = auth;
  }

  // Forward geo data if provided
  if (geoData) {
    if (geoData.country) headers["X-Geo-Country"] = geoData.country;
    if (geoData.region) headers["X-Geo-Region"] = geoData.region;
    if (geoData.city) headers["X-Geo-City"] = geoData.city;
    if (geoData.colo) headers["X-Geo-Colo"] = geoData.colo;
    if (geoData.timezone) headers["X-Geo-Timezone"] = geoData.timezone;
  }

  // Forward UUID source for backend logging
  if (uuidSource) {
    headers["X-UUID-Source"] = uuidSource;
  }

  return headers;
}

function setCorsHeaders(headers, ctx) {
  headers.set("Access-Control-Allow-Origin", ctx.corsOrigin);
  headers.set("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS");
  headers.set("Access-Control-Allow-Headers", "Content-Type, Authorization, X-App-Version, X-Player-UUID, X-Turnstile-Token, X-Session-Token");
  if (ctx.isAllowedOrigin) {
    headers.set("Access-Control-Allow-Credentials", "true");
  }
  headers.set("Access-Control-Expose-Headers", "X-Cookie-UUID");
}

function finalizeResponse(ctx, response, opts = { setCookie: true }) {
  const headers = new Headers(response.headers);
  setCorsHeaders(headers, ctx);
  if (ctx.isNewCookie && opts.setCookie) {
    headers.set("X-Cookie-UUID", ctx.cookieUUID);
  }
  if (ctx.isAllowedOrigin && ctx.isNewCookie && opts.setCookie) {
    const isLocalhost = ctx.corsOrigin.startsWith("http://localhost") || ctx.corsOrigin.startsWith("http://127.0.0.1");
    const cookieFlags = isLocalhost
      ? "Path=/; HttpOnly; SameSite=Lax"
      : "Path=/; HttpOnly; Secure; SameSite=None";
    headers.append("Set-Cookie",
      `${COOKIE_NAME}=${ctx.cookieUUID}; ${cookieFlags}; Max-Age=${COOKIE_MAX_AGE}`);
  }
  // Lightweight runtime metric: worker processing duration
  try {
    const durationMs = Date.now() - (ctx.startTime || Date.now());
    headers.set("X-Worker-Latency-MS", String(durationMs));
  } catch (_) {}
  return new Response(response.body, {
    status: response.status,
    headers,
  });
}

// ---------------------------------------------------------------------------
// Cookie UUID helpers
// ---------------------------------------------------------------------------

const UUID_REGEX = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function isValidUUID(uuid) {
  return typeof uuid === 'string' && uuid.length === 36 && UUID_REGEX.test(uuid);
}

function getCookieUUID(request) {
  const cookieHeader = request.headers.get("Cookie") || "";
  for (const cookie of cookieHeader.split(";")) {
    const [name, ...valueParts] = cookie.trim().split("=");
    if (name === COOKIE_NAME) {
      return valueParts.join("=");
    }
  }
  return null;
}

function getClientIP(request) {
  return request.headers.get("CF-Connecting-IP") || null;
}

function getMetricWindowKey(metric, date) {
  const pad = n => String(n).padStart(2, "0");
  const key = `${date.getUTCFullYear()}${pad(date.getUTCMonth() + 1)}${pad(date.getUTCDate())}${pad(date.getUTCHours())}${pad(date.getUTCMinutes())}`;
  return new Request(`${METRIC_BASE_URL}${metric}:${key}`);
}

async function incrementRouteMetric(metric) {
  const cache = caches.default;
  const key = getMetricWindowKey(metric, new Date());
  const existing = await cache.match(key);
  const count = existing ? parseInt(await existing.text(), 10) || 0 : 0;
  
  await cache.put(key, new Response(String(count + 1), {
    headers: { "Cache-Control": `public, max-age=${Math.ceil(METRIC_WINDOW_MS / 1000) + 30}` }
  }));

}

async function getRouteMetricCounts(metric, windows = 3) {
  const cache = caches.default;
  const results = {};
  const now = new Date();
  for (let i = 0; i < windows; i += 1) {
    const date = new Date(now.getTime() - i * METRIC_WINDOW_MS);
    const key = getMetricWindowKey(metric, date);
    const existing = await cache.match(key);
    const count = existing ? parseInt(await existing.text(), 10) || 0 : 0;
    results[date.toISOString().slice(0, 16).replace("T", " ")] = count;
  }
  return results;
}

// Optional: push aggregated metrics to an external sink if configured.
async function pushMetricsIfConfigured(env, metrics) {
  if (!env || !env.METRICS_PUSH_URL) return;
  try {
    await fetch(env.METRICS_PUSH_URL, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Metrics-Secret": env.METRICS_SECRET || "",
      },
      body: JSON.stringify(metrics),
    });
  } catch (e) {
    console.error('[Metrics] push failed:', e);
  }
}

async function handleMetrics(env, ctx) {
  const secret = env.METRICS_SECRET;
  const provided = ctx.requestHeaders?.get("X-Metrics-Secret");
  if (!secret || secret !== provided) {
    return errorResponse(ctx, 403, "Forbidden");
  }

  const metrics = {};
  const names = ["requests", "proxy", "auth", "sessions", "health", "errors", "scores", "events"];
  for (const name of names) {
    try {
      metrics[name] = await getRouteMetricCounts(name, 3);
    } catch (e) {
      console.error('[Metrics] Failed to read', name, e);
      metrics[name] = {};
    }
  }

  // Fire-and-forget: push metrics to external sink if configured.
  // Catch any promise rejection so it does not affect the response.
  pushMetricsIfConfigured(env, metrics).catch((e) => {
    console.error('[Metrics] push failed:', e);
  });

  return finalizeResponse(ctx, new Response(JSON.stringify(metrics), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  }), { setCookie: false });
}

async function errorResponse(ctx, status, detail) {
  try {
    await incrementRouteMetric("errors");
  } catch (_) {}
  return finalizeResponse(ctx, new Response(JSON.stringify({ detail }), {
    status,
    headers: { "Content-Type": "application/json" },
  }), { setCookie: false });
}

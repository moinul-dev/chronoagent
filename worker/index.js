// ChronoAgent webhook gateway — Cloudflare Worker (free tier).
//
//   POST https://api.moinulstudio.xyz/trigger
//   Body (all optional): { "config": "agent.yaml", "run_id": "...", "resume_run_id": "..." }
//
// Validates an optional Bearer token (WEBHOOK_SECRET), then fires a
// GitHub repository_dispatch event that starts the Run ChronoAgent
// workflow. Secrets: GITHUB_TOKEN (required), WEBHOOK_SECRET (optional).
// Plain vars: GITHUB_OWNER, GITHUB_REPO, ALLOWED_ORIGIN.

const DEFAULT_ORIGIN = "https://chronoagent.moinulstudio.xyz";

function corsHeaders(env, request) {
  const allowed = env.ALLOWED_ORIGIN || DEFAULT_ORIGIN;
  const origin = request.headers.get("Origin") || "";
  return {
    "Access-Control-Allow-Origin": origin === allowed ? origin : allowed,
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, Authorization",
    "Access-Control-Max-Age": "86400",
    Vary: "Origin",
  };
}

function json(env, request, status, body) {
  return new Response(JSON.stringify(body, null, 2), {
    status,
    headers: { "Content-Type": "application/json", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "Cache-Control": "no-store", ...corsHeaders(env, request) },
  });
}

function timingSafeEqual(a, b) {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: corsHeaders(env, request) });
    }

    if (request.method === "GET" && (url.pathname === "/" || url.pathname === "/health")) {
      return json(env, request, 200, {
        ok: true,
        service: "chronoagent-api",
        dashboard: "https://chronoagent.moinulstudio.xyz",
        trigger: "POST /trigger",
        auth: env.WEBHOOK_SECRET ? "Bearer token required" : "open (set WEBHOOK_SECRET to lock)",
      });
    }

    if (request.method !== "POST" || url.pathname !== "/trigger") {
      return json(env, request, 404, { ok: false, error: "Not found. Use POST /trigger." });
    }

    if (env.WEBHOOK_SECRET) {
      const header = request.headers.get("Authorization") || "";
      const token = header.startsWith("Bearer ") ? header.slice(7).trim() : "";
      if (!token || !timingSafeEqual(token, env.WEBHOOK_SECRET)) {
        return json(env, request, 401, { ok: false, error: "Missing or invalid Bearer token." });
      }
    }

    if (!env.GITHUB_TOKEN) {
      return json(env, request, 503, {
        ok: false,
        error:
          "GITHUB_TOKEN secret is not set on this Worker yet. " +
          "Run: wrangler secret put GITHUB_TOKEN (a fine-grained token with " +
          "Contents read/write on the chronoagent repo).",
      });
    }

    let payload = {};
    try {
      const text = await request.text();
      if (text.length > 4096) {
        return json(env, request, 413, { ok: false, error: "Request body too large." });
      }
      if (text.trim()) payload = JSON.parse(text);
    } catch {
      return json(env, request, 400, { ok: false, error: "Request body must be valid JSON." });
    }

    const owner = env.GITHUB_OWNER || "moinul-dev";
    const repo = env.GITHUB_REPO || "chronoagent";
    const clientPayload = {};
    const safe = (v, re) => typeof v === "string" && v.length <= 200 && re.test(v) ? v : null;
    const config = safe(payload.config, /^[\w.\/-]+\.ya?ml$/);
    const runId = safe(payload.run_id, /^[\w.-]+$/);
    const resumeId = safe(payload.resume_run_id, /^[\w.-]+$/);
    if ((payload.config && !config) || (payload.run_id && !runId) || (payload.resume_run_id && !resumeId)) {
      return json(env, request, 400, { ok: false, error: "Invalid config or run id format." });
    }
    if (config) clientPayload.config = config;
    if (runId) clientPayload.run_id = runId;
    if (resumeId) clientPayload.resume_run_id = resumeId;

    const githubResponse = await fetch(
      `https://api.github.com/repos/${owner}/${repo}/dispatches`,
      {
        method: "POST",
        headers: {
          Authorization: `Bearer ${env.GITHUB_TOKEN}`,
          Accept: "application/vnd.github+json",
          "X-GitHub-Api-Version": "2022-11-28",
          "Content-Type": "application/json",
          "User-Agent": "chronoagent-api",
        },
        body: JSON.stringify({ event_type: "run-agent", client_payload: clientPayload }),
      }
    );

    if (githubResponse.status === 204) {
      return json(env, request, 202, {
        ok: true,
        message: "Agent run triggered. Watch it in GitHub Actions, then view traces on the dashboard.",
        repo: `${owner}/${repo}`,
        actions: `https://github.com/${owner}/${repo}/actions`,
        dashboard: "https://chronoagent.moinulstudio.xyz",
        client_payload: clientPayload,
      });
    }

    const detail = (await githubResponse.text()).slice(0, 500);
    return json(env, request, 502, {
      ok: false,
      error: `GitHub dispatch failed (HTTP ${githubResponse.status}). Check GITHUB_TOKEN permissions.`,
      detail,
    });
  },
};

#!/usr/bin/env python3
"""Deploy ChronoAgent dashboard (Pages) + webhook gateway (Worker).

Dashboard -> https://chronoagent.moinulstudio.xyz (Cloudflare Pages)
Worker    -> https://api.moinulstudio.xyz (custom domain)
Secrets are NOT set here: GITHUB_TOKEN / WEBHOOK_SECRET must be added as
Worker secrets separately (values never pass through this script).
"""
import base64
import gzip
import hashlib
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ACCOUNT = "a5cd1df20600c0c0279c51e0b814ef60"
ZONE_ID = "faba0365f729f9e0c6b0e30d731000f5"  # moinulstudio.xyz

DASH_FILES = {"/index.html": ("index.html", "text/html; charset=utf-8"),
              "/robots.txt": ("robots.txt", "text/plain; charset=utf-8"),
              "/sitemap.xml": ("sitemap.xml", "application/xml; charset=utf-8"),
}
dashboard = (ROOT / "dashboard" / "index.html").read_bytes()
worker_src = (ROOT / "worker" / "index.js").read_text(encoding="utf-8")


def gz_b64(data: bytes) -> str:
    return base64.b64encode(gzip.compress(data, 9)).decode()


assets = []
manifest = {}
for url_path, (fname, ctype) in DASH_FILES.items():
    data = (ROOT / "dashboard" / fname).read_bytes()
    ext = fname.rsplit(".", 1)[-1] if "." in fname else "txt"
    h = hashlib.sha256((base64.b64encode(data).decode() + ext + "chronoagent-v2").encode()).hexdigest()[:32]
    assets.append({"key": h, "gz": gz_b64(data), "type": ctype})
    manifest[url_path] = h
manifest["/"] = manifest["/index.html"]
asset_hash = manifest["/index.html"]

JS = """
async () => {
  async function gunzipB64(gz) {
    const bin = atob(gz);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream("gzip"));
    const buf = new Uint8Array(await new Response(stream).arrayBuffer());
    let out = "";
    for (let i = 0; i < buf.length; i += 32768) out += String.fromCharCode.apply(null, buf.subarray(i, i + 32768));
    return btoa(out);
  }
  const out = {};

  // ---- Pages project: chronoagent ----
  let proj = null;
  try {
    proj = await cloudflare.request({method: "GET", path: `/accounts/${accountId}/pages/projects/chronoagent`});
    out.pages_project = "existed";
  } catch (e) {
    proj = await cloudflare.request({method: "POST", path: `/accounts/${accountId}/pages/projects`,
      body: {name: "chronoagent", production_branch: "main"}});
    out.pages_project = "created";
  }
  out.pages_subdomain = proj.result.subdomain;

  // ---- Upload dashboard asset + deploy ----
  const tok = await cloudflare.request({method: "GET",
    path: `/accounts/${accountId}/pages/projects/chronoagent/upload-token`});
  const jwt = tok.result.jwt;
  const payload = [];
  for (const a of ASSETS) payload.push({key: a.key, value: await gunzipB64(a.gz), metadata: {contentType: a.type}, base64: true});
  await cloudflare.request({method: "POST", path: "/pages/assets/upload",
    headers: {Authorization: "Bearer " + jwt}, body: payload});
  await cloudflare.request({method: "POST", path: "/pages/assets/upsert-hashes",
    headers: {Authorization: "Bearer " + jwt}, body: {hashes: ASSETS.map(a => a.key)}});
  const depForm = new FormData();
  depForm.append("manifest", MANIFEST_JSON);
  depForm.append("branch", "main");
  if (PAGES_WORKER) depForm.append("_worker.js", new Blob([PAGES_WORKER], {type: "application/javascript"}), "_worker.js");
  const dep = await cloudflare.request({method: "POST",
    path: `/accounts/${accountId}/pages/projects/chronoagent/deployments`, body: depForm});
  out.deployment_id = dep.result.id;
  out.deployment_url = dep.result.url;

  // ---- Custom domain chronoagent.moinulstudio.xyz ----
  try {
    const dom = await cloudflare.request({method: "POST",
      path: `/accounts/${accountId}/pages/projects/chronoagent/domains`,
      body: {name: "chronoagent.moinulstudio.xyz"}});
    out.pages_domain = dom.result.status || "added";
  } catch (e) { out.pages_domain = "note: " + String(e && e.message || e).slice(0, 220); }
  try {
    const dns = await cloudflare.request({method: "POST", path: `/zones/${ZONE_ID}/dns_records`,
      body: {type: "CNAME", name: "chronoagent", content: out.pages_subdomain, proxied: true, ttl: 1}});
    out.pages_dns = "created " + dns.result.name + " -> " + dns.result.content;
  } catch (e) { out.pages_dns = "note: " + String(e && e.message || e).slice(0, 220); }

  if (DASHBOARD_ONLY) return out;
  // ---- Worker: chronoagent-api ----
  const workerCode = new TextDecoder("utf-8").decode(
    Uint8Array.from(atob(await gunzipB64(WORKER_GZ)), (c) => c.charCodeAt(0)));
  const metadata = {
    main_module: "index.js",
    compatibility_date: "2024-11-01",
    keep_bindings: ["secret_text", "secret_key"],
    bindings: [
      {type: "plain_text", name: "GITHUB_OWNER", text: "moinul-dev"},
      {type: "plain_text", name: "GITHUB_REPO", text: "chronoagent"},
      {type: "plain_text", name: "ALLOWED_ORIGIN", text: "https://chronoagent.moinulstudio.xyz"}
    ]
  };
  const wform = new FormData();
  wform.append("metadata", new Blob([JSON.stringify(metadata)], {type: "application/json"}));
  wform.append("index.js", new Blob([workerCode], {type: "application/javascript+module"}), "index.js");
  const script = await cloudflare.request({method: "PUT",
    path: `/accounts/${accountId}/workers/scripts/chronoagent-api`, body: wform});
  out.worker_script = script.result && script.result.id ? script.result.id : "uploaded";

  // ---- Worker custom domain api.moinulstudio.xyz ----
  try {
    const wd = await cloudflare.request({method: "PUT",
      path: `/accounts/${accountId}/workers/domains`,
      body: {hostname: "api.moinulstudio.xyz", service: "chronoagent-api",
             zone_id: ZONE_ID, environment: "production"}});
    out.worker_domain = wd.result.hostname + " -> " + wd.result.service;
  } catch (e) { out.worker_domain = "FAILED: " + String(e && e.message || e).slice(0, 300); }

  return out;
}
"""

pages_worker = (ROOT / "dashboard" / "_worker.js").read_text(encoding="utf-8")
js = (JS.replace("ASSETS", json.dumps(assets))
        .replace("PAGES_WORKER", json.dumps(pages_worker))
        .replace("DASHBOARD_ONLY", "true" if "--dashboard-only" in sys.argv else "false")
        .replace("WORKER_GZ", json.dumps(gz_b64(worker_src.encode())))
        .replace("ASSET_HASH", json.dumps(asset_hash))
        .replace("MANIFEST_JSON", json.dumps(json.dumps(manifest)))
        .replace("ZONE_ID", json.dumps(ZONE_ID)))
args = {"account_id": ACCOUNT, "code": js, "truncate": False}
res = subprocess.run(["/opt/hatch/bin/cloudflare", "execute",
                      "--arguments-json", json.dumps(args)],
                     capture_output=True, text=True, timeout=1800)
print(res.stdout[:6000])
if res.stderr:
    print("STDERR:", res.stderr[:1500])
sys.exit(res.returncode)

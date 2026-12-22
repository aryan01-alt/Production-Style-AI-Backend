const { JSDOM } = require("jsdom");
const fs = require("fs");
const path = require("path");
const assert = require("assert");

const html = fs.readFileSync(path.join(__dirname, "..", "..", "app", "static", "demo.html"), "utf8").replaceAll("__NONCE__", "testnonce");
const enc = new TextEncoder();
const calls = [];

function resp(status, body, headers = {}) {
  const raw = typeof body === "string" ? body : JSON.stringify(body);
  return {
    ok: status >= 200 && status < 300, status,
    headers: { get: (k) => headers[k.toLowerCase()] ?? null },
    json: async () => (typeof body === "string" ? JSON.parse(body) : body),
    text: async () => raw, clone() { return this; },
  };
}
function streamResp(chunks) {
  let i = 0;
  return { ...resp(200, ""), body: { getReader: () => ({ read: async () => (i < chunks.length ? { done: false, value: enc.encode(chunks[i++]) } : { done: true }) }) } };
}

// ----- scripted server state
const S = {
  role: "demo", used: 3, uploadsLeft: 3, docs: [{ filename: "ieee paper.pdf", chunks: 55 }],
  demoKeyStatus: 200, mode401: null, mode403: null, mode429: false, deleteStatus: 200, jobs: [],
};
const now = () => Math.floor(Date.now() / 1000);
const me = () => S.role === "demo"
  ? { name: "demo-ab12", role: "demo", rate_limit_per_min: 10, expires_at: now() + 86400, max_requests: 100, requests_used: S.used,
      upload: { allowed: true, max_bytes: 2000000, remaining: S.uploadsLeft } }
  : { name: "owner", role: "full", rate_limit_per_min: 1000, expires_at: null, max_requests: null, requests_used: 0 };
const evil = "It is X [1]. <img src=x onerror=window.__pwned=1> and [2].";

async function fakeFetch(url, opts = {}) {
  calls.push({ url, opts });
  const m = (opts.method || "GET").toUpperCase();
  const h = opts.headers || {};
  if (url === "/health") return resp(200, { status: "ok" });
  if (url === "/demo/key" && m === "POST") {
    if (S.demoKeyStatus === 404) return resp(404, { detail: "Demo keys are not enabled on this server." });
    if (S.demoKeyStatus === 429) return resp(429, { detail: "You have already created 2 demo keys in the last 24 hours." }, { "retry-after": "86000" });
    S.role = "demo"; return resp(200, { api_key: "gw_demo_issued", role: "demo" });
  }
  if (url === "/admin/usage") {
    if (h["X-Admin-Token"] !== "adm") return resp(401, { detail: "no" });
    return resp(200, { total: { requests: 12, input_tokens: 5000, output_tokens: 400, cost_usd: 0.000812, cache_hit_rate: 0.25, saved_by_cache_usd: 0.0001, avg_latency_ms: 2100.4, avg_ttft_ms: 990.2 }, failed_requests: 1, by_provider_model: [{ provider: "gemini", model: "gemini-3.5-flash-lite", requests: 9, avg_latency_ms: 2000 }] });
  }
  if (url === "/me") {
    if (S.mode401) return resp(401, { detail: S.mode401 });
    return resp(200, me());
  }
  if (S.mode401) return resp(401, { detail: S.mode401 });
  if (S.mode403) return resp(403, { detail: S.mode403 });
  if (S.mode429) return resp(429, { detail: "Rate limit exceeded (10 requests/min)." }, { "retry-after": "17" });
  if (url === "/rag/documents" && m === "GET") return resp(200, S.docs);
  if (url === "/rag/upload") return resp(202, { job_id: "job42", status: "queued", filename: "new.pdf", status_url: "/jobs/job42" });
  if (url === "/rag/jobs/job42") return resp(200, S.jobs.length > 1 ? S.jobs.shift() : S.jobs[0]);
  if (url.startsWith("/rag/documents/") && m === "DELETE") {
    if (S.deleteStatus === 403) return resp(403, { detail: "Demo keys are read-only: they cannot delete documents." });
    S.docs = []; return resp(200, { chunks_deleted: 55 });
  }
  if (url === "/rag/ask") { S.used++; return resp(200, { answer: evil, confidence: "high", citations: [{ id: 1, source: "ieee paper.pdf", page: 7, text: "<script>window.__pwned=2</script> passage one" }, { id: 2, source: "ieee paper.pdf", page: 8, text: "passage two" }] }); }
  if (url === "/rag/ask/stream") { S.used++; return streamResp(["Hello ", "wor", "ld [1].", "\n\nSources:\n[1] ieee paper.pdf, page 7"]); }
  if (url === "/rag/search/compare") {
    const hit = (p, s) => ({ rank: 1, source: "ieee paper.pdf", page: p, score: s, text: "<b>bold?</b> text " + p });
    return resp(200, { vector: { latency_ms: 640.2, hits: [hit(3, 0.8), hit(7, 0.7)] }, hybrid: { latency_ms: 641.0, hits: [hit(7, 0.03)] }, hybrid_rerank: { latency_ms: 4200.5, hits: [hit(7, 9)] }, rerank_applied: true });
  }
  return resp(404, { detail: "not found" });
}

const dom = new JSDOM(html, {
  runScripts: "dangerously", pretendToBeVisual: true, url: "http://localhost/demo",
  beforeParse(w) {
    w.fetch = fakeFetch; w.TextDecoder = TextDecoder; w.AbortController = AbortController;
    w.confirm = () => true; w.HTMLElement.prototype.scrollIntoView = function () {};
    w.setTimeout = (fn, ms, ...a) => setImmediate(() => fn(...a)); // make polling instant
  },
});
const w = dom.window, d = w.document;
const $ = (id) => d.getElementById(id);
const tick = (ms = 20) => new Promise((r) => setTimeout(r, ms));
const click = async (id, ms) => { $(id).click(); await tick(ms); };
const fileOf = (name, size) => { const f = new w.File(["x"], name); Object.defineProperty(f, "size", { value: size }); return f; };
const setFile = (f) => Object.defineProperty($("file"), "files", { value: [f], configurable: true });

(async () => {
  await tick();
  assert.strictEqual($("health").textContent, "Server online");
  await click("ask"); assert.match($("ask-msg").textContent, /Enter your API key/);

  // ---------- 1. one-click demo key
  S.demoKeyStatus = 429; await click("get-demo", 40);
  assert.match($("key-msg").textContent, /already created 2 demo keys.*Try again in about 24 hours/);
  assert.strictEqual($("get-demo").disabled, false, "button usable again after an error");
  S.demoKeyStatus = 200; await click("get-demo", 60);
  assert.strictEqual(w.sessionStorage.getItem("demoKey"), "gw_demo_issued");
  assert.strictEqual($("key-msg").textContent, "Connected.");
  assert.match($("key-info").textContent, /Demo key \(read-only\): 97 of 100 requests left.*3 uploads left \(max 50 MB\)/);
  assert.strictEqual($("docs").children.length, 1);
  assert.strictEqual(d.querySelectorAll("#docs button.danger").length, 0, "no Delete button for demo keys");
  assert.ok(calls.some((c) => c.url === "/me" && c.opts.headers["X-API-Key"] === "gw_demo_issued"));
  assert.ok(calls.find((c) => c.url === "/rag/documents").opts.headers["X-API-Key"] === "gw_demo_issued");

  // ---------- 2. asking, and the "requests left" line updates
  $("stream").checked = false; $("question").value = "What is this about?"; $("mode").value = "hybrid_rerank"; $("topk").value = "3";
  await click("ask", 60);
  assert.deepStrictEqual(JSON.parse(calls.filter((c) => c.url === "/rag/ask").pop().opts.body), { question: "What is this about?", top_k: 3, mode: "hybrid_rerank" });
  assert.strictEqual(d.querySelectorAll("#result img, #result script").length, 0, "no injected elements");
  assert.ok($("result").textContent.includes("<img src=x onerror=window.__pwned=1>"));
  assert.ok($("result").textContent.includes("<script>window.__pwned=2</script> passage one"));
  assert.strictEqual(w.__pwned, undefined, "nothing executed");
  assert.strictEqual(d.querySelectorAll("#result details.cite").length, 2);
  d.querySelector(".cite-ref").click(); assert.ok(d.querySelector('details.cite[data-id="1"]').open);
  assert.match($("key-info").textContent, /96 of 100 requests left/, "remaining requests refreshed after an ask");

  $("stream").checked = true; await click("ask", 80);
  assert.ok($("result").textContent.includes("Hello world [1]."));
  assert.match($("result").querySelector("pre.sources").textContent, /\[1\] ieee paper\.pdf, page 7/);
  assert.match($("result").textContent, /First words after .* finished in/);

  await click("compare", 60);
  assert.strictEqual(d.querySelectorAll("#compare-out .col").length, 3);
  assert.ok($("compare-out").textContent.includes("<b>bold?</b> text 3"));
  assert.strictEqual(d.querySelectorAll("#compare-out b").length, 0);

  // ---------- 3. uploads for a demo key: limits checked in the page, then a background job is polled
  setFile(fileOf("big.pdf", 3_000_000)); const before = calls.length; await click("upload");
  assert.match($("upload-msg").textContent, /over 50 MB, the limit for this key/); assert.strictEqual(calls.length, before, "no request for an oversized file");
  setFile(fileOf("bad.exe", 10)); await click("upload"); assert.match($("upload-msg").textContent, /Only \.pdf and \.txt/);

  S.jobs = [
    { job_id: "job42", status: "queued", stage: "waiting to start", chunks_done: 0, chunks_total: null },
    { job_id: "job42", status: "running", stage: "embedding passages", chunks_done: 10, chunks_total: 30 },
    { job_id: "job42", status: "running", stage: "saving", chunks_done: 30, chunks_total: 30 },
    { job_id: "job42", status: "done", stage: "done", filename: "new.pdf", chunks_indexed: 30, chunks_done: 30, chunks_total: 30 },
  ];
  const seenMsgs = []; const obs = new w.MutationObserver(() => seenMsgs.push($("upload-msg").textContent)); obs.observe($("upload-msg"), { childList: true, characterData: true, subtree: true });
  setFile(fileOf("new.pdf", 150_000)); await click("upload", 250);
  const up = calls.find((c) => c.url === "/rag/upload"); assert.ok(up.opts.body instanceof w.FormData);
  assert.strictEqual(calls.filter((c) => c.url === "/rag/jobs/job42").length, 4, "polled until done");
  assert.ok(seenMsgs.some((m) => /Waiting to start/.test(m)));
  assert.ok(seenMsgs.some((m) => /Embedding passages \(10 of 30 passages\)/.test(m)), seenMsgs.join(" | "));
  assert.match($("upload-msg").textContent, /Indexed 30 passages from new\.pdf/);
  assert.ok($("upload-progress").classList.contains("hidden"), "progress bar hidden when finished");
  assert.strictEqual($("upload").disabled, false);

  // a failed job shows its reason
  S.jobs = [{ job_id: "job42", status: "failed", stage: "failed", error: "Could not extract any text from the file (scanned PDFs need OCR)." }];
  setFile(fileOf("scan.pdf", 1000)); await click("upload", 120);
  assert.match($("upload-msg").textContent, /scanned PDFs need OCR/); assert.ok($("upload-progress").classList.contains("hidden"));

  // out of uploads
  S.uploadsLeft = 0; $("key").value = "gw_demo_issued"; await click("save-key", 60);
  setFile(fileOf("again.pdf", 1000)); await click("upload"); assert.match($("upload-msg").textContent, /used all of its uploads/);
  S.uploadsLeft = 3;

  // ---------- 4. a pasted full key can delete; the server still enforces roles
  S.role = "full"; $("key").value = "gw_owner"; await click("save-key", 60);
  assert.strictEqual($("key-msg").textContent, "Connected."); assert.match($("key-info").textContent, /Full-access key/);
  assert.strictEqual(d.querySelectorAll("#docs button.danger").length, 1, "full keys can delete");
  S.deleteStatus = 403; d.querySelector("#docs button.danger").click(); await tick(40);
  assert.match($("upload-msg").textContent, /cannot delete documents/);
  S.deleteStatus = 200; d.querySelector("#docs button.danger").click(); await tick(40);
  assert.strictEqual(calls.filter((c) => (c.opts.method || "") === "DELETE").pop().url, "/rag/documents/ieee%20paper.pdf");

  // ---------- 5. error messages
  S.mode401 = "This demo key has expired. Get a new one."; $("question").value = "valid question"; $("stream").checked = false; await click("ask", 40);
  assert.match($("ask-msg").textContent, /This key has expired\. Click "Get free demo key"/);
  S.mode401 = null; S.mode403 = "This demo key has used all of its requests. Get a new one."; await click("ask", 40);
  assert.match($("ask-msg").textContent, /used all of its requests/);
  S.mode403 = null; S.mode429 = true; await click("ask", 40);
  assert.match($("ask-msg").textContent, /Rate limit exceeded \(10 requests\/min\)\. Try again in 17 seconds\./); S.mode429 = false;
  S.mode401 = "Invalid API key."; await click("ask", 40); assert.match($("ask-msg").textContent, /API key was rejected/); S.mode401 = null;

  // ---------- 6. usage panel and forgetting the key
  $("admin").value = "wrong"; await click("load-usage", 40); assert.match($("usage-msg").textContent, /admin token was rejected/);
  $("admin").value = "adm"; await click("load-usage", 40);
  assert.match($("usage-out").textContent, /\$0\.000812/); assert.match($("usage-out").textContent, /25%/);
  await click("clear-key"); assert.strictEqual(w.sessionStorage.getItem("demoKey"), null); assert.strictEqual($("key-info").textContent, "");

  // ---------- 7. demo keys switched off on the server
  S.demoKeyStatus = 404; await click("get-demo", 40);
  assert.match($("key-msg").textContent, /not enabled on this server/); assert.ok($("get-demo").classList.contains("hidden"));
  assert.match($("demo-hint").textContent, /Ask the owner for a key/);

  console.log("ALL DEMO PAGE TESTS PASSED (" + calls.length + " fake requests)");
  process.exit(0);
})().catch((e) => { console.error("FAILED:", e.message); process.exit(1); });

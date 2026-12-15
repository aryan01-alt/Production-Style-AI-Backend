const { JSDOM } = require("jsdom");
const fs = require("fs");
const assert = require("assert");

const html = fs.readFileSync(require("path").join(__dirname, "..", "..", "app", "static", "demo.html"), "utf8").replaceAll("__NONCE__", "testnonce");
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

let docs = [{ filename: "ieee paper.pdf", chunks: 55 }];
let mode401 = false, mode429 = false;
const evil = "It is X [1]. <img src=x onerror=window.__pwned=1> and [2].";

async function fakeFetch(url, opts = {}) {
  calls.push({ url, opts });
  const m = (opts.method || "GET").toUpperCase();
  if (url === "/health") return resp(200, { status: "ok" });
  if (url === "/admin/usage") {
    if ((opts.headers || {})["X-Admin-Token"] !== "adm") return resp(401, { detail: "no" });
    return resp(200, { total: { requests: 12, input_tokens: 5000, output_tokens: 400, cost_usd: 0.000812, cache_hit_rate: 0.25, saved_by_cache_usd: 0.0001, avg_latency_ms: 2100.4, avg_ttft_ms: 990.2 }, failed_requests: 1, by_provider_model: [{ provider: "gemini", model: "gemini-3.5-flash-lite", requests: 9, avg_latency_ms: 2000 }] });
  }
  if (mode401) return resp(401, { detail: "Invalid API key." });
  if (mode429) return resp(429, { detail: "Rate limit exceeded" }, { "retry-after": "17" });
  if (url === "/rag/documents" && m === "GET") return resp(200, docs);
  if (url === "/rag/upload") return resp(200, { filename: "new.pdf", chunks_indexed: 7 });
  if (url.startsWith("/rag/documents/") && m === "DELETE") { docs = []; return resp(200, { chunks_deleted: 55 }); }
  if (url === "/rag/ask") return resp(200, { answer: evil, confidence: "high", citations: [{ id: 1, source: "ieee paper.pdf", page: 7, text: "<script>window.__pwned=2</script> passage one" }, { id: 2, source: "ieee paper.pdf", page: 8, text: "passage two" }] });
  if (url === "/rag/ask/stream") return streamResp(["Hello ", "wor", "ld [1].", "\n\nSources:\n[1] ieee paper.pdf, page 7"]);
  if (url === "/rag/search/compare") {
    const hit = (p, s) => ({ rank: 1, source: "ieee paper.pdf", page: p, score: s, text: "<b>bold?</b> text " + p });
    return resp(200, { vector: { latency_ms: 640.2, hits: [hit(3, 0.8), hit(7, 0.7)] }, hybrid: { latency_ms: 641.0, hits: [hit(7, 0.03)] }, hybrid_rerank: { latency_ms: 4200.5, hits: [hit(7, 9)] }, rerank_applied: true });
  }
  return resp(404, { detail: "not found" });
}

const dom = new JSDOM(html, {
  runScripts: "dangerously", pretendToBeVisual: true, url: "http://localhost/demo",
  beforeParse(w) { w.fetch = fakeFetch; w.TextDecoder = TextDecoder; w.AbortController = AbortController; w.confirm = () => true; w.HTMLElement.prototype.scrollIntoView = function () {}; },
});
const w = dom.window, d = w.document;
const $ = (id) => d.getElementById(id);
const tick = (ms = 20) => new Promise((r) => setTimeout(r, ms));
const click = async (id, ms) => { $(id).click(); await tick(ms); };

(async () => {
  await tick();
  assert.strictEqual($("health").textContent, "Server online", "health pill");

  // no key yet
  await click("ask"); assert.match($("ask-msg").textContent, /Enter your API key/);

  // connect
  $("key").value = "gw_testkey"; await click("save-key", 40);
  assert.strictEqual(w.sessionStorage.getItem("demoKey"), "gw_testkey");
  assert.strictEqual($("key").value, "", "key field cleared");
  assert.strictEqual($("key-msg").textContent, "Connected.");
  assert.strictEqual($("docs").children.length, 1);
  assert.match($("docs").textContent, /ieee paper\.pdf.*55 chunks/);
  assert.ok(calls.find((c) => c.url === "/rag/documents").opts.headers["X-API-Key"] === "gw_testkey", "key header sent");

  // validation
  $("question").value = "hi"; await click("ask"); assert.match($("ask-msg").textContent, /at least 3/);

  // non-stream ask + XSS safety
  $("stream").checked = false; $("question").value = "What is this about?"; $("mode").value = "hybrid_rerank"; $("topk").value = "3";
  await click("ask", 40);
  const sent = JSON.parse(calls.filter((c) => c.url === "/rag/ask").pop().opts.body);
  assert.deepStrictEqual(sent, { question: "What is this about?", top_k: 3, mode: "hybrid_rerank" });
  assert.strictEqual(d.querySelectorAll("#result img, #result script").length, 0, "no injected elements");
  assert.ok($("result").textContent.includes("<img src=x onerror=window.__pwned=1>"), "model text shown as text");
  assert.ok($("result").textContent.includes("<script>window.__pwned=2</script> passage one"), "citation shown as text");
  assert.strictEqual(w.__pwned, undefined, "nothing executed");
  assert.strictEqual(d.querySelectorAll("#result .cite-ref").length, 2);
  assert.strictEqual(d.querySelectorAll("#result details.cite").length, 2);
  assert.match($("result").textContent, /confidence: high/);
  d.querySelector(".cite-ref").click();
  assert.ok(d.querySelector('details.cite[data-id="1"]').open, "clicking [1] opens its source");

  // streaming ask
  $("stream").checked = true; await click("ask", 80);
  assert.ok($("result").textContent.includes("Hello world [1]."), "streamed text assembled: " + $("result").textContent);
  assert.match($("result").querySelector("pre.sources").textContent, /\[1\] ieee paper\.pdf, page 7/);
  assert.ok(!$("result").querySelector(".answer").textContent.includes("Sources:"), "sources split from the answer");
  assert.match($("result").textContent, /First words after .* finished in/);
  assert.strictEqual($("ask").disabled, false); assert.ok($("stop").classList.contains("hidden"));

  // compare
  await click("compare", 60);
  assert.ok(!$("compare-card").classList.contains("hidden"));
  assert.strictEqual(d.querySelectorAll("#compare-out .col").length, 3);
  assert.match($("compare-out").textContent, /4201 ms|4200 ms|4201/);
  assert.ok($("compare-out").textContent.includes("<b>bold?</b> text 3"), "hit text shown as text");
  assert.strictEqual(d.querySelectorAll("#compare-out b").length, 0);

  // upload
  const file = new w.File(["hello"], "new.pdf", { type: "application/pdf" });
  Object.defineProperty($("file"), "files", { value: [file], configurable: true });
  await click("upload", 60);
  assert.match($("upload-msg").textContent, /Indexed 7 passages from new\.pdf/);
  const up = calls.find((c) => c.url === "/rag/upload"); assert.ok(up.opts.body instanceof w.FormData);
  Object.defineProperty($("file"), "files", { value: [new w.File(["x"], "bad.exe")], configurable: true });
  await click("upload"); assert.match($("upload-msg").textContent, /Only \.pdf and \.txt/);

  // delete uses an encoded path
  d.querySelector("#docs button.danger").click(); await tick(40);
  const del = calls.find((c) => (c.opts.method || "") === "DELETE");
  assert.strictEqual(del.url, "/rag/documents/ieee%20paper.pdf");
  assert.strictEqual($("docs").children.length, 0); assert.ok(!$("docs-empty").classList.contains("hidden"));

  // errors
  mode429 = true; $("question").value = "valid question"; $("stream").checked = false; await click("ask", 40);
  assert.match($("ask-msg").textContent, /Rate limit reached\. Try again in 17 seconds/);
  mode429 = false; mode401 = true; await click("ask", 40);
  assert.match($("ask-msg").textContent, /API key was rejected/); mode401 = false;

  // usage
  $("admin").value = "wrong"; await click("load-usage", 40); assert.match($("usage-msg").textContent, /admin token was rejected/);
  $("admin").value = "adm"; await click("load-usage", 40);
  assert.match($("usage-out").textContent, /12.*LLM requests/s); assert.match($("usage-out").textContent, /\$0\.000812/);
  assert.match($("usage-out").textContent, /25%/); assert.match($("usage-out").textContent, /gemini-3\.5-flash-lite/);

  // forget key
  await click("clear-key"); assert.strictEqual(w.sessionStorage.getItem("demoKey"), null);
  console.log("ALL DEMO PAGE TESTS PASSED (" + calls.length + " fake requests)");
  process.exit(0);
})().catch((e) => { console.error("FAILED:", e.message); process.exit(1); });

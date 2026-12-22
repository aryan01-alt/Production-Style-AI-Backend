import argparse
import json
import math
import statistics
import sys
import time
from pathlib import Path
import httpx
MODES = ["vector", "hybrid", "hybrid_rerank"]
HERE = Path(__file__).resolve().parent
def post(client, path, payload):
    last: httpx.HTTPError | None = None
    for _ in range(2):
        try:
            r = client.post(path, json=payload)
            r.raise_for_status()
            return r.json()
        except httpx.HTTPError as exc:
            last = exc
            time.sleep(2)
    if last is not None:
        raise last
    raise RuntimeError(f"Request to {path} failed")
def percentile(values, p):
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[max(0, math.ceil(p / 100 * len(ordered)) - 1)]
def is_relevant(hit, q):
    return hit["source"] == q["expected_source"] and hit["page"] in q["expected_pages"]
def score_retrieval(hits, q, ks):
    rels = [is_relevant(h, q) for h in hits]
    first = next((i + 1 for i, r in enumerate(rels) if r), None)
    found = {h["page"] for h, r in zip(hits, rels) if r}
    return {
        "first_rank": first,
        "mrr": 1.0 / first if first else 0.0,
        "hit": {k: any(rels[:k]) for k in ks},
        "page_recall": len(found) / len(set(q["expected_pages"])),
    }
def score_answer(result, q):
    cites = result["citations"]
    rels = [c["source"] == q["expected_source"] and c["page"] in q["expected_pages"] for c in cites]
    return {
        "citation_hit": any(rels),
        "citation_precision": (sum(rels) / len(rels)) if rels else 0.0,
        "confidence": result["confidence"],
    }
def aggregate_retrieval(rows, ks):
    n = len(rows)
    if n == 0:
        return None
    lat = [r["latency_ms"] for r in rows]
    out: dict[str, int | float] = {"n": n}
    for k in ks:
        out[f"hit@{k}"] = sum(r["hit"][k] for r in rows) / n
        out["mrr"] = sum(r["mrr"] for r in rows) / n
        out["page_recall"] = sum(r["page_recall"] for r in rows) / n
        out["latency_mean_ms"] = statistics.mean(lat)
        out["latency_p50_ms"] = percentile(lat, 50)
        out["latency_p95_ms"] = percentile(lat, 95)
    return out
def aggregate_answers(rows):
    n = len(rows)
    if n == 0:
        return None
    lat = [r["latency_ms"] for r in rows]
    return {
        "n": n,
        "citation_hit_rate": sum(r["citation_hit"] for r in rows) / n,
        "citation_precision": sum(r["citation_precision"] for r in rows) / n,
        "high_confidence_share": sum(r["confidence"] == "high" for r in rows) / n,
        "latency_mean_ms": statistics.mean(lat),
        "latency_p95_ms": percentile(lat, 95),
    }
def pct(x):
    return f"{x * 100:5.1f}%"
def table(headers, rows):
    widths = [max(len(str(x)) for x in col) for col in zip(headers, *rows)]
    line = lambda cells: "  ".join(str(c).ljust(w) for c, w in zip(cells, widths))
    return "\n".join([line(headers), "  ".join("-" * w for w in widths)] + [line(r) for r in rows])
def md_table(headers, rows):
    out = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    out += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]
    return "\n".join(out)
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base-url", default="http://127.0.0.1:8000", help="RAG backend address")
    ap.add_argument("--questions", default=str(HERE / "questions.json"))
    ap.add_argument("--top-k", type=int, default=5, help="how many results to score per question (max 10)")
    ap.add_argument("--delay", type=float, default=0.5, help="seconds to wait between questions")
    ap.add_argument("--answers", action="store_true", help="also run /ask per mode and check citations")
    ap.add_argument("--out", default=str(HERE / "results"), help="folder for results.json and report.md")
    args = ap.parse_args()
    questions = json.loads(Path(args.questions).read_text(encoding="utf-8"))
    ks = [k for k in (1, 3, 5) if k <= args.top_k]
    types = sorted({q.get("type", "all") for q in questions})
    retrieval = {m: [] for m in MODES}
    answers = {m: [] for m in MODES}
    first_rank_matrix = []
    errors = 0
    rerank_failures = 0
    with httpx.Client(base_url=args.base_url, timeout=180) as client:
        try:
            client.get("/health").raise_for_status()
        except httpx.HTTPError as exc:
            sys.exit(f"Cannot reach the RAG backend at {args.base_url}: {exc}")
        for i, q in enumerate(questions, start=1):
            qtype = q.get("type", "all")
            try:
                res = post(client, "/search/compare", {"question": q["question"], "top_k": args.top_k})
            except httpx.HTTPError as exc:
                errors += 1
                print(f"[{i:>2}/{len(questions)}] ERROR, skipped: {exc}")
                continue
            if not res["rerank_applied"]:
                rerank_failures += 1
            ranks = {}
            for mode in MODES:
                row = score_retrieval(res[mode]["hits"], q, ks)
                row.update(id=i, type=qtype, latency_ms=res[mode]["latency_ms"])
                retrieval[mode].append(row)
                ranks[mode] = row["first_rank"]
            if args.answers:
                for mode in MODES:
                    t0 = time.perf_counter()
                    try:
                        ans = post(client, "/ask", {"question": q["question"], "top_k": min(args.top_k, 10), "mode": mode})
                    except httpx.HTTPError as exc:
                        print(f"    /ask {mode} failed: {exc}")
                        continue
                    row = score_answer(ans, q)
                    row.update(id=i, type=qtype, latency_ms=(time.perf_counter() - t0) * 1000)
                    answers[mode].append(row)
            first_rank_matrix.append((i, qtype, q["question"], ranks))
            show = lambda r: str(r) if r else "-"
            print(
                f"[{i:>2}/{len(questions)}] first relevant rank  "
                f"vector={show(ranks['vector'])}  hybrid={show(ranks['hybrid'])}  "
                f"rerank={show(ranks['hybrid_rerank'])}  ({qtype})"
            )
            time.sleep(args.delay)
    scored = len(first_rank_matrix)
    if scored == 0:
        sys.exit("No question could be scored. Is a document uploaded and the server healthy?")
    groups = ["all"] + (types if len(types) > 1 else [])
    summary = {}
    for g in groups:
        summary[g] = {
            mode: aggregate_retrieval([r for r in retrieval[mode] if g == "all" or r["type"] == g], ks)
            for mode in MODES
        }
    headers = ["mode", "n"] + [f"Hit@{k}" for k in ks] + ["MRR", "PageRecall", "mean ms", "p50 ms", "p95 ms"]
    text, md = [], []
    for g in groups:
        rows = []
        for mode in MODES:
            a = summary[g][mode]
            if a is None:
                continue
            rows.append(
                [mode, a["n"]] + [pct(a[f"hit@{k}"]) for k in ks]
                + [f"{a['mrr']:.3f}", pct(a["page_recall"]),
                   f"{a['latency_mean_ms']:.0f}", f"{a['latency_p50_ms']:.0f}", f"{a['latency_p95_ms']:.0f}"]
            )
        title = "ALL QUESTIONS" if g == "all" else f"QUESTION TYPE: {g}"
        text.append(f"\n{title}\n{table(headers, rows)}")
        md.append(f"### {title.title()}\n\n{md_table(headers, rows)}")
    answer_summary = None
    if args.answers:
        answer_summary = {m: aggregate_answers(answers[m]) for m in MODES}
        a_headers = ["mode", "n", "CitationHit", "CitationPrecision", "HighConfidence", "mean ms", "p95 ms"]
        a_rows = [
            [m, s["n"], pct(s["citation_hit_rate"]), pct(s["citation_precision"]),
             pct(s["high_confidence_share"]), f"{s['latency_mean_ms']:.0f}", f"{s['latency_p95_ms']:.0f}"]
            for m, s in answer_summary.items() if s
        ]
        text.append(f"\nEND-TO-END ANSWERS (citations vs expected pages)\n{table(a_headers, a_rows)}")
        md.append(f"### End-to-end answers\n\n{md_table(a_headers, a_rows)}")
    rank_rows = [
        [i, t, (qq[:60] + "...") if len(qq) > 60 else qq] + [(r[m] if r[m] else "-") for m in MODES]
        for i, t, qq, r in first_rank_matrix
    ]
    md.append("### Rank of the first relevant result (- = not found)\n\n"
              + md_table(["#", "type", "question", "vector", "hybrid", "hybrid_rerank"], rank_rows))
    print("\n".join(text))
    print(f"\nQuestions scored: {scored}/{len(questions)}   request errors: {errors}")
    if rerank_failures:
        print(f"WARNING: the LLM rerank failed for {rerank_failures} question(s); for those, "
              "hybrid_rerank equals hybrid. Check the gateway and rerun.")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "results.json").write_text(
        json.dumps(
            {"config": vars(args), "scored": scored, "errors": errors, "rerank_failures": rerank_failures,
             "summary": summary, "answer_summary": answer_summary, "retrieval": retrieval, "answers": answers},
            indent=2, default=str),
        encoding="utf-8",
    )
    note = (f"\n> {scored} questions, top_k={args.top_k}. Hit@k = share of questions with a relevant page in the "
            "top k results; MRR = mean of 1/rank of the first relevant result; PageRecall = share of expected "
            "pages found in the top k. Latency includes the query embedding. "
            "Rerank calls are cached by the gateway on repeat runs, so judge latency from the first run.\n")
    (out / "report.md").write_text("# Retrieval evaluation\n" + note + "\n" + "\n\n".join(md) + "\n", encoding="utf-8")
    print(f"Saved {out / 'results.json'} and {out / 'report.md'}")
if __name__ == "__main__":
    main()
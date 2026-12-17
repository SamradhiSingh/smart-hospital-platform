"""RAG knowledge base: hospital FAQ, triage protocol, drug and lab reference, claim rules, policies (synthetic).
Azure AI Search when SEARCH_ENDPOINT is set (scripts/ingest_kb.py loads it); otherwise a local BM25 index.
Every passage carries its source (document # section) for citations."""
from __future__ import annotations

import math
import re
import time
from functools import lru_cache
from pathlib import Path

from common.config import ROOT, env
from common.telemetry import rag_latency_ms, rag_requests, span

KB = ROOT / "data" / "kb"
TOK = re.compile(r"[a-z0-9]+")


@lru_cache
def chunks() -> list[dict]:
    out = []
    for f in sorted(KB.glob("*.md")):
        title, section, buf = f.stem, "", []
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.startswith("# "):
                title = line[2:].strip()
            elif line.startswith("## "):
                if buf:
                    out.append({"source": f"{f.stem}#{section}", "title": title, "section": section, "text": " ".join(buf)})
                section, buf = line[3:].strip(), []
            elif line.strip():
                buf.append(line.strip())
        if buf:
            out.append({"source": f"{f.stem}#{section}", "title": title, "section": section, "text": " ".join(buf)})
    return out


def _bm25(query: str, k: int, docs: list[dict] | None = None) -> list[dict]:
    docs = docs or chunks()
    q = TOK.findall(query.lower())
    toks = [TOK.findall((d["section"] + " " + d["text"]).lower()) for d in docs]
    avg = sum(map(len, toks)) / max(len(toks), 1)
    df = {t: sum(1 for d in toks if t in d) for t in set(q)}
    scored = []
    for d, t in zip(docs, toks):
        s = 0.0
        for w in q:
            tf = t.count(w)
            if tf:
                idf = math.log(1 + (len(docs) - df[w] + 0.5) / (df[w] + 0.5))
                s += idf * tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * len(t) / avg))
        if s > 0:
            scored.append((s, d))
    return [{**d, "score": round(s, 2)} for s, d in sorted(scored, key=lambda x: -x[0])[:k]]


def retrieve(query: str, k: int = 3, source_prefix: str | None = None) -> list[dict]:
    start = time.perf_counter()
    with span("rag.retrieve", index=env("SEARCH_INDEX", "local-bm25"), k=k) as s:
        if env("SEARCH_ENDPOINT"):  # pragma: no cover - Azure AI Search
            from azure.identity import DefaultAzureCredential
            from azure.search.documents import SearchClient

            client = SearchClient(env("SEARCH_ENDPOINT"), env("SEARCH_INDEX", "hospital-kb"), DefaultAzureCredential())
            hits = [{"source": h["source"], "title": h["title"], "section": h["section"], "text": h["text"], "score": h["@search.score"]}
                    for h in client.search(query, top=k, filter=f"search.ismatch('{source_prefix}*', 'source')" if source_prefix else None)]
        else:
            docs = [c for c in chunks() if not source_prefix or c["source"].startswith(source_prefix)]
            hits = _bm25(query, k, docs)
        s.set_attribute("hits", len(hits))
    rag_latency_ms.observe((time.perf_counter() - start) * 1000)
    rag_requests.labels("hit" if hits else "empty").inc()
    return hits

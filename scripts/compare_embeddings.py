"""Compare embedding models on your questions with known answers.

  uv run python scripts/compare_embeddings.py gemini-embedding-001 gemini-embedding-2
  uv run python scripts/compare_embeddings.py gemini-embedding-001 gemini-embedding-001@256
  uv run python scripts/compare_embeddings.py gemini-embedding-001 local:BAAI/bge-small-en-v1.5
  ... add --show to see the top 5 chunks for every question

Each model embeds your chunks once (after that the cache answers) and questions from
eval/retrieval_set.jsonl. Search is exact: every question is compared with every chunk.
The table goes to NOTES.md, between two markers.
"""

import argparse
import asyncio
import statistics
import sys
import time
from pathlib import Path

from sqlalchemy import select

from founderdesk.config import get_settings
from founderdesk.db.models import Chunk, Document, EmbeddingCache
from founderdesk.db.session import make_engine, make_sessionmaker
from founderdesk.ingest.embed import (
    EmbeddingError,
    TokenPace,
    build_embedder,
    cosine,
    embed_chunks,
)
from founderdesk.retrieval.evalset import first_hit, load_cases, summarise

START, END = "<!-- embeddings:start -->", "<!-- embeddings:end -->"


async def load_vectors(session, embedder, strategy: str) -> list[tuple[dict, list[float]]]:
    stmt = (
        select(Chunk, Document.title, Document.source_url, EmbeddingCache.vector)
        .join(Document, Document.id == Chunk.document_id)
        .join(EmbeddingCache, EmbeddingCache.sha256 == Chunk.sha256)
        .where(
            Chunk.strategy == strategy,
            Chunk.kind != "parent",
            EmbeddingCache.model == embedder.model,
            EmbeddingCache.dims == embedder.dims,
        )
    )
    rows = []
    for chunk, title, url, vector in await session.execute(stmt):
        rows.append(
            (
                {
                    "document": title,
                    "url": url or "",
                    "path": chunk.metadata_.get("path", ""),
                    "page_no": chunk.page_no,
                    "page_end": chunk.page_end,
                    "text": chunk.text,
                },
                vector,
            )
        )
    return rows


def top(question: list[float], rows: list[tuple[dict, list[float]]], k: int) -> list[dict]:
    scored = sorted(
        ((cosine(question, vector), row) for row, vector in rows),
        key=lambda item: -item[0],
    )
    return [{**row, "score": round(score, 3)} for score, row in scored[:k]]


async def run_model(session, settings, spec: str, cases, args) -> dict:
    name, _, size = spec.partition("@")
    embedder = build_embedder(settings, name, int(size) if size else None)
    if embedder is None:
        raise EmbeddingError("no GEMINI_API_KEY (or EMBED_API_KEY) in .env")

    try:
        made = await embed_chunks(
            session,
            embedder,
            settings.chunk_strategy,
            batch=settings.embed_batch,
            pace=TokenPace(settings.embed_tpm),
        )
        rows = await load_vectors(session, embedder, settings.chunk_strategy)
        started = time.perf_counter()
        questions = await embedder.embed([case.q for case in cases], query=True)
        millis = (time.perf_counter() - started) * 1000 / max(1, len(cases))
        ranks, best, lists = [], {"yes": [], "no": []}, []
        for case, vector in zip(cases, questions, strict=True):
            results = top(vector, rows, max(args.k, 20))
            lists.append(results[: args.k])
            best["yes" if case.answerable else "no"].append(results[0]["score"] if results else 0.0)
            if case.answerable:
                ranks.append(first_hit(case, results))
        return {
            "label": f"{embedder.model} @ {embedder.dims}",
            "new": made["embedded"],
            "chunks": len(rows),
            "mb": len(rows) * embedder.dims * 4 / 1e6,
            "ms": millis,
            "ranks": ranks,
            "lists": lists,
            "best_yes": statistics.median(best["yes"]) if best["yes"] else 0.0,
            "best_no": max(best["no"]) if best["no"] else 0.0,
            **summarise(ranks, args.k),
        }
    finally:
        if hasattr(embedder, "aclose"):
            await embedder.aclose()


def report(results: list[dict], cases, k: int) -> str:
    lines = [
        f"| Model @ size | Hit@{k} | MRR | Vectors | MB | ms per question | "
        "Best score: answerable (median) | unanswerable (max) |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for result in results:
        lines.append(
            f"| {result['label']} | {result['hit']:.0%} | {result['mrr']:.2f} "
            f"| {result['chunks']:,} | {result['mb']:.1f} | {result['ms']:.0f} "
            f"| {result['best_yes']:.2f} | {result['best_no']:.2f} |"
        )
    answerable = [case for case in cases if case.answerable]
    lines += ["", "Rank of the first right chunk for every question (- = not in the top 20):", ""]
    lines += ["| # | Question | " + " | ".join(result["label"] for result in results) + " |"]
    lines += ["|---|---|" + "---|" * len(results)]
    for index, case in enumerate(answerable):
        ranks = " | ".join(str(result["ranks"][index] or "-") for result in results)
        lines.append(f"| {index + 1} | {case.q[:70].replace('|', '/')} | {ranks} |")
    return "\n".join(lines)


def write_notes(path: Path, block: str) -> None:
    text = path.read_text(encoding="utf-8") if path.exists() else "# Notes\n"
    body = f"{START}\n{block}\n{END}"
    if START in text and END in text:
        text = text[: text.index(START)] + body + text[text.index(END) + len(END) :]
    else:
        text = text.rstrip("\n") + f"\n\n## D12 · Embedding models compared\n\n{body}\n"
    path.write_text(text, encoding="utf-8")


async def main_async(args: argparse.Namespace) -> int:
    settings = get_settings()
    cases = load_cases(Path(args.set))
    if not any(case.answerable for case in cases):
        print(f"{args.set} has no question with an 'expect' yet: fill it in first.")
        return 1

    engine = make_engine(settings)
    results = []
    try:
        async with make_sessionmaker(engine)() as session:
            for spec in args.models:
                try:
                    results.append(await run_model(session, settings, spec, cases, args))
                except EmbeddingError as error:
                    print(f"{spec}: stopped: {error}. What was embedded is saved: run it again.")
                    return 1
                print(f"{results[-1]['label']}: {results[-1]['new']} chunk(s) embedded now")
    finally:
        await engine.dispose()

    if args.show:
        for index, case in enumerate(cases):
            print(f"\nQ{index + 1}. {case.q}")
            for result in results:
                print(f"  {result['label']}")
                for row in result["lists"][index]:
                    start = " ".join(row["text"].split())[:70]
                    print(
                        f"    {row['score']:.3f}  {row['document'][:30]} "
                        f"p.{row['page_no']}  {start}"
                    )

    block = report(results, cases, args.k)
    print("\n" + block)
    write_notes(Path(args.notes), block)
    print(f"\nWritten to {args.notes} between the embeddings markers.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("models", nargs="+", help="model names; name@256 sets the vector size")
    parser.add_argument("--set", default="eval/retrieval_set.jsonl")
    parser.add_argument("--k", type=int, default=5)
    parser.add_argument("--show", action="store_true", help="print the top chunks per question")
    parser.add_argument("--notes", default="NOTES.md")
    return asyncio.run(main_async(parser.parse_args()))


if __name__ == "__main__":
    sys.exit(main())

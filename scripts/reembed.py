"""Recomputes the stored vectors of entities, facts and episodes with the real embedding model.

Run it once after setting KRYPTODB_USE_REAL_EMBEDDINGS=1, and again if facts were saved while it was 0:
vectors made without the model carry no meaning. It can be repeated safely and changes nothing but vectors.

    uv run --extra embeddings python scripts/reembed.py --dry-run
    uv run --extra embeddings python scripts/reembed.py
"""

from __future__ import annotations

import argparse

from dotenv import load_dotenv

load_dotenv()  # before the kryptodb imports, which read their settings on import

from kryptodb.bootstrap import configured_storage_mode
from kryptodb.infrastructure.embeddings import LocalSentenceEmbedder
from kryptodb.infrastructure.neo4j.client import neo4j_client

# Forgotten facts stay without a vector. The fact text is the one Neo4jMemoryStore embeds on saving.
SOURCES = {
    "entities": ("(x:Entity)", "x.name IS NOT NULL", "x.name"),
    "facts": (
        "(s:Entity)-[x:FACT]->(o:Entity)",
        "x.status <> 'revoked'",
        "coalesce(x.description, s.name + ' ' + x.predicate + ' ' + o.name)",
    ),
    "episodes": ("(x:Episode)", "x.summary IS NOT NULL", "x.summary"),
}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="only count")
    parser.add_argument("--batch-size", type=int, default=200)
    args = parser.parse_args()
    if configured_storage_mode() != "plaintext":
        parser.error("only plaintext storage keeps vectors in Neo4j")

    neo4j_client.connect()
    embedder = None if args.dry_run else LocalSentenceEmbedder()
    for name, (pattern, condition, text) in SOURCES.items():
        records, _, _ = neo4j_client.execute_query_with_retry(
            f"MATCH {pattern} WHERE {condition} RETURN elementId(x) AS id, {text} AS text"
        )
        rows = [(r["id"], r["text"]) for r in records if r["text"] and r["text"].strip()]
        for start in range(0, 0 if args.dry_run else len(rows), args.batch_size):
            batch = rows[start : start + args.batch_size]
            vectors = embedder.embed_batch([content for _, content in batch])
            neo4j_client.execute_query_with_retry(
                # The condition is repeated in case a fact was forgotten meanwhile
                f"UNWIND $rows AS row MATCH {pattern} WHERE elementId(x) = row.id AND {condition} "
                "SET x.embedding = row.vector, x.embedding_pending = false",
                rows=[{"id": i, "vector": v} for (i, _), v in zip(batch, vectors)],
            )
        print(f"{name}: {len(rows)} {'to re-embed' if args.dry_run else 're-embedded'}")


if __name__ == "__main__":
    main()

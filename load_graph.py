"""
Load the TBox (ontology.json) and ABox (consensus_data.json + entities.json) into Neo4j.

Without --commit this only prints a schema/counts summary and a sample subgraph for the first
document, so a first run can always be inspected before anything is written. Writes are all
MERGE-based, so re-running with --commit is idempotent.

Usage:
    python load_graph.py             # dry run: print summary only, write nothing
    python load_graph.py --commit     # actually write to Neo4j
"""

import argparse
import json
from collections import defaultdict
from pathlib import Path

from neo4j import GraphDatabase

import config
from extract_entities import get_chunks

CONSENSUS_JSON = Path(__file__).parent / "output" / "consensus_data.json"
ENTITIES_JSON = Path(__file__).parent / "output" / "entities.json"
ONTOLOGY_JSON = Path(__file__).parent / "output" / "ontology.json"

CONSTRAINTS = [
    "CREATE CONSTRAINT concept_cui IF NOT EXISTS FOR (c:Concept) REQUIRE c.cui IS UNIQUE",
    "CREATE CONSTRAINT document_id IF NOT EXISTS FOR (d:Document) REQUIRE d.id IS UNIQUE",
    "CREATE CONSTRAINT chunk_id IF NOT EXISTS FOR (ch:Chunk) REQUIRE ch.id IS UNIQUE",
    "CREATE CONSTRAINT mention_id IF NOT EXISTS FOR (m:Mention) REQUIRE m.id IS UNIQUE",
]

CONCEPT_QUERY = """
UNWIND $rows AS row
MERGE (c:Concept {cui: row.cui})
SET c.preferred_name = row.preferred_name, c.semantic_type = row.semantic_type, c.sctid = row.sctid
"""

DOCUMENT_QUERY = """
UNWIND $rows AS row
MERGE (d:Document {id: row.id})
SET d.title = row.title, d.year = row.year, d.review_group = row.review_group,
    d.conference = row.conference, d.domain = row.domain, d.domain_slug = row.domain_slug,
    d.source_url = row.source_url
"""

CHUNK_QUERY = """
UNWIND $rows AS row
MATCH (d:Document {id: row.document_id})
MERGE (ch:Chunk {id: row.chunk_id})
SET ch.section = row.section, ch.item_number = row.item_number, ch.order = row.order, ch.text = row.text
MERGE (d)-[:HAS_CHUNK]->(ch)
"""

MENTION_QUERY = """
UNWIND $rows AS row
MATCH (ch:Chunk {id: row.chunk_id})
MERGE (m:Mention {id: row.mention_id})
SET m.text = row.text, m.entity_type = row.entity_type, m.match_method = row.match_method,
    m.confidence = row.confidence
MERGE (ch)-[:HAS_MENTION]->(m)
WITH m, row WHERE row.cui IS NOT NULL
MATCH (c:Concept {cui: row.cui})
MERGE (m)-[:REFERS_TO]->(c)
"""


def create_constraints(tx):
    for stmt in CONSTRAINTS:
        tx.run(stmt)


def run_rows(tx, label, query, rows):
    if not rows:
        print(f"  no {label} to load")
        return
    tx.run(query, rows=rows)
    print(f"  loaded {len(rows)} {label}")


def load_concept_relationships(tx, rel_type, rows):
    # rel_type always comes from build_ontology.py's fixed RELA_TO_REL vocabulary, never
    # user/API text, so it's safe to interpolate into the query.
    query = f"""
    UNWIND $rows AS row
    MATCH (s:Concept {{cui: row.source_cui}})
    MATCH (t:Concept {{cui: row.target_cui}})
    MERGE (s)-[r:{rel_type}]->(t)
    SET r.rela = row.rela
    """
    tx.run(query, rows=rows)
    print(f"  loaded {len(rows)} :{rel_type} relationships")


def document_rows(documents):
    return [
        {
            "id": e["id"],
            "title": e["title"],
            "year": e["year"],
            "review_group": e["review_group"],
            "conference": e["conference"],
            "domain": e["domain"],
            "domain_slug": e["domain_slug"],
            "source_url": e["source_url"],
        }
        for e in documents
    ]


def print_dry_run_summary(doc_rows, chunk_rows, mentions, ontology):
    linked = [m for m in mentions if m.get("cui")]
    rel_counts = defaultdict(int)
    for r in ontology["relationships"]:
        rel_counts[r["type"]] += 1

    print("=== DRY RUN: schema summary (nothing written) ===")
    print(f"(:Document)   {len(doc_rows)}")
    print(f"(:Chunk)      {len(chunk_rows)}")
    print(f"(:Mention)    {len(mentions)}  ({len(linked)} linked to a Concept, {len(mentions) - len(linked)} unlinked)")
    print(f"(:Concept)    {len(ontology['concepts'])}")
    print("---")
    print(f"HAS_CHUNK     {len(chunk_rows)}")
    print(f"HAS_MENTION   {len(mentions)}")
    print(f"REFERS_TO     {len(linked)}")
    for rel_type, count in sorted(rel_counts.items()):
        print(f"{rel_type:<13} {count}")

    if doc_rows and chunk_rows:
        sample_doc = doc_rows[0]
        sample_chunks = [c for c in chunk_rows if c["document_id"] == sample_doc["id"]]
        print(f"\n--- Sample: Document {sample_doc['id']} ({sample_doc['title']!r}) ---")
        for ch in sample_chunks:
            print(f"  Chunk {ch['chunk_id']} [{ch['section']}]: {ch['text'][:120]!r}...")
            for m in mentions:
                if m["chunk_id"] != ch["chunk_id"]:
                    continue
                target = f"-> Concept({m['cui']}, {m['matched_name']!r})" if m.get("cui") else "-> (unlinked)"
                print(f"    Mention {m['text']!r} [{m['entity_type']}] {target}")

    print("\nRun again with --commit to write this to Neo4j.")


def main():
    parser = argparse.ArgumentParser(description="Load TBox/ABox data into Neo4j.")
    parser.add_argument("--commit", action="store_true", help="Actually write to Neo4j (default: dry run).")
    args = parser.parse_args()

    documents = json.loads(CONSENSUS_JSON.read_text(encoding="utf-8"))
    mentions = json.loads(ENTITIES_JSON.read_text(encoding="utf-8")) if ENTITIES_JSON.exists() else []
    ontology = json.loads(ONTOLOGY_JSON.read_text(encoding="utf-8")) if ONTOLOGY_JSON.exists() else {"concepts": [], "relationships": []}

    doc_rows = document_rows(documents)
    chunk_rows = [chunk for entry in documents for chunk in get_chunks(entry)]

    if not args.commit:
        print_dry_run_summary(doc_rows, chunk_rows, mentions, ontology)
        return

    config.require("NEO4J_PASSWORD")
    relationships_by_type = defaultdict(list)
    for r in ontology["relationships"]:
        relationships_by_type[r["type"]].append(r)

    driver = GraphDatabase.driver(config.NEO4J_URI, auth=(config.NEO4J_USER, config.NEO4J_PASSWORD))
    with driver.session() as session:
        print("Creating constraints...")
        session.execute_write(create_constraints)

        print("Loading TBox (concepts + relationships)...")
        session.execute_write(run_rows, "concepts", CONCEPT_QUERY, ontology["concepts"])
        for rel_type, rows in relationships_by_type.items():
            session.execute_write(load_concept_relationships, rel_type, rows)

        print("Loading ABox (documents, chunks, mentions)...")
        session.execute_write(run_rows, "documents", DOCUMENT_QUERY, doc_rows)
        session.execute_write(run_rows, "chunks", CHUNK_QUERY, chunk_rows)
        session.execute_write(run_rows, "mentions", MENTION_QUERY, mentions)
    driver.close()
    print("\nDone.")


if __name__ == "__main__":
    main()

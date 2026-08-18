"""
Build the TBox (ontology layer) for the concepts linked in output/entities.json.

For each unique CUI found there, fetches its preferred name, semantic type, and SNOMED-CT
concept id from UMLS, plus its immediate SNOMED-CT relationships (parents, and typed clinical
relations like "may_treat"/"finding_site_of"), mapped to a small fixed relationship vocabulary:
IS_A, TREATS, LOCATED_IN, CAUSES, ASSOCIATED_WITH.

Usage:
    python build_ontology.py            # build/update ontology.json from entities.json
    python build_ontology.py --force     # refetch concepts already cached
"""

import argparse
import json
import time
from pathlib import Path

import requests

import config

UMLS_BASE = "https://uts-ws.nlm.nih.gov/rest"

ENTITIES_JSON = Path(__file__).parent / "output" / "entities.json"
ONTOLOGY_JSON = Path(__file__).parent / "output" / "ontology.json"

RELA_TO_REL = {
    "isa": "IS_A",
    "inverse_isa": "IS_A",
    "may_treat": "TREATS",
    "treats": "TREATS",
    "finding_site_of": "LOCATED_IN",
    "has_finding_site": "LOCATED_IN",
    "procedure_site_of": "LOCATED_IN",
    "has_procedure_site": "LOCATED_IN",
    "cause_of": "CAUSES",
    "due_to": "CAUSES",
}


def fetch(session, url, params=None, retries=3, timeout=25):
    last_exc = None
    for attempt in range(retries):
        try:
            resp = session.get(url, params=params, timeout=timeout)
            resp.raise_for_status()
            return resp
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code < 500:
                raise  # client error (e.g. 404 "no results") won't fix itself on retry
            last_exc = exc
        except requests.RequestException as exc:
            last_exc = exc
        if attempt < retries - 1:
            time.sleep(1.5 * (attempt + 1))
    raise last_exc


def fetch_concept(session, cui):
    resp = fetch(session, f"{UMLS_BASE}/content/current/CUI/{cui}", params={"apiKey": config.UMLS_API_KEY})
    result = resp.json()["result"]
    semantic_types = [s["name"] for s in result.get("semanticTypes", [])]
    return {
        "cui": cui,
        "preferred_name": result.get("name"),
        "semantic_type": semantic_types[0] if semantic_types else None,
    }


def fetch_sctid(session, cui):
    try:
        resp = fetch(
            session,
            f"{UMLS_BASE}/content/current/CUI/{cui}/atoms",
            params={"apiKey": config.UMLS_API_KEY, "sabs": "SNOMEDCT_US", "pageSize": 1},
        )
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 404:
            return None  # CUI has no SNOMED-CT atom
        raise
    data = resp.json()
    results = data.get("result")
    if not results or not isinstance(results, list):
        return None
    code_uri = results[0].get("code") or ""
    return code_uri.rstrip("/").rsplit("/", 1)[-1] or None


def normalize_relation(relation_label, rela):
    if relation_label == "PAR":
        return "IS_A"
    if relation_label == "RO" and rela:
        return RELA_TO_REL.get(rela.lower())
    return None


def fetch_relations(session, cui):
    """Return (relationships, related_concept_stubs) for a CUI's SNOMED-CT relations,
    keeping only IS_A parents and typed RO relations we have a mapping for."""
    try:
        resp = fetch(
            session,
            f"{UMLS_BASE}/content/current/CUI/{cui}/relations",
            params={"apiKey": config.UMLS_API_KEY, "sabs": "SNOMEDCT_US", "pageSize": 100},
        )
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 404:
            return [], []  # CUI has no SNOMED-CT relations
        raise
    data = resp.json()
    results = data.get("result")
    if not results or not isinstance(results, list):
        return [], []

    relationships, stubs = [], []
    for r in results:
        rel_type = normalize_relation(r.get("relationLabel"), r.get("additionalRelationLabel"))
        if not rel_type:
            continue
        related_cui = (r.get("relatedId") or "").rstrip("/").rsplit("/", 1)[-1]
        if not related_cui:
            continue
        relationships.append(
            {
                "source_cui": cui,
                "target_cui": related_cui,
                "type": rel_type,
                "rela": r.get("additionalRelationLabel"),
            }
        )
        stubs.append({"cui": related_cui, "preferred_name": r.get("relatedIdName"), "semantic_type": None})
    return relationships, stubs


def main():
    parser = argparse.ArgumentParser(description="Build TBox ontology data from linked entities.")
    parser.add_argument("--force", action="store_true", help="Refetch concepts already cached in ontology.json.")
    parser.add_argument("--delay", type=float, default=0.0, help="Delay in seconds between UMLS API calls.")
    args = parser.parse_args()

    config.require("UMLS_API_KEY")

    if not ENTITIES_JSON.exists():
        raise SystemExit(f"{ENTITIES_JSON} not found. Run extract_entities.py first.")
    mentions = json.loads(ENTITIES_JSON.read_text(encoding="utf-8"))
    cuis = sorted({m["cui"] for m in mentions if m.get("cui")})

    concepts = {}
    relationships = []
    if ONTOLOGY_JSON.exists() and not args.force:
        cached = json.loads(ONTOLOGY_JSON.read_text(encoding="utf-8"))
        concepts = {c["cui"]: c for c in cached["concepts"]}
        relationships = cached["relationships"]

    session = requests.Session()
    todo = [c for c in cuis if args.force or c not in concepts]
    print(f"{len(cuis)} unique concepts linked, {len(todo)} to fetch")

    seen_rel_keys = {(r["source_cui"], r["target_cui"], r["type"]) for r in relationships}
    for n, cui in enumerate(todo, start=1):
        print(f"[{n}/{len(todo)}] {cui}")
        concept = fetch_concept(session, cui)
        concept["sctid"] = fetch_sctid(session, cui)
        concepts[cui] = concept
        print(f"    {concept['preferred_name']!r} ({concept['semantic_type']}, SCTID {concept['sctid']})")

        rels, stubs = fetch_relations(session, cui)
        for rel in rels:
            key = (rel["source_cui"], rel["target_cui"], rel["type"])
            if key not in seen_rel_keys:
                relationships.append(rel)
                seen_rel_keys.add(key)
        for stub in stubs:
            concepts.setdefault(stub["cui"], stub)
        print(f"    {len(rels)} relationships")
        if args.delay:
            time.sleep(args.delay)

    ONTOLOGY_JSON.write_text(
        json.dumps({"concepts": list(concepts.values()), "relationships": relationships}, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    print(f"\nWrote {len(concepts)} concepts and {len(relationships)} relationships to {ONTOLOGY_JSON}")


if __name__ == "__main__":
    main()

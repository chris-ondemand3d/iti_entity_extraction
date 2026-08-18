"""
Extract clinical entities from ITI consensus statements and link them to UMLS/SNOMED-CT
concepts.

Linking does not rely on exact string matching: an LLM (Gemini) first normalizes each extracted
entity's surface form into a canonical clinical name, that name is used to search the UMLS UTS
API across all source vocabularies, and when the search returns multiple candidates the LLM
picks the one that best fits the entity's sentence context.

Usage:
    python extract_entities.py --limit 3            # first 3 documents
    python extract_entities.py                       # all documents
    python extract_entities.py --ids 1819 1808       # specific documents
    python extract_entities.py --force                # reprocess documents already cached
"""

import argparse
import json
import time
from pathlib import Path

import requests
from google import genai
from google.genai import types

import config

UMLS_BASE = "https://uts-ws.nlm.nih.gov/rest"

ENTITY_TYPES = [
    "Disease/Condition",
    "Anatomical Site",
    "Procedure/Intervention",
    "Material/Device",
    "Medication",
    "Risk Factor",
    "Finding/Outcome",
    "Patient Population",
]

CONSENSUS_JSON = Path(__file__).parent / "output" / "consensus_data.json"
ENTITIES_JSON = Path(__file__).parent / "output" / "entities.json"

NER_PROMPT = """You are extracting clinical/biomedical entities from a sentence taken from a \
dental implantology consensus statement.

Text:
\"\"\"{text}\"\"\"

Extract every distinct clinical entity mentioned, choosing the single best-fitting type from \
this fixed list: {types}.

For each entity return:
- "text": the exact surface form as it appears in the text
- "normalized_name": a clean, canonical clinical name suitable for looking up in a medical \
terminology database (expand abbreviations, fix casing, singular form)
- "entity_type": one of the types above

Return ONLY a JSON array of objects with keys text, normalized_name, entity_type. If there are \
no clinical entities, return [].
"""

DISAMBIGUATION_PROMPT = """A clinical entity was extracted from this text:

Sentence: \"\"\"{text}\"\"\"
Entity surface form: "{entity_text}"
Entity type: {entity_type}

Candidate UMLS/SNOMED-CT concepts (from a terminology search), each with a CUI and preferred \
name:
{candidates}

Which candidate best matches the entity as used in this sentence? Consider synonyms, \
abbreviations, and clinical context -- do not just match strings literally.

Return ONLY a JSON object: {{"cui": "<chosen CUI>", "confidence": <0-1 float>}}, or \
{{"cui": null, "confidence": 0}} if none of the candidates are a good match.
"""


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


def call_gemini_json(client, prompt, retries=3):
    last_exc = None
    for attempt in range(retries):
        try:
            resp = client.models.generate_content(
                model=config.GEMINI_MODEL,
                contents=prompt,
                config=types.GenerateContentConfig(response_mime_type="application/json"),
            )
            return json.loads(resp.text)
        except Exception as exc:  # noqa: BLE001 - broad: SDK/network/JSON errors all just retry
            last_exc = exc
            if attempt < retries - 1:
                time.sleep(1.5 * (attempt + 1))
    raise last_exc


def get_chunks(entry):
    chunks = []
    for section_key, section_label in [
        ("consensus_statements", "consensus_statement"),
        ("clinical_recommendations", "clinical_recommendation"),
    ]:
        items = (entry.get(section_key) or {}).get("items") or []
        for order, item in enumerate(items):
            parts = [p for p in (item.get("heading"), item.get("text")) if p]
            text = "\n\n".join(parts).strip()
            if not text:
                continue
            chunks.append(
                {
                    "chunk_id": f"{entry['id']}-{section_label}-{order}",
                    "document_id": entry["id"],
                    "section": section_label,
                    "item_number": item.get("number"),
                    "order": order,
                    "text": text,
                }
            )
    return chunks


def extract_entities(client, chunk_text):
    prompt = NER_PROMPT.format(text=chunk_text, types=", ".join(ENTITY_TYPES))
    entities = call_gemini_json(client, prompt)
    return [e for e in entities if e.get("text") and e.get("normalized_name")]


def check_snomed(session, cui):
    """Return (sctid, snomed_name) if the CUI has a SNOMED-CT atom, else (None, None)."""
    try:
        resp = fetch(
            session,
            f"{UMLS_BASE}/content/current/CUI/{cui}/atoms",
            params={"apiKey": config.UMLS_API_KEY, "sabs": "SNOMEDCT_US", "pageSize": 1},
        )
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 404:
            return None, None  # CUI has no SNOMED-CT atom
        raise
    results = resp.json().get("result")
    if not results or not isinstance(results, list):
        return None, None
    atom = results[0]
    sctid = (atom.get("code") or "").rstrip("/").rsplit("/", 1)[-1] or None
    return sctid, atom.get("name")


def umls_search(session, term, page_size=8):
    params = {
        "string": term,
        "apiKey": config.UMLS_API_KEY,
        "returnIdType": "concept",
        "pageSize": page_size,
    }
    resp = fetch(session, f"{UMLS_BASE}/search/current", params=params)
    results = resp.json().get("result", {}).get("results", [])
    return [r for r in results if r.get("ui") and r["ui"] != "NONE"]


def disambiguate(client, chunk_text, entity):
    candidates = entity["_candidates"]
    candidate_lines = "\n".join(f'- CUI {c["ui"]}: "{c["name"]}"' for c in candidates)
    prompt = DISAMBIGUATION_PROMPT.format(
        text=chunk_text,
        entity_text=entity["text"],
        entity_type=entity["entity_type"],
        candidates=candidate_lines,
    )
    return call_gemini_json(client, prompt)


def link_entity(client, umls_session, chunk_text, entity, delay=0.0):
    candidates = umls_search(umls_session, entity["normalized_name"])
    if delay:
        time.sleep(delay)

    if not candidates:
        result = {"cui": None, "matched_name": None, "match_method": "no_candidates", "confidence": 0.0}
    elif len(candidates) == 1:
        c = candidates[0]
        result = {"cui": c["ui"], "matched_name": c["name"], "match_method": "single_candidate", "confidence": 0.8}
    else:
        entity["_candidates"] = candidates
        picked = disambiguate(client, chunk_text, entity)
        cui = picked.get("cui")
        if not cui:
            result = {"cui": None, "matched_name": None, "match_method": "llm_no_match", "confidence": 0.0}
        else:
            match = next((c for c in candidates if c["ui"] == cui), None)
            result = {
                "cui": cui,
                "matched_name": match["name"] if match else None,
                "match_method": "llm_disambiguated",
                "confidence": picked.get("confidence", 0.7),
            }

    sctid, snomed_name = (None, None)
    if result["cui"]:
        sctid, snomed_name = check_snomed(umls_session, result["cui"])
        if delay:
            time.sleep(delay)
    result["is_snomed"] = sctid is not None
    result["snomed_id"] = sctid
    result["snomed_name"] = snomed_name
    return result


def process_document(client, umls_session, entry, delay=0.0):
    mentions = []
    for chunk in get_chunks(entry):
        entities = extract_entities(client, chunk["text"])
        for i, entity in enumerate(entities):
            link = link_entity(client, umls_session, chunk["text"], entity, delay=delay)
            mentions.append(
                {
                    "mention_id": f"{chunk['chunk_id']}-m{i}",
                    "document_id": chunk["document_id"],
                    "chunk_id": chunk["chunk_id"],
                    "section": chunk["section"],
                    "item_number": chunk["item_number"],
                    "chunk_order": chunk["order"],
                    "chunk_text": chunk["text"],
                    "text": entity["text"],
                    "entity_type": entity["entity_type"],
                    **link,
                }
            )
        print(f"    chunk {chunk['chunk_id']}: {len(entities)} entities")
    return mentions


def main():
    parser = argparse.ArgumentParser(description="Extract and link entities from consensus statements.")
    parser.add_argument("--limit", type=int, default=None, help="Only process the first N documents.")
    parser.add_argument("--ids", type=int, nargs="+", default=None, help="Process only these document ids.")
    parser.add_argument("--force", action="store_true", help="Reprocess documents already cached in entities.json.")
    parser.add_argument("--delay", type=float, default=0.0, help="Delay in seconds between UMLS API calls.")
    args = parser.parse_args()

    config.require("GOOGLE_API_KEY", "UMLS_API_KEY")

    entries = json.loads(CONSENSUS_JSON.read_text(encoding="utf-8"))
    if args.ids:
        entries = [e for e in entries if e["id"] in args.ids]
    elif args.limit:
        entries = entries[: args.limit]

    by_doc = {}
    if ENTITIES_JSON.exists():
        for m in json.loads(ENTITIES_JSON.read_text(encoding="utf-8")):
            by_doc.setdefault(m["document_id"], []).append(m)

    client = genai.Client(api_key=config.GOOGLE_API_KEY)
    umls_session = requests.Session()

    for n, entry in enumerate(entries, start=1):
        if not args.force and entry["id"] in by_doc:
            print(f"[{n}/{len(entries)}] id={entry['id']}: cached, skipping")
            continue
        print(f"[{n}/{len(entries)}] id={entry['id']}: {entry['title']}")
        by_doc[entry["id"]] = process_document(client, umls_session, entry, delay=args.delay)

    all_mentions = [m for doc_id in by_doc for m in by_doc[doc_id]]
    ENTITIES_JSON.write_text(json.dumps(all_mentions, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nWrote {len(all_mentions)} mentions across {len(by_doc)} documents to {ENTITIES_JSON}")


if __name__ == "__main__":
    main()

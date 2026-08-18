# ITI Consensus Knowledge Graph

A scraper and knowledge-graph pipeline for the [ITI Academy Consensus Database](https://academy.iti.org/academy/consensus-database),
a dental implantology consensus-statement archive. The scraper extracts every consensus
statement's metadata, content, and referenced PDFs into a single JSON file; a three-stage
pipeline then extracts clinical entities from that text, links them to UMLS/SNOMED-CT concepts,
and loads everything into Neo4j as a GraphRAG-ready knowledge graph.

## Setup

```bash
python -m venv .venv && source .venv/bin/activate   # .venv already exists in this repo
pip install -r requirements.txt
cp .env.example .env   # fill in UMLS_API_KEY, GOOGLE_API_KEY, NEO4J_PASSWORD
```

## Usage

### 1. Scrape

```bash
python iti_consensus_scraper.py --limit 3            # try first 3 entries
python iti_consensus_scraper.py                       # scrape all ~70 entries
python iti_consensus_scraper.py --ids 1819 1808 1701  # scrape specific ids
python iti_consensus_scraper.py --discover             # force re-scan of id range instead of using the cache
```

> **Note:** every run of `iti_consensus_scraper.py` — including `--ids` and `--limit` runs —
> overwrites `output/consensus_data.json` with only the entries it just scraped, rather than
> merging into what's already there. Follow up a narrow `--ids`/`--limit` run with a plain
> `python iti_consensus_scraper.py` (uses the cached id list, so it's fast) to restore the full
> dataset before running the entity/graph pipeline below.

### 2. Extract entities, link to UMLS/SNOMED-CT, and load into Neo4j

```bash
docker compose up -d                     # start local Neo4j (localhost:7474 / bolt://localhost:7687)
python extract_entities.py --limit 3      # NER + UMLS/SNOMED-CT linking, on a small sample first
python extract_entities.py                # all documents (resumable; --force to reprocess)
python build_ontology.py                  # fetch TBox data (parents/relations) for linked concepts
python load_graph.py                      # dry run: print schema/counts summary, write nothing
python load_graph.py --commit             # actually load into Neo4j (idempotent, MERGE-based)
```

## How it works

The site's listing page renders results via a client-side JS widget backed by a search API
that requires an authenticated session, so it returns nothing for guests. Individual detail
pages, however, are fully server-rendered and public, and are resolved purely by a numeric id
at the end of the URL — the slug text is cosmetic and ignored by the server:

```
https://academy.iti.org/academy/consensus-database/consensus-statement/-/consensus/<any-slug>/<id>
```

So discovery works by brute-force probing a range of ids (1–3000 by default) and keeping the
ones that render a real, non-placeholder consensus statement. The resulting id list is cached
to `output/discovered_ids.json` so subsequent runs skip the full rescan; pass `--discover` to
force a fresh scan if the database grows.

For each discovered id, the detail page HTML is parsed (via BeautifulSoup/lxml) to extract
title, year, review group, conference, learning domain, authors, references, and video URL.
Reference links ending in `.pdf` are downloaded into `output/pdfs/`; existing non-empty files
are treated as cached and skipped.

### Entity extraction & UMLS/SNOMED-CT linking (`extract_entities.py`)

For each item in `consensus_statements` and `clinical_recommendations` (a "chunk"), Gemini
extracts clinical entities constrained to a fixed type vocabulary (Disease/Condition, Anatomical
Site, Procedure/Intervention, Material/Device, Medication, Risk Factor, Finding/Outcome, Patient
Population) plus a normalized lookup name. That name is searched against the UMLS UTS API across
all source vocabularies; when the search returns multiple candidates, Gemini disambiguates using
the entity's sentence context — linking doesn't rely on exact string matching, since the source
text uses synonyms, acronyms, and phrasing variants.

### Ontology construction (`build_ontology.py`)

For each unique concept (CUI) linked in `entities.json`, fetches its preferred name, semantic
type, SNOMED-CT id, and immediate SNOMED-CT relations, mapped from UMLS `RELA` values to a fixed
relationship vocabulary: `IS_A` (parents), `TREATS`, `LOCATED_IN`, `CAUSES`; anything not in that
mapping is skipped rather than dumped into a noisy catch-all.

### Graph loading (`load_graph.py`)

Loads two intersecting layers into Neo4j via `MERGE` (idempotent, safe to rerun):
- **TBox (ontology)**: `:Concept` nodes with `IS_A`/`TREATS`/`LOCATED_IN`/`CAUSES` relationships
  between them.
- **ABox (instances)**: `(:Document)-[:HAS_CHUNK]->(:Chunk)-[:HAS_MENTION]->(:Mention)-[:REFERS_TO]->(:Concept)`,
  connecting each scraped document down to the specific concepts it mentions.

Defaults to a dry run — prints node/relationship counts and a sample subgraph, writes nothing —
pass `--commit` to actually write.

## Output

- `output/consensus_data.json` — a JSON array of all scraped entries.
- `output/discovered_ids.json` — cached list of valid consensus statement ids.
- `output/pdfs/` — downloaded reference PDFs, named `<id>_<slugified-title>_<slugified-filename>.pdf`.
- `output/entities.json` — extracted entity mentions with their UMLS/SNOMED-CT links.
- `output/ontology.json` — linked concepts and their SNOMED-CT relationships.
- Neo4j graph (after `load_graph.py --commit`) — see schema above.

## Known data quirks

- Id 2201 ("EF-4878") is a known empty placeholder/test entry on the live site (no authors, no
  references, dummy "1,2,3..." content) and is filtered out automatically.
- As verified against the live site on 2026-07-27, ids in [1, 3000) contain exactly 71 raw
  matches, 70 after excluding the placeholder — this is the expected count to sanity-check
  against after a `--discover` run.

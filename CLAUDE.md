# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A scraper (`iti_consensus_scraper.py`) for the ITI Academy Consensus Database (academy.iti.org),
a dental implantology consensus-statement archive, plus a three-stage pipeline
(`extract_entities.py` → `build_ontology.py` → `load_graph.py`) that turns the scraped text into
a Neo4j knowledge graph: clinical entities linked to UMLS/SNOMED-CT concepts, loaded as an
ontology layer (TBox) plus document/chunk/mention instance data (ABox) for GraphRAG. There is no
package structure, test suite, or build step — each stage is one script plus its output.

## Setup and running

```bash
python -m venv .venv && source .venv/bin/activate   # .venv already exists in this repo
pip install -r requirements.txt
cp .env.example .env   # fill in UMLS_API_KEY, GOOGLE_API_KEY, NEO4J_PASSWORD

python iti_consensus_scraper.py --limit 3            # try first 3 entries
python iti_consensus_scraper.py                       # scrape all ~70 entries
python iti_consensus_scraper.py --ids 1819 1808 1701  # scrape specific ids
python iti_consensus_scraper.py --discover             # force re-scan of id range instead of using the cache

docker compose up -d                     # start local Neo4j (localhost:7474 / bolt://localhost:7687)
python extract_entities.py --limit 3      # NER + UMLS/SNOMED-CT linking, on a small sample first
python build_ontology.py                  # fetch TBox data (parents/relations) for linked concepts
python load_graph.py                      # dry run: print schema/counts summary, write nothing
python load_graph.py --commit             # actually load into Neo4j (idempotent, MERGE-based)
```

No lint/test tooling is configured in this repo.

## Architecture

**The core problem this script works around**: the site's listing page renders results via a
client-side JS widget backed by a search API that requires an authenticated session, so it
returns nothing for guests. Individual detail pages, however, are fully server-rendered and
public, and are resolved purely by a numeric id at the end of the URL — the slug text is
cosmetic and ignored by the server:

```
https://academy.iti.org/academy/consensus-database/consensus-statement/-/consensus/<any-slug>/<id>
```

So discovery works by brute-force probing a range of ids (`DEFAULT_SCAN_START`/`DEFAULT_SCAN_END`,
currently 1–3000) and keeping the ones that render a real, non-placeholder consensus statement
(`discover_ids` / `is_valid_consensus_page`). The resulting id list is cached to
`output/discovered_ids.json` so subsequent runs skip the full rescan; pass `--discover` to
force a fresh scan if the database grows.

**Parsing (`parse_detail_page` and helpers)**: extracts title, year, review group, conference,
learning domain, authors, references, and video URL from the server-rendered HTML via
BeautifulSoup/lxml selectors. Section headings for "consensus statements" vs. "clinical
recommendations" vary across conference years (e.g. 2008-era pages use "General Comments" /
"Treatment Guidelines"), so `get_sections` doesn't hardcode heading names — it treats every
`<h2>` immediately followed by a `.iti-consensus__content` div as a content section, then
`_pick_section` matches sections to categories by keyword. Numbered items within a section are
split using `NUMBER_PATTERNS`, which are anchored to the start of the paragraph so mid-sentence
citations like "Based on Consensus Statement 2, ..." aren't mistaken for new item headers.

**PDF references** (`download_pdfs`): reference links ending in `.pdf` are downloaded into
`output/pdfs/`, named `<id>_<slugified-title>_<slugified-filename>.pdf`; existing non-empty
files are treated as cached and skipped.

**Output**: all scraped entries are written as a single JSON array to
`output/consensus_data.json`.

**Entity extraction & linking (`extract_entities.py`)**: for each item in `consensus_statements`
and `clinical_recommendations` (a "chunk"), Gemini extracts clinical entities constrained to a
fixed type vocabulary (Disease/Condition, Anatomical Site, Procedure/Intervention,
Material/Device, Medication, Risk Factor, Finding/Outcome, Patient Population) and a normalized
lookup name. That name is searched against the UMLS UTS API across all source vocabularies; when the
search returns multiple candidates, Gemini disambiguates using the entity's sentence context
instead of relying on exact string matching. Output: `output/entities.json`, resumable per
document id (`--force` to reprocess).

**Ontology construction (`build_ontology.py`)**: for each unique CUI linked in `entities.json`,
fetches its preferred name/semantic type/SNOMED-CT id, and its immediate SNOMED-CT relations,
mapped from UMLS `RELA` values to a fixed relationship vocabulary (`normalize_relation`):
`PAR` → `IS_A`; `RO` relations with a recognized `RELA` (`may_treat`, `finding_site_of`, etc.) →
`TREATS`/`LOCATED_IN`/`CAUSES`; everything else is skipped rather than dumped into a noisy
catch-all. Output: `output/ontology.json`.

**Graph loading (`load_graph.py`)**: loads the TBox (`:Concept` nodes + `IS_A`/`TREATS`/
`LOCATED_IN`/`CAUSES` relationships from `ontology.json`) and the ABox (`:Document` →
`[:HAS_CHUNK]` → `:Chunk` → `[:HAS_MENTION]` → `:Mention` → `[:REFERS_TO]` → `:Concept`, from
`consensus_data.json` + `entities.json`) into Neo4j via `MERGE`. Defaults to a dry run (prints
node/relationship counts and a sample subgraph, writes nothing); pass `--commit` to actually
write.

## Known data quirks

- Id 2201 ("EF-4878") is a known empty placeholder/test entry on the live site (no authors, no
  references, dummy "1,2,3..." content) and is filtered out by `is_valid_consensus_page`.
- As verified against the live site on 2026-07-27, ids in [1, 3000) contain exactly 71 raw
  matches, 70 after excluding the placeholder — this is the expected count to sanity-check
  against after a `--discover` run.

## Andrej Karpathy Skills for claude.md

Source: https://github.com/multica-ai/andrej-karpathy-skills

Behavioral guidelines to reduce common LLM coding mistakes. Bias toward caution over speed; use
judgment for trivial tasks.

1. **Think Before Coding** — Don't assume. State assumptions explicitly; if uncertain, ask. If
   multiple interpretations exist, present them rather than picking silently. If a simpler
   approach exists, say so. If something is unclear, stop and ask.
2. **Simplicity First** — Minimum code that solves the problem. No features beyond what was
   asked, no speculative abstractions or configurability, no error handling for impossible
   scenarios. If it could be a quarter of the length, rewrite it.
3. **Surgical Changes** — Touch only what you must. Don't "improve" adjacent code, comments, or
   formatting; match existing style. Remove imports/variables your own changes made unused, but
   don't delete pre-existing dead code unless asked — mention it instead. Every changed line
   should trace directly to the user's request.
4. **Goal-Driven Execution** — Transform tasks into verifiable success criteria (e.g. "fix the
   bug" → "write a test that reproduces it, then make it pass") and loop until verified. For
   multi-step tasks, state a brief plan with a verification check per step.

# Scope-drift pipeline architecture

Technical schema for `main.py` — what each step runs, what it reads, what it writes, and how a run id ties it all together.

---

## The run id is the join key

Everything is keyed on a single run timestamp of the form `YYYYMMDD_HHMMSS`. `main.py` resolves it once and exports it as `RUN_TIMESTAMP` to every child process; each step then reads and writes `<table>_{timestamp}` in BigQuery. Reusing an existing run means passing `-t`, and only `--export` mints a new id (from `datetime.now()`) when you don't supply one.

```
main.py -t 20260818_090851
   │
   ├─ loads .env (override=True — .env beats a stale shell key)
   ├─ sets PYTHONUTF8=1, PYTHONIOENCODING=utf-8   (cp1252 breaks the log glyphs)
   ├─ sets RUN_TIMESTAMP, CLUSTER_LEVEL, JOURNALS, SCOPE_* defaults
   └─ runs each step as a subprocess, aborting on the first non-zero exit
```

---

## Pipeline at a glance

```text
1. EXPORT                                    src/cwts_export.py    [--export]
   IN    AIRAK: Publication, PublicationCitation, Journal
   DOES  pick journals + year window, build a weighted citation graph
   OUT   pubs_raw · pub_metadata_raw · cit_links_raw · run_metadata
                              │
                              ▼
2. LEIDEN                              src/subprocess_leiden.py  [--skip-leiden]
   IN    pubs_raw + cit_links_raw
   DOES  CWTS Java jar clusters the graph at three resolutions
   OUT   classification_raw          int_id → micro | meso | macro
                              │
                              ▼
3. TAXONOMY                           src/taxonomy_naming.py  [--skip-taxonomy]
   IN    classification_raw + pub_metadata_raw + Frontiers taxonomy
   DOES  sample 300 papers per cluster, GPT names it
   OUT   cluster_labels_{level}       cluster id → "Thermal Energy Management"
                              │
                              ▼
4. DASHBOARD                    src/build_unified_dashboard.py  [--skip-dashboard]
   IN    classification_raw + pub_metadata_raw + cit_links_raw
         + cluster_labels_{level}
   DOES  find each journal's core clusters, flag out-of-scope papers
   OUT   paper_scope + scope tables in BigQuery (HTML only with --html)
                              │
                              ▼
7. CLEAN DATA PUSH              src/clean_data_push.py  [mandatory, last]
   IN    raw classification + metadata + paper_scope + labels
   DOES  generate stakeholder tables from raw, validate clean columns
   OUT   leiden_output.papers / communities / journals


   off to the side, optional:

6. GT MAP                          scripts/build_gt_network_map.py  [--gt]
   IN    classification_raw + pub_metadata_raw + manual truth .ods
   DOES  overlay manual scope labels on the community map
   OUT   output/gt_network_map.html
```

The opportunity mapper runs as a default step of `main.py` after scope and before the clean data push (`src/opportunities/run.py --run {ts}`, final phase; skip with `--skip-opportunities`), and can also be run standalone. It consumes `classification_raw`, `pub_metadata_raw`, `cluster_labels_meso` and `paper_scope`.

Its market phase is deliberately independent of the export corpus:

1. `world_market.py` sizes and grows all AIRAK level-1 fields across every publisher.
2. Market size and growth alone decide whether a field is an opportunity.
3. Non-Frontiers papers in the citation neighbourhood divide qualified fields into Leiden journal- and section-shaped scopes.
4. Frontiers volume and ownership are attached last to choose the action: greenfield launch, consolidation launch, grow, reroute or gate.

`cwts_export.py` remains Frontiers-seeded because Leiden needs a relevant citation neighbourhood for scope analysis. Counts from that ego network are never labelled or used as global market volume.

A person run is a separate path. `--network-entity person` builds an author citation network, runs Leiden, labels the author communities deterministically (no LLM), builds scope community profiles, and runs author disambiguation (`src/author_identity.py --all`) on every person run. It does not build dashboards, run opportunities, or run the clean data push. See [Person network](#person-network).

`--network-entity both` runs the paper and person pipelines **at the same time**: `main.py` launches two child processes (one per entity) under one shared run id and waits for both; a failure in either fails the whole run. With no timestamp, both children export their networks by default. All outputs write to BigQuery — paper to `raw_citation_network_data` plus `leiden_output`, person to `raw_citation_network_data_person`. Leiden temp files and taxonomy logs are per-entity, so the concurrent branches cannot overwrite each other.

---

## Step reference

| Step | Flag | File | Reads | Writes |
|---|---|---|---|---|
| **1 Export** | default when no `-t`; `--export` forces with `-t` | `src/cwts_export.py` | `ocean-breeze-tier-1.airak` Publication, PublicationCitation, Journal | `pubs_raw_{ts}`, `pub_metadata_raw_{ts}`, `cit_links_raw_{ts}`, `run_metadata_{ts}` |
| **2 Leiden** | on by default, `--skip-leiden` | `src/subprocess_leiden.py` + `publicationclassification.jar` | `pubs_raw_{ts}`, `cit_links_raw_{ts}` | `classification_raw_{ts}` |
| **2b Taxonomy assignment** | `--taxonomy-enrichment` (off by default) | `src/taxonomy_assignment.py` | `classification_raw_{ts}`, `pub_metadata_raw_{ts}`, AIRAK, `fw_taxonomy` v6 | rows appended to `classification_raw_{ts}` with `assignment_method` |
| **3 Taxonomy** | on by default, `--skip-taxonomy` | `src/taxonomy_naming.py` | Leiden rows of `classification_raw_{ts}` ⋈ `pub_metadata_raw_{ts}`, Frontiers taxonomy, OpenAI | `cluster_labels_{level}_{ts}`, `cluster_taxonomy_labels_{level}_{ts}` |
| **4 Dashboard** | on by default, `--skip-dashboard` | `src/build_unified_dashboard.py` | `classification_raw`, `pub_metadata_raw`, `cit_links_raw`, `run_metadata`, labels, OpenAI | `paper_scope_{ts}`, `journal_summary_{ts}`, `scope_*_{ts}`; HTML only with `--html` |
| **5 Opportunities** | on by default, `--skip-opportunities` | `src/opportunities/run.py` (final phase) | raw run tables, OpenAlex | `final_journal_opportunities_{ts}` + stakeholder `runs`/`subfields` in raw; local Excel/JSON |
| **6 GT map** | `--gt` + `--html` (off by default) | `scripts/build_gt_network_map.py` | `manual_scope_check_truth.ods`, `classification_raw`, `pub_metadata_raw` | `output/gt_network_map.html` |
| **7 Clean data push** | mandatory, last, no skip flag | `src/clean_data_push.py` | raw classification, metadata, `paper_scope`, labels, `journal_summary` | `leiden_output.papers`, `communities`, `journals` (append-only; validates columns) |

All BigQuery tables live in project `ocean-tech-adv-analytics-c-tfs`, location EU. HTML lands in `C:\Users\sophie.wilson\Documents\scope_drift_outputs\dashboards`. No PDFs are produced.

---

## Step detail

### 1. Export — `src/cwts_export.py`

Builds the citation network from AIRAK. It picks the journal set (`TOP_N_JOURNALS` or `JOURNAL_IDS_OVERRIDE`), pulls publications in the year window, then expands outward according to `NETWORK_MODE`:

| Mode | Meaning |
|---|---|
| `ego` | Frontiers papers plus their immediate citation neighbours |
| `full` | Frontiers core plus external papers up to `MAX_EXTERNAL_PAPERS` |
| `global` | The whole citation graph for the window (default) |

Edges are then weighted rather than left binary: temporal decay with `TEMPORAL_DECAY_TAU` (default 5 years), a self-citation discount via `SELF_CITE_JOURNAL_WEIGHT` (0.5), and optional bibliographic-coupling edges requiring `BC_MIN_SHARED_REFS` shared references.

Key environment variables: `START_YEAR` (2023), `END_YEAR` (2026), `NETWORK_MODE` (global), `MAX_EXTERNAL_PAPERS` (50000), `ENABLE_EDGE_WEIGHTS`, `ENABLE_BC_EDGES`.

> **Note:** the year window is fixed into the network here and cannot be widened downstream. A run built with `START_YEAR=2023` can never support a 2020 drift baseline.

### 2. Leiden — `src/subprocess_leiden.py`

Pulls `pubs_raw` and `cit_links_raw` out of BigQuery, writes them as tab-separated files into a temporary `leiden_input/`, and shells out to the CWTS Java jar (`nl.cwts.publicationclassification.run.PublicationClassificationCreator`) with `java -Xmx350g`. The result is parsed back as `int_id, micro, meso, macro` and uploaded as `classification_raw_{ts}`, then the temp directory is removed.

Current resolution parameters:

```text
largest_component_only  true
iterations              1000
micro   resolution 1e-5   min cluster size 500
meso    resolution 2e-6   min cluster size 5000
macro   resolution 2e-7   min cluster size 100000
```

Journal is **not** an input — clusters are formed from citation structure alone, which is what makes the downstream scope analysis independent of our own labelling.

> **Note:** `largest_component_only=true` drops papers disconnected from the main component. On run `20260818_090851` that is ~453k of 17.1M rows (2.6%). The export still writes Frontiers papers that have no citation edges into `pubs_raw` and `pub_metadata_raw`, without adding edges.

### 2b. Taxonomy assignment — `src/taxonomy_assignment.py`

Optional. Run it with `python main.py --timestamp <ts> --skip-leiden --taxonomy-enrichment` after Leiden. It does not run unless that flag is set.

Frontiers papers in the run's journal and year window that Leiden did not classify — no citations, or outside the largest component — are scored against the Leiden clusters with taxonomy v6 (`fw_taxonomy`, CORE_TOPIC, score level 3). Profiles are fit on Leiden papers only. A paper is written back into `classification_raw_{ts}` at micro, then meso, then macro, and only as deep as the similarity and margin thresholds allow.

`assignment_method` on that table is `leiden`, `taxonomy`, or `unassigned`. Leiden rows keep their cluster ids. Cluster names stay based on the Leiden rows. The network view still draws citation edges only; community coverage can show the extra taxonomy count beside the Leiden size.

On the `20260827_081311` holdout, macro placement at similarity 0.15 and margin 0.02 was right about 78% of the time. Meso and micro stayed below 41% and 36%, so those levels are closed and a taxonomy row only receives a macro id.

A dry run prints acceptance counts and writes nothing:

```text
python src/taxonomy_assignment.py --timestamp 20260827_081311 --audit
python src/taxonomy_assignment.py --timestamp 20260827_081311 --calibrate
python src/taxonomy_assignment.py --timestamp 20260827_081311
```

### 3. Taxonomy naming — `src/taxonomy_naming.py`

Turns numeric cluster ids into readable labels. It joins classification to metadata, samples papers per cluster, builds a per-cluster brief, and asks GPT to assign each cluster to `core` and `bleed` categories from the Frontiers taxonomy. `export_dashboard_labels` then takes the top-ranked core category as `short_label`. When `assignment_method` is present, only `leiden` rows are sampled, so taxonomy-assigned papers do not change the names.

Levels come from the module constant `CLUSTER_LEVELS = ("micro", "meso", "macro")` — there is no CLI or environment override, and no checkpoint/resume. Both output tables are written with `if_exists="replace"`.

Requires `OPENAI_API_KEY` (or `GPT4_OPENAI_KEY`); the script calls `load_dotenv(override=True)` itself, so running it directly is fine as long as the working directory is the repo root.

> **Assumption to watch:** a cluster only gets a label if some taxonomy category clears `SCOPE_PCT_FLOOR` / `L1_ARTICLE_SHARE_FLOOR` on its 300-paper sample. Broad, heterogeneous clusters spread thin and yield no `core` row, so they silently end up unlabelled — coverage on `20260818_090851` is 89% micro, 53% meso, 29% macro.

### 4. Unified dashboard — `src/build_unified_dashboard.py`

The analytical heart of the pipeline. For each journal in `JOURNALS` it determines primary clusters by `PRIMARY_COVERAGE` (0.8) coverage, flags out-of-scope papers, and layers on several LLM passes: borderline community judging, hard negatives, and paper-level demotion inside method-broad primary communities. LLM results are cached to `cwts_output/scope_llm_borderline_*.json` and `scope_paper_llm_*.json`.

It consumes step 3's labels via `load_gpt_labels_single` / `load_gpt_labels_all`, which read `cluster_id`, `short_label`, `long_label`, `keywords` and `summary` from `raw_citation_network_data.cluster_labels_{level}_{ts}` (falling back to the legacy `taxonomy_labelling` dataset for older runs). This is a soft dependency — missing labels fall back to `Cluster {id}` placeholders — but it is not only cosmetic: the hard-negative pass compares label tokens between in-scope and candidate communities, so unlabelled clusters weaken the scope classification itself, not just the display.

Writes everything it computes to BigQuery (`raw_citation_network_data`, suffix `_{ts}`): `paper_scope`, `journal_summary`, `scope_journal_communities`, `scope_journal_drift_yearly`, `scope_example_papers`, `scope_communities`, `scope_community_edges`, `scope_cluster_profiles`, `scope_cluster_keywords` and `scope_run_config` (see the README table for columns). The LLM verdicts and reasons that used to live only in the local caches are in `scope_journal_communities` (borderline) and `paper_scope` (paper LLM). Set `PAPER_SCOPE_TO_BQ=0` to suppress the writes.

The six HTML files — `scope_dashboard`, `drift_dashboard`, `clusters`, `network_maps`, `paper_examples` and the `combined_dashboard` wrapper — are only built with `SCOPE_HTML_ENABLED=1` (`main.py --html`). The HTML keeps its old caps (top 100 communities, 50/100/200 cluster profiles, top 30 keywords); the BigQuery tables are uncapped.

> **Note:** the journal tables only cover journals passed in `JOURNALS` / `JOURNALS_FILE`. `main.py` defaults to eight titles.

### 5. Clean data push — `src/clean_data_push.py`

Mandatory final paper step. Generates the stakeholder tables in `leiden_output` from the raw tables and validates their columns. It replaces nothing: a run already present in a clean table is left untouched, and only missing tables are appended to.

### 6. GT network map — `scripts/build_gt_network_map.py`

Optional validation step behind `--gt` (with `--html`). Overlays a manually labelled ground-truth spreadsheet (`manual_scope_check_truth.ods`, read from OneDrive) onto the community map so scope calls can be checked against human judgement. Writes `output/gt_network_map.html`.

---

## Dataset layout

`leiden_output` is the only clean output dataset. Its three stable stakeholder tables (`papers`, `communities`, `journals`, keyed by `run_timestamp`) are generated from the raw tables only by `src/clean_data_push.py`, which runs as the mandatory final paper step in `main.py` (no skip flag), replaces nothing (existing clean rows for a run are left untouched), and validates the `leiden_output` columns after writing — a mismatch fails the run. `main.py` produces no PDFs; with no flags it defaults to a new network export, then Leiden, taxonomy, scope to BigQuery, and the clean data push.

Everything else is working/raw data in the raw datasets: network, classification, taxonomy labels (`cluster_labels_*`, `cluster_taxonomy_labels_*`, `cluster_l2_topics_*`), scope tables, and opportunity tables all live in `raw_citation_network_data` (paper/opportunities) or `raw_citation_network_data_person` (person). Readers fall back to the legacy `taxonomy_labelling` dataset for runs published before labels moved into raw. The code change does not migrate existing BigQuery tables.

---

## Typical invocations

```powershell
# Rebuild outputs from an existing export and clustering
python main.py -t 20260818_090851 --skip-leiden

# Re-cluster an existing export, then rebuild everything
python main.py -t 20260818_090851

# Brand new network for a wider baseline, then the full pipeline
python main.py --export --start-year 2020 --end-year 2026 --network-mode full

# Dashboard only (the step that writes paper_scope)
python main.py -t 20260818_090851 --skip-leiden --skip-taxonomy

# Author citation network, then Leiden, then stop
python main.py --network-entity person --export --start-year 2023 --end-year 2026

# Global author citation network: no journal filter, then Leiden
python main.py --network-entity person --export --network-mode global --start-year 2020 --end-year 2026

# Global author network, 2024-2026, first and last authors only
python main.py --network-entity person --export --network-mode global --first-last-only --start-year 2024 --end-year 2026

# One citation step around four authors, every paper of theirs, every author.
python main.py --network-entity person --export --person-seed-all-years --end-year 2026 --person-seed-author-ids "34360390519,1374390108942,34360385232,94489924562" --person-citation-hops 1

# One citation step around authors affiliated in Belgium, Spain, and Italy,
# 2023-2026. First and last authors only. A sole author counts as both.
python main.py --network-entity person --export --first-last-only --start-year 2023 --end-year 2026 --person-seed-countries "BEL,ESP,ITA" --person-citation-hops 1

# Re-cluster an existing person export
python main.py --network-entity person -t 20261016_120000
```

---

## Risks and notes

- **Steps fail closed.** `run_step` raises `SystemExit` on any non-zero exit code, so a failure aborts the remaining steps rather than producing partial output silently.
- **Two steps cost real money.** Taxonomy naming and the dashboard both call OpenAI per cluster or per paper batch. Taxonomy has no resume, so a re-run pays for every cluster again.
- **The clean data push is mandatory.** Skipping the dashboard still pushes papers/communities (scope columns null, journals left unchanged), and a `leiden_output` column mismatch fails the run at the final step.
- **`subprocess_leiden.py` has a hardcoded `DATA_TIMESTAMP` fallback.** Running it directly without `RUN_TIMESTAMP` set will silently cluster whatever run that constant points at.
- **`java -Xmx350g`** means step 2 is only viable on the large-memory host.
- **A person Leiden run loads every author-author edge into memory.** One paper citation becomes a pair for every citing author and cited author. Leiden logs the author and edge counts before the jar starts. The person block uses macro resolution `2e-6` and a macro minimum of 5,000.

---

## Person network

`--network-entity person` on `main.py` runs [src/person_network_export.py](../src/person_network_export.py), then Leiden, then taxonomy naming in deterministic mode (`TAXONOMY_NAMING_MODE=deterministic`, set by `run_person`). Deterministic naming reuses the person branch of `src/taxonomy_naming.py`: each author community is described by the distinct papers of its authors (`author_papers_person_{ts}`), the top Frontiers-taxonomy L1 topics of the sampled papers become the core/bleed labels, and no OpenAI call is made. Outputs land in the person raw dataset — `raw_citation_network_data_person.cluster_labels_{level}_{ts}`, `cluster_taxonomy_labels_{level}_{ts}`, `cluster_l2_topics_{level}_{ts}` — plus scope community profiles at `raw_citation_network_data_person.scope_community_profiles_person_{ts}` (one row per community and level: authors, papers, journals, year range, label). There is no separate run-folder copy dataset. `--skip-taxonomy` restores the old Leiden-only person run. Every person run then runs disambiguation (`src/author_identity.py --all --timestamp {ts}`; skip with `--skip-disambiguation`), which groups same-name AuthorIds into people, prints the merged groups, and writes them to `raw_citation_network_data_person.author_disambiguation_person_{ts}` (one row per merged AuthorId: `run_timestamp`, `group_id`, `name`, `author_id`, `n_papers`, years, `orcid`, `n_coauthors`, `group_size`, `merge_reasons`). The dashboard, clean data push, and opportunities steps stay on the paper branch and are not called.

Nodes are AIRAK authors (`Author.AuthorId`). Papers are not nodes. An edge exists when a paper by author A cites a paper by author B. Both papers have to be published in `START_YEAR`–`END_YEAR`.

| `NETWORK_MODE` | Who gets in |
|---|---|
| `journal_window` | Both papers are also in `JOURNAL_IDS`. Selected when `--network-mode full` is passed. |
| `global` | No journal filter. Every citation whose two papers fall in the year window. This is the default when `--network-mode` is omitted. |
| `seed` | An induced citation neighbourhood around papers by `PERSON_SEED_AUTHOR_IDS`, expanded by `PERSON_CITATION_HOPS`. `main.py` selects this mode when `--person-seed-author-ids` is passed. `--person-seed-all-years` keeps every paper by those authors and does not apply the year window to the hops. |
| `country` | Same hop expansion, starting from papers whose `PublicationAuthor.OrganizationId` is in a country listed by `--person-seed-countries` (ISO alpha-3, for example `BEL,USA,ESP,ITA`). Each hop adds papers cited by the current set and papers that cite it. |

Authors who are not on one of those citing or cited papers are left out. Paper modes `ego` and `full` are not person networks.

The edge weight is the paper export's temporal decay, `exp(-(end_year - cited_paper_year) / TEMPORAL_DECAY_TAU)`, tau 5, floored at 0.01. That decay is multiplied by the citing author's role weight and the cited author's role weight, then summed over citations. The same weight is stored in both directions. Pairs where both ends are the same `AuthorId` are dropped.

| Role | Weight |
|---|---|
| Sole author | 1 |
| First author (`IsFirstAuthor`, or `AuthorSequenceNumber = 1`) | 1 |
| Last author (`IsLastAuthor`, or the highest `AuthorSequenceNumber` on that paper) | 1 |
| Middle author | 0.25 |

`PublicationAuthor` has `AuthorSequenceNumber`, `IsFirstAuthor`, and `IsLastAuthor`. Those are the order columns. There is no guessed position.

Writes go only to `ocean-tech-adv-analytics-c-tfs.raw_citation_network_data_person`. Every table ends in `_person_{timestamp}`.

| Table | Grain | Columns |
|---|---|---|
| `pubs_raw_person_{ts}` | author | `int_id`, `core_pub` |
| `pub_metadata_raw_person_{ts}` | author | `int_id`, `author_id`, `name` |
| `cit_links_raw_person_{ts}` | author pair | `int_id1`, `int_id2`, `weight` |
| `classification_raw_person_{ts}` | author | `int_id`, `micro`, `meso`, `macro` |
| `run_metadata_person_{ts}` | run | config, including `network_entity = person` |
| `author_papers_person_{ts}` | author on a paper | `publication_id`, `author_id`, `int_id`, `role_weight` |

`author_papers_person_{ts}` records which papers produced the edges. It does not assign a cluster to a paper. Join `pub_metadata_raw_person_{ts}.author_id` to `classification_raw_person_{ts}` on `int_id` to see which macro, meso, and micro an author landed in.

`largest_component_only` is false for `seed` and `country` runs, so a separate component around the requested authors is kept. Other person runs keep the largest component only.

Disclaimer: This page was created with AI assistance.

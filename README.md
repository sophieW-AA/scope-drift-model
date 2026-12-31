# Scope Drift Model

Detect scope drift in Frontiers journals from AIRAK citation networks: CWTS clustering, taxonomy labels, HTML dashboards, and a PDF report.

## Project structure

```
scope-drift-model/
├── main.py                      # Pipeline orchestrator (preferred entrypoint)
├── run_pipeline.ipynb           # Same steps, notebook form (optional)
├── src/
│   ├── cwts_export.py           # Fetch network, write CWTS files, upload to BigQuery
│   ├── taxonomy_naming.py       # Map clusters -> taxonomy labels (macro_labels.csv)
│   ├── build_unified_dashboard.py
│   ├── build_scope_drift_report_pdf.py
│   ├── subprocess_leiden.py     # CWTS Java clustering -> classification_raw_*
│   └── opportunities/           # Market-first journal-opportunity pipeline
├── scripts/
│   └── build_gt_network_map.py  # Optional ground-truth overlay map
├── output/                      # HTML dashboards + PDF
├── cwts_output/                 # Optional caches / legacy artefacts (not required by taxonomy)
├── .env                         # Secrets (e.g. OPENAI_API_KEY) — not committed
└── requirements.txt
```

## Quick start

```powershell
pip install -r requirements.txt

# GCP auth (ADC or service account)
$env:GOOGLE_APPLICATION_CREDENTIALS = "C:\path\to\creds.json"

# Default: new network, then Leiden, taxonomy, scope to BigQuery,
# and the clean data push to leiden_output
python main.py --start-year 2023 --end-year 2026

# Reuse an existing BigQuery run (skips cwts_export)
python main.py --timestamp 20260721_122750
```

`main.py` loads `.env` from the repo root (e.g. `OPENAI_API_KEY` for borderline / paper LLM / taxonomy).

## How to run (`main.py`)

Default path (no flags) builds a **new network**, then runs Leiden, taxonomy naming, scope to BigQuery, opportunities, and the clean data push last. Pass a timestamp to reuse an existing export instead; add `--export` with `-t` to force a new network under that run id.

| Mode | Command |
|------|---------|
| Default full run (new network) | `python main.py --start-year 2023 --end-year 2026` |
| Reuse export + existing clusters | `python main.py -t 20260721_122750 --skip-leiden` |
| Re-cluster existing export + pipeline | `python main.py --timestamp 20260721_122750` |
| + GT overlay map | `python main.py -t 20260721_122750 --skip-leiden --gt --html` |
| Export with fixed timestamp | `python main.py --export -t 20260828_120000 --start-year 2023 --end-year 2026` |
| Skip some steps | `python main.py -t 20260721_122750 --skip-leiden --skip-taxonomy` |
| Person run (export + disambiguation) | `python main.py --network-entity person` |
| Paper + person at the same time | `python main.py --network-entity both` |

`--network-entity both` launches the paper and person pipelines concurrently as two child processes under one shared run id. With no `-t`, both branches export their networks; paper writes to `raw_citation_network_data` and `leiden_output`, person to `raw_citation_network_data_person` (including author disambiguation). A failure in either branch fails the combined run.

```text
[export]  ->  [leiden]  ->  taxonomy_naming  ->  build_unified_dashboard  ->  opportunities  ->  [--gt]  ->  clean_data_push (last)
```

- **export** (default when no `-t`): runs `src/cwts_export.py` (network + weights → BigQuery).
- **Leiden** (default): runs `src/subprocess_leiden.py` → `classification_raw_{timestamp}`. Skip with `--skip-leiden`.
- **taxonomy**: `src/taxonomy_naming.py` uploads cluster labels to the raw dataset (`raw_citation_network_data`).
- **dashboard**: `src/build_unified_dashboard.py` (scope / drift / network maps; LLM borderline, hard-negatives, paper demotion on by default). Also writes `journal_summary_{timestamp}` next to `paper_scope_{timestamp}` in `raw_citation_network_data`. Scope data goes to BigQuery whether or not `--html` is set.
- **opportunities** (default, skip with `--skip-opportunities`): after scope, `src/opportunities/run.py --run {timestamp}` runs the final OpenAlex + Leiden opportunity slate for this run, writing back into the raw dataset plus the local Excel/JSON.
- **clean data push** (mandatory, last): `src/clean_data_push.py` generates the stakeholder tables `leiden_output.papers`, `communities`, and `journals` from the raw tables. It replaces nothing — existing clean rows for a run are left untouched — and it validates the clean columns after writing. There is no skip flag; a paper run is not finished until this succeeds.
- **`--gt`**: optional `scripts/build_gt_network_map.py` (needs local truth ODS, and `--html`).

No PDFs are produced by `main.py`. Useful flags: `--cluster-level {micro,meso,macro}`, `--journals "..."`, `--skip-leiden`, `--skip-taxonomy`, `--skip-dashboard`. See `python main.py --help`.

### Run the whole pipeline

```bash
export PYTHONWARNINGS=ignore PROJECT=ocean-tech-adv-analytics-c-tfs REGION=europe-west2
gcloud workflows execute scope-drift-run --project=$PROJECT --location=$REGION
```

This starts Cloud Workflow `scope-drift-run` in `europe-west2`. The workflow runs the copy of this repo on GitHub `main`, on Cloud Batch. Push this tree before starting it, or the job still uses the previous Leiden download.

The Batch task needs the whole `n2-highmem-48`: 48 vCPU and about 360 GB (`memoryMib` 360000), a boot disk of about 200 GB, and `JAVA_XMX=320g`. A task left at 2 vCPU and 2 GB is killed when the jar starts.

### One-year global test

Same command, one publication year, global market, no journal list. Add `--data` so the workflow does not use the default multi-year window.

```bash
export PYTHONWARNINGS=ignore PROJECT=ocean-tech-adv-analytics-c-tfs REGION=europe-west2
gcloud workflows execute scope-drift-run --project=$PROJECT --location=$REGION \
  --data='{"network_mode":"global","start_year":"2025","end_year":"2025"}'
```

Change both years together. The export builds `pubs_raw`, `cit_links_raw`, and `pub_metadata_raw` in BigQuery. Leiden then exports the two numeric tables to Cloud Storage, copies them onto the machine for the jar, and loads `classification.txt` back. The default bucket is `gs://ocean-tech-adv-analytics-c-tfs-leiden-export` (EU). Set `LEIDEN_EXPORT_BUCKET` to use another EU bucket. The account running the job needs permission to write there.

### Partial / manual steps

If you prefer running pieces yourself:

1. **Data gather** (`cwts_export` — network + weights → BigQuery only):

   ```powershell
   $env:START_YEAR="2023"; $env:END_YEAR="2026"; $env:NETWORK_MODE="full"
   $env:RUN_TIMESTAMP="20260828_120000"
   python src/cwts_export.py
   ```

2. **Clusters** — `python main.py -t 20260828_120000 --skip-taxonomy --skip-dashboard` (or reuse an existing `classification_raw_{timestamp}` with `--skip-leiden`).

3. **Labels + dashboards** off that timestamp:

   ```powershell
   python main.py --timestamp 20260828_120000 --skip-leiden
   ```

## Journal opportunities

The opportunity mapper is downstream of the citation-network pipeline. Its
supported default combines all-publisher OpenAlex market sizing with Leiden
scope validation and Frontiers portfolio routing:

```powershell
# Discover the latest complete scope-drift run and create the readable Excel
python src/opportunities/run.py

# Or pin the Leiden run
python src/opportunities/run.py --run 20260827_081311
```

Opportunity artifacts are deliberately outside the repository:

```text
C:\Users\sophie.wilson\Documents\scope_drift_outputs\opportunities\
├── output\   # final JSON, manifest, readable Excel
└── logs\     # timestamped run logs
```

Set `OPPORTUNITIES_OUTPUT_ROOT` to override that directory. See
`src/opportunities/README.md` for the method, thresholds, output columns, legacy
phases and re-export commands.

## Outputs

### Local (`output/`)

| File | Description |
|------|-------------|
| `combined_dashboard.html` | Combined views |
| `scope_dashboard.html` | Scope / OOS / borderline |
| `drift_dashboard.html` | Drift trends |
| `network_maps.html` | Community maps + year slider |
| `gt_network_map.html` | Ground-truth overlay (with `--gt`) |

### BigQuery uploads

Project: `ocean-tech-adv-analytics-c-tfs` (EU).

#### From `cwts_export` (`--export`)

Uploads to dataset `raw_citation_network_data` (no lasting local network data files):

| BigQuery table | When |
|----------------|------|
| `raw_citation_network_data.pubs_raw_{timestamp}` | Always on export |
| `raw_citation_network_data.pub_metadata_raw_{timestamp}` | Always on export |
| `raw_citation_network_data.cit_links_raw_{timestamp}` | Always on export |
| `raw_citation_network_data.run_metadata_{timestamp}` | Always on export (run config row) |

Logs only: `C:\Users\sophie.wilson\Documents\scope_drift_outputs\logs\cwts_export*.log`.

#### From `subprocess_leiden`

Reads `pubs_raw_*` + `cit_links_raw_*`, runs the CWTS Java classifier, uploads:

| BigQuery table |
|----------------|
| `raw_citation_network_data.classification_raw_{timestamp}` |

Dashboards / taxonomy expect this table (or an older run’s equivalent) before labelling.

#### From `taxonomy_naming`

Reads `classification_raw_*` + `pub_metadata_raw_*`, then uploads labels to the raw dataset `raw_citation_network_data` (per level: macro / meso / micro). No local CSV outputs.

| BigQuery table |
|----------------|
| `raw_citation_network_data.cluster_labels_{level}_{timestamp}` |
| `raw_citation_network_data.cluster_taxonomy_labels_{level}_{timestamp}` |

Dashboards load labels from these BigQuery tables.

`taxonomy_naming` also writes `raw_citation_network_data.cluster_l2_topics_{level}_{timestamp}` (top L2 topics and the L1 rollup name). The clean data push uses that for community names.

**Dataset layout:** `leiden_output` is the only clean output dataset — its three tables are written only by `clean_data_push.py`. Everything else (network, classification, taxonomy labels, scope tables, opportunity tables) lives in the raw datasets: `raw_citation_network_data` (paper + opportunities) and `raw_citation_network_data_person` (person). Readers fall back to the legacy `taxonomy_labelling` dataset for runs published before labels moved into raw; existing BigQuery tables are not migrated by the code change.

#### From the dashboard

Writes into `raw_citation_network_data`, every table suffixed `_{timestamp}`. HTML is off by default (`--html` to build it); these tables are always written.

| BigQuery table | Grain | What it holds |
|----------------|-------|----------------|
| `paper_scope` | journal paper | `scope_code`, `is_oos`, `is_borderline`, `is_primary_community`, `pub_year`, `community_id`; `override_source` / `override_reason` (hard-negative pattern or paper-LLM reason); `paper_llm_verdict` / `paper_llm_reason` for every scored title; `layout_x` / `layout_y` map position |
| `journal_summary` | journal | OOS counts and %, `oos_by_year` (JSON), primary / borderline / in-scope community ids, borderline LLM model, prompt version, cache flag, candidate ids, paper-LLM counts, primary shift vs 2020, latest-year drift (`drift_jsd`, `drift_rank`, …) |
| `scope_journal_communities` | journal × community | papers and share, rank, `community_role` (primary / borderline / out_of_scope), `sent_to_borderline_llm`, `borderline_verdict`, `borderline_reason`, OOS / hard-negative / demoted counts |
| `scope_journal_drift_yearly` | journal × year | `jsd` vs baseline years, `new_community_pct`, `entropy_delta`, `articles` |
| `scope_example_papers` | sampled paper | in-scope and OOS example titles per journal with the flags behind each pick |
| `scope_communities` | community (`CLUSTER_LEVEL`) | label, keywords, total size, Frontiers share, dominant journal, top journals (JSON), map centre |
| `scope_community_edges` | community pair | citation `total_weight` and `n_links` between communities (map edges) |
| `scope_cluster_profiles` | cluster at macro / meso / micro | size, dominant journal, journal share and papers by year (JSON), keywords, example papers, parent cluster |
| `scope_cluster_keywords` | level × keyword | paper-weighted keyword distribution |
| `scope_run_config` | one row | scoring settings, models, hard-negative config, network totals, `run_metadata` |

#### Clean data push (`src/clean_data_push.py`)

Generates three stable stakeholder tables in `leiden_output` from the raw tables. The network tables stay in `raw_citation_network_data`. `run_timestamp` is a column, so a run is one filter rather than a new table name. It replaces nothing: if a run already has rows in a clean table, that table is left untouched for the run; only missing tables are appended to.

| Table | Grain | What it holds |
|-------|-------|----------------|
| `leiden_output.papers` | one row per paper | `int_id`, `pub_id`, `title`, `journal`, `is_frontiers`, `pub_year`, `macro_id`, `meso_id`, `micro_id`. Scope columns are filled only for journals the dashboard scored. |
| `leiden_output.communities` | one row per community per level | `level` (`macro` / `meso` / `micro`), `community_id`, `name` (`unit_name`, else `short_label`), `n_papers`, `parent_name`, `topics`, `taxonomy_key` |
| `leiden_output.journals` | one row per scored journal | `n_articles`, `n_out_of_scope`, `out_of_scope_pct`, `primary_communities`, `borderline_communities` (semicolon-separated names), `oos_by_year` (JSON), plus borderline / hard-negative / paper-LLM counts |

`papers.scope` is `in_scope`, `borderline`, or `out_of_scope`. `papers.scope_reason` is `primary`, `borderline_community`, `hard_negative`, `paper_llm`, or `outside_primary`. `papers.scope_level` is the dashboard cluster level. Those three columns are null for papers the dashboard did not score.

Network inputs are read from `raw_citation_network_data`: `classification_raw_{timestamp}`, `pub_metadata_raw_{timestamp}`, `paper_scope_{timestamp}`, and `journal_summary_{timestamp}`. `journals` is filled only when `journal_summary_{timestamp}` is in that dataset. A missing label level is skipped; `papers` and `communities` still publish when `--skip-dashboard` is set.

Push stakeholder data for a finished run without re-clustering:

```powershell
python src/clean_data_push.py --timestamp 20260721_122750
```

## Key environment variables

| Variable | Default | Description |
|----------|---------|-------------|
| `RUN_TIMESTAMP` | — | BigQuery run id (or pass `-t`) |
| `CLUSTER_LEVEL` | `macro` | Cluster level for dashboards |
| `JOURNALS` | (8 test journals in `main.py`) | Comma-separated journal names |
| `START_YEAR` / `END_YEAR` | current year − 5 / current year | Export year window (rolling 5-year gap from `main.py`; the export scripts keep their own fallbacks when run standalone) |
| `NETWORK_MODE` | `global` | `ego` / `full` / `global` (`main.py` default is `global`: no journal filter) |
| `LEIDEN_EXPORT_BUCKET` | `{BQ_PROJECT}-leiden-export` | EU bucket Leiden uses to stage `pubs` and `cit_links` for the jar |
| `JAVA_XMX` | machine memory minus 16 GB on Linux | Java heap for the Leiden jar, for example `320g` on `n2-highmem-48` |
| `PRIMARY_COVERAGE` | `0.8` | Share of papers defining primary clusters |
| `SCOPE_LLM_BORDERLINE_ENABLED` | `1` | LLM borderline communities |
| `SCOPE_HARD_NEGATIVES_ENABLED` | `1` | Title hard-negative OOS rules |
| `SCOPE_PAPER_LLM_ENABLED` | `1` | Paper-level demotion in risky primaries |
| `OPENAI_API_KEY` | — | Taxonomy + scope LLM steps |
| `GOOGLE_APPLICATION_CREDENTIALS` | — | GCP auth if not using ADC |

## Run on a VM (long export)

```bash
nohup env START_YEAR=2020 END_YEAR=2026 NETWORK_MODE=full ENABLE_BC_EDGES=false \
  python src/cwts_export.py > cwts_output.log 2>&1 &

# Still running?
ps aux | grep cwts_export.py

# Live stdout
tail -f cwts_output.log

# Structured step log
tail -f /c/Users/sophie.wilson/Documents/scope_drift_outputs/logs/cwts_export*.log
```

Then on the same timestamp:

```bash
python main.py --timestamp <that_RUN_TIMESTAMP>
```

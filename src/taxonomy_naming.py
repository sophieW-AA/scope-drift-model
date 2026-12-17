"""
taxonomy_naming.py
==================
Maps CWTS publication clusters to academic taxonomy using BigQuery taxonomy tables
and GPT-4o for structured judgment.

Pipeline:
1. Load CWTS clusters from BigQuery (classification + pub_metadata)
2. Load L0/L1/L2 taxonomy hierarchy from BigQuery
3. Pull taxonomy scores for publications
4. Build community profiles and filter in-scope L2 topics
5. Aggregate L2 → L1 → L1-cluster → L0
6. Build candidate hierarchy per cluster
7. LLM assigns each cluster to core/bleed taxonomy categories
8. Output: cluster → taxonomy mapping

Usage:
    python taxonomy_naming.py <timestamp>

    Or import and call (same timestamp as classification_raw_{timestamp}):
        import taxonomy_naming
        taxonomy_naming.main(timestamp)  # labels micro, meso, and macro

    CLI also reads env RUN_TIMESTAMP (same as cwts_export / dashboards).

Output:
    BigQuery ocean-tech-adv-analytics-c-tfs.taxonomy_labelling.cluster_labels_{level}_{timestamp}
        one row per cluster; cluster_id = classification_raw_{timestamp}.{level}
    BigQuery ocean-tech-adv-analytics-c-tfs.taxonomy_labelling.cluster_taxonomy_labels_{level}_{timestamp}
    Log: C:\\Users\\sophie.wilson\\Documents\\scope_drift_outputs\\logs\\taxonomy_naming_{timestamp}.log
"""

import json
import logging
import os
import sys
import time
from datetime import date
from hashlib import sha256
from pathlib import Path
from textwrap import dedent

import pandas as pd
from google.cloud import bigquery
try:
    from openai import AuthenticationError, OpenAI
except ModuleNotFoundError:  # deterministic mode never calls the LLM
    AuthenticationError = Exception
    OpenAI = None
import pandas_gbq

# Load .env file if present. override=True so a stale key in the parent shell
# or a long-lived notebook kernel cannot shadow the current .env value.
# Optional: main.py loads .env itself before running this as a step, and
# deterministic mode needs no keys.
try:
    from dotenv import load_dotenv

    load_dotenv(override=True)
except ModuleNotFoundError:
    pass


# ══════════════════════════════════════════════════════════════════════════════
# CONFIGURATION
# ══════════════════════════════════════════════════════════════════════════════
LOG_DIR = Path(
    r"C:\Users\sophie.wilson\Documents\scope_drift_outputs\logs\taxonomy_naming"
)
log = logging.getLogger(__name__)


def setup_logging(run_timestamp: str) -> Path:
    """Log to console and scope_drift_outputs/logs/taxonomy_naming_{timestamp}.log."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / f"taxonomy_naming_{run_timestamp}.log"

    # Windows consoles / redirected pipes default to cp1252, which cannot encode
    # the arrows and box characters used in log messages.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(logging.INFO)
    fmt = logging.Formatter(
        "%(asctime)s %(levelname)-8s %(message)s",
        datefmt="%H:%M:%S",
    )
    fh = logging.FileHandler(log_path, mode="w", encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root.addHandler(fh)
    root.addHandler(sh)
    return log_path


# BigQuery projects
PROJECT_BILL = "ocean-tech-adv-analytics-c-esf"
PROJECT_DATA = "ocean-tech-adv-analytics-c-esf"
BQ_SRC_PROJECT = "ocean-tech-adv-analytics-c-tfs"
BQ_SRC_DATASET = "raw_citation_network_data"

# Frontiers taxonomy v6. article_taxonomy_scores_current is scorer_version 6.
# The *_current cluster views keep the open version (valid_to_version IS NULL).
# Labelling uses the CORE_TOPIC spine. The other axes (method, application,
# translational stage, demographic cohort) are facets, not launch topics.
TAXONOMY_DATASET = f"{PROJECT_DATA}.fw_taxonomy"
TBL_SCORES = f"{TAXONOMY_DATASET}.article_taxonomy_scores_current"
TBL_TAXONOMY = f"{TAXONOMY_DATASET}.flat_taxonomy"
TBL_PUB = "ocean-breeze-tier-1.airak.Publication"
TBL_L2_CLUS = f"{TAXONOMY_DATASET}.l2_cluster_assignments_current"
TBL_L1_CLUS = f"{TAXONOMY_DATASET}.l1_cluster_assignments_current"
TOPIC_AXIS = "CORE_TOPIC"

# CWTS tables (constructed from timestamp / RUN_TIMESTAMP)
TBL_CLASSIF = None  # Set in main()
TBL_PUB_META = None  # Set in main()
TBL_AUTHOR_PAPERS = None  # Set in main() for a person network
PERSON_NETWORK = False
RUN_TIMESTAMP = os.environ.get("RUN_TIMESTAMP", "")

# Taxonomy labels land in a dedicated dataset; cluster_id joins
# classification_raw_{ts}.{macro|meso|micro} from the scope-drift run.
BQ_DEST_PROJECT = "ocean-tech-adv-analytics-c-tfs"
BQ_LABEL_DATASET = "taxonomy_labelling"
BQ_LOCATION = "EU"
pandas_gbq.context.location = BQ_LOCATION

# Cluster levels to label in one run (classification_raw has micro, meso, macro).
# Override with TAXONOMY_LEVELS=meso,macro to skip a level.
CLUSTER_LEVELS = ("micro", "meso", "macro")
CLUSTER_LEVEL = "macro"  # current level while a run is in progress


def _levels_for_run() -> tuple[str, ...]:
    raw = (os.environ.get("TAXONOMY_LEVELS") or "").strip()
    if not raw:
        return CLUSTER_LEVELS
    levels = tuple(part.strip() for part in raw.split(",") if part.strip())
    unknown = [level for level in levels if level not in CLUSTER_LEVELS]
    if unknown:
        raise ValueError(
            f"Unknown TAXONOMY_LEVELS {unknown!r}; expected subset of {CLUSTER_LEVELS}"
        )
    if not levels:
        raise ValueError("TAXONOMY_LEVELS is empty")
    return levels

# Per-cluster sample for the taxonomy join, applied inside BigQuery so it bounds
# the join rather than local memory. The sample scales with the cluster: a flat
# cap gave a 208k-paper meso community the same 300 papers of evidence as a 2k
# one, so the largest units — the ones proposed as journals — were named from the
# thinnest sample. The floor still applies to small clusters, where a fraction
# would leave too few papers to rank topics at all.
SAMPLE_MIN_PER_CLUSTER = 300
SAMPLE_MAX_PER_CLUSTER = 5_000
SAMPLE_FRACTION = 0.02

# Scope thresholds
SCOPE_ABS_FLOORS = {"micro": 2, "small": 3, "medium": 5, "large": 10, "mega": 15}
SCOPE_PCT_FLOOR = 0.005

# L1 depth thresholds
L1_DEPTH_FULL = 0.35
L1_DEPTH_PARTIAL = 0.10
L1_ARTICLE_SHARE_FLOOR = 0.010

# Below this lead, a broad L0 field is offered alongside the L1s. The model
# uses the L0 only when the L1s do not describe the community. Fields under
# L0_SHARE_FLOOR are left out, so a retry cannot fall back to a tiny field.
L1_LEAD_MARGIN = 0.01
L0_SHARE_FLOOR = 0.10

# L2 topics kept per community. The v6 CORE_TOPIC spine has ~47.8k L2 terms
# under 2,272 L1 terms, so the L1 name alone is reused across many clusters
# ("Cardiology" lands on many separate micro clusters). L2 is the level at
# which a topic is specific enough to launch against, so it is retained rather
# than aggregated away.
TOP_L2_TOPICS = 8

# LLM settings
LLM_MODEL = "gpt-4o"
LLM_TEMP = 0.0
MAX_CORE = 4
MAX_BLEED = 5

# Naming mode: "llm" (GPT names each cluster, the paper-run default) or
# "deterministic" (no LLM: the top Frontiers-taxonomy L1 topics of a cluster's
# sampled papers become its core/bleed labels). Person runs use deterministic
# mode — main.py sets TAXONOMY_NAMING_MODE for them — so an author-network run
# is reproducible without OpenAI spend.
NAMING_MODE = os.environ.get("TAXONOMY_NAMING_MODE", "llm").strip().lower()

RUN_DATE = date.today().isoformat()

# ══════════════════════════════════════════════════════════════════════════════
# GLOBAL STATE (populated by load functions)
# ══════════════════════════════════════════════════════════════════════════════
bq = None
oai = None

df_l2_map = None
l1_vocab = {}
l1c_members = {}
l1c_meta = {}
l1_to_clusters = {}
l0_members = {}
l0_name_to_taxref = {}
l2c_members = {}
l2c_meta = {}
l2_to_clusters = {}

# Set in main() when classification_raw has assignment_method. Naming stays
# on Leiden rows so taxonomy-assigned papers do not move cluster names.
LEIDEN_ONLY_SQL = ""

community_names = {}
profiles = {}
df_scope = None
df_l2_raw = None
df_l1_sig = None
df_clusters_agg = None
df_l0_agg = None
briefs = {}


# ══════════════════════════════════════════════════════════════════════════════
# 1. INITIALIZE CLIENTS
# ══════════════════════════════════════════════════════════════════════════════
def init_clients():
    """Initialize BigQuery and (unless deterministic) OpenAI clients."""
    global bq, oai
    log.info("Initializing clients...")
    bq = bigquery.Client(project=PROJECT_BILL)
    if NAMING_MODE == "deterministic":
        oai = None
        log.info("Deterministic naming mode: no OpenAI client. Run date: %s", RUN_DATE)
        return
    if OpenAI is None:
        raise RuntimeError("The openai package is required for LLM naming mode")
    api_key = os.environ.get("OPENAI_API_KEY") or os.environ.get("GPT4_OPENAI_KEY")
    if not api_key:
        raise RuntimeError("Set OPENAI_API_KEY environment variable")
    oai = OpenAI(api_key=api_key)
    log.info("Clients ready. Run date: %s", RUN_DATE)


# ══════════════════════════════════════════════════════════════════════════════
# 2. LOAD CWTS COMMUNITIES
# ══════════════════════════════════════════════════════════════════════════════
def _check_level(level: str) -> str:
    """Guard the level name: it is interpolated into SQL as a column identifier."""
    if level not in CLUSTER_LEVELS:
        raise ValueError(f"Unknown cluster level {level!r}; expected {CLUSTER_LEVELS}")
    return level


def _sample_cap_sql() -> str:
    """Per-cluster sample size, as SQL evaluated against `ranked.n_cluster`."""
    if not SAMPLE_FRACTION:
        return str(int(SAMPLE_MAX_PER_CLUSTER))
    return (
        f"GREATEST({int(SAMPLE_MIN_PER_CLUSTER)}, "
        f"LEAST({int(SAMPLE_MAX_PER_CLUSTER)}, "
        f"CAST(CEIL(n_cluster * {float(SAMPLE_FRACTION)}) AS INT64)))"
    )


def _ranked_cte(level: str) -> str:
    """Rank every paper within its cluster by a stable hash, so the sample below
    is reproducible across runs without ordering the whole table.

    A person network clusters authors. Each community is described by the
    distinct publications of its authors, from author_papers_person_{ts}.
    """
    _check_level(level)
    if PERSON_NETWORK:
        return f"""
    papers AS (
        SELECT DISTINCT
            CAST(c.{level} AS INT64) AS community_id,
            CAST(ap.publication_id AS INT64) AS pub_id
        FROM `{TBL_CLASSIF}` c
        JOIN `{TBL_AUTHOR_PAPERS}` ap ON c.int_id = ap.int_id
        WHERE c.{level} IS NOT NULL
          AND ap.publication_id IS NOT NULL
    ),
    ranked AS (
        SELECT
            community_id,
            pub_id,
            ROW_NUMBER() OVER (
                PARTITION BY community_id
                ORDER BY FARM_FINGERPRINT(CAST(pub_id AS STRING))
            ) AS rn,
            COUNT(*) OVER (PARTITION BY community_id) AS n_cluster
        FROM papers
    )"""
    return f"""
    ranked AS (
        SELECT
            CAST(c.{level} AS INT64) AS community_id,
            CAST(m.pub_id AS INT64) AS pub_id,
            ROW_NUMBER() OVER (
                PARTITION BY c.{level}
                ORDER BY FARM_FINGERPRINT(CAST(m.pub_id AS STRING))
            ) AS rn,
            COUNT(*) OVER (PARTITION BY c.{level}) AS n_cluster
        FROM `{TBL_CLASSIF}` c
        JOIN `{TBL_PUB_META}` m ON c.int_id = m.int_id
        WHERE c.{level} IS NOT NULL
        {LEIDEN_ONLY_SQL}
    )"""


def _sampled_cte(level: str) -> str:
    """`ranked`, plus the capped per-cluster sample the taxonomy joins run against."""
    return f"""{_ranked_cte(level)},
    sampled AS (
        SELECT community_id, pub_id FROM ranked WHERE rn <= {_sample_cap_sql()}
    )"""


def load_level_communities(level: str) -> dict:
    """Cluster ids and paper counts for one CWTS level.

    n_articles_total is the real cluster size; n_sampled is how many of those
    papers the taxonomy and publication-year joins actually see.
    """
    global community_names, CLUSTER_LEVEL

    CLUSTER_LEVEL = _check_level(level)
    log.info("Loading %s cluster sizes from BigQuery...", level)

    n_sampled = f"COUNTIF(rn <= {_sample_cap_sql()})"
    df = bq.query(
        f"""
        WITH {_ranked_cte(level)}
        SELECT
            community_id,
            COUNT(*) AS n_articles_total,
            {n_sampled} AS n_sampled
        FROM ranked
        GROUP BY community_id
        ORDER BY community_id
    """
    ).to_dataframe()

    community_ids = [int(c) for c in df["community_id"]]
    community_names = {cid: f"Cluster {cid}" for cid in community_ids}
    totals = {
        int(r.community_id): (int(r.n_articles_total), int(r.n_sampled))
        for r in df.itertuples()
    }

    log.info(
        "%s communities: %d | papers: %d | sampled: %d (largest cluster sample %d)",
        level,
        len(community_ids),
        int(df["n_articles_total"].sum()) if len(df) else 0,
        int(df["n_sampled"].sum()) if len(df) else 0,
        int(df["n_sampled"].max()) if len(df) else 0,
    )
    return {"community_ids": community_ids, "totals": totals}


# ══════════════════════════════════════════════════════════════════════════════
# 3. LOAD TAXONOMY REFERENCE DATA
# ══════════════════════════════════════════════════════════════════════════════
def load_taxonomy():
    """Load L0/L1/L2 taxonomy hierarchy from BigQuery."""
    global df_l2_map, l1_vocab, l1c_members, l1c_meta, l1_to_clusters
    global l0_members, l0_name_to_taxref, l2c_members, l2c_meta, l2_to_clusters

    log.info("Loading taxonomy reference data...")

    # L2 → L1 → L0. v6 inserts an axis under each L1 and a WoS category
    # between L1 and L0: level_2 → axis → level_1 → wos_category → l0.
    # The OECD code prefix on l0.name ("3.02 Clinical medicine") is stripped
    # so the label the model sees is the field name.
    df_l2_map = bq.query(
        f"""
        SELECT DISTINCT
            l2.taxref AS l2_key,
            l2.name AS l2_name,
            l1.taxref AS l1_taxref,
            l1.name AS l1_name,
            l0.taxref AS l0_taxref,
            REGEXP_REPLACE(l0.name, r'^\\d+\\.\\d+\\s+', '') AS l0_name
        FROM `{TBL_TAXONOMY}` AS l2
        JOIN `{TBL_TAXONOMY}` AS axis_term
          ON l2.parent_taxref = axis_term.taxref
         AND axis_term.level = 'axis'
        JOIN `{TBL_TAXONOMY}` AS l1
          ON axis_term.parent_taxref = l1.taxref
         AND l1.level = 'level_1'
        JOIN `{TBL_TAXONOMY}` AS wos
          ON l1.parent_taxref = wos.taxref
         AND wos.level = 'wos_category'
        JOIN `{TBL_TAXONOMY}` AS l0
          ON wos.parent_taxref = l0.taxref
         AND l0.level = 'l0'
        WHERE l2.level = 'level_2'
          AND l2.axis = '{TOPIC_AXIS}'
    """
    ).to_dataframe()
    df_l2_map = df_l2_map.drop_duplicates("l2_key")
    log.info("L2 map: %d rows", len(df_l2_map))

    # L1 vocabulary size
    l1_vocab = df_l2_map.groupby("l1_taxref")["l2_key"].count().astype(int).to_dict()

    # L1 cluster membership
    df_l1c_raw = bq.query(
        f"""
        SELECT
            l0.taxref AS l0_taxref,
            REGEXP_REPLACE(l0.name, r'^\\d+\\.\\d+\\s+', '') AS l0_name,
            c.l1_taxref,
            l1.name AS l1_name,
            c.cluster_id,
            c.cluster_name,
            c.level_index
        FROM `{TBL_L1_CLUS}` AS c
        JOIN `{TBL_TAXONOMY}` AS l1
          ON l1.taxref = c.l1_taxref
         AND l1.level = 'level_1'
        JOIN `{TBL_TAXONOMY}` AS wos
          ON wos.taxref = c.wos_taxref
         AND wos.level = 'wos_category'
        JOIN `{TBL_TAXONOMY}` AS l0
          ON l0.taxref = wos.parent_taxref
         AND l0.level = 'l0'
        ORDER BY c.level_index
    """
    ).to_dataframe()

    seen_fs = set()
    _canon = (
        df_l1c_raw.sort_values("level_index")
        .drop_duplicates(["l0_taxref", "cluster_id"])
        .set_index(["l0_taxref", "cluster_id"])["cluster_name"]
    )

    for (l0_txr, cid), grp in df_l1c_raw.groupby(["l0_taxref", "cluster_id"]):
        members = frozenset(grp["l1_taxref"].tolist())
        if len(members) < 2 or members in seen_fs:
            continue
        seen_fs.add(members)
        key = f"l1c_{sha256(','.join(sorted(str(x) for x in members)).encode()).hexdigest()[:8]}"
        name = _canon.get((l0_txr, cid), f"cluster_{cid}")
        l1c_members[key] = members
        l1c_meta[key] = {
            "key": key,
            "name": name,
            "l0_taxref": int(l0_txr),
            "l0_name": grp["l0_name"].iloc[0],
        }

    # L1 to clusters mapping
    for ck, mems in l1c_members.items():
        for t in mems:
            l1_to_clusters.setdefault(int(t), []).append(ck)

    # L0 membership
    for _, r in df_l1c_raw.dropna(subset=["l0_taxref", "l1_taxref"]).iterrows():
        txr = int(r["l0_taxref"])
        if txr not in l0_members:
            l0_members[txr] = {"name": r["l0_name"], "l1s": set()}
        l0_members[txr]["l1s"].add(int(r["l1_taxref"]))

    l0_name_to_taxref = {v["name"]: k for k, v in l0_members.items()}

    # L2 cluster membership
    df_l2c_raw = bq.query(
        f"""
        SELECT
            c.l1_taxref,
            l1.name AS l1_name,
            c.l2_taxref AS l2_key,
            l2.name AS l2_name,
            c.cluster_id,
            c.cluster_name
        FROM `{TBL_L2_CLUS}` AS c
        JOIN `{TBL_TAXONOMY}` AS l2
          ON l2.taxref = c.l2_taxref
         AND l2.level = 'level_2'
         AND l2.axis = '{TOPIC_AXIS}'
        JOIN `{TBL_TAXONOMY}` AS l1
          ON l1.taxref = c.l1_taxref
         AND l1.level = 'level_1'
        ORDER BY c.cluster_id
    """
    ).to_dataframe()

    seen_l2fs = set()
    _l2c_canon = df_l2c_raw.drop_duplicates(["l1_taxref", "cluster_id"]).set_index(
        ["l1_taxref", "cluster_id"]
    )["cluster_name"]

    for (l1_txr, cid), grp in df_l2c_raw.groupby(["l1_taxref", "cluster_id"]):
        members = frozenset(grp["l2_name"].tolist())
        if len(members) < 2 or members in seen_l2fs:
            continue
        seen_l2fs.add(members)
        key = f"l2c_{sha256(','.join(sorted(members)).encode()).hexdigest()[:8]}"
        name = _l2c_canon.get((l1_txr, cid), f"cluster_{cid}")
        l2c_members[key] = members
        l2c_meta[key] = {
            "key": key,
            "name": name,
            "l1_taxref": int(l1_txr),
            "l1_name": grp["l1_name"].iloc[0],
        }

    for ck, mems in l2c_members.items():
        for l2 in mems:
            l2_to_clusters.setdefault(l2, []).append(ck)

    log.info(
        "L1 clusters: %d unique | L0 domains: %d | L2 clusters: %d",
        len(l1c_members),
        len(l0_members),
        len(l2c_members),
    )


# ══════════════════════════════════════════════════════════════════════════════
# 4. PULL TAXONOMY SCORES
# ══════════════════════════════════════════════════════════════════════════════
def pull_taxonomy_scores(level: str) -> pd.DataFrame:
    """Aggregate distinct papers per (cluster, L2) in BigQuery.

    The sample, the score join and the count all happen server-side, so only the
    aggregate comes back rather than one row per paper.
    """
    log.info("Aggregating %s taxonomy scores in BigQuery...", level)

    df_l2_counts = bq.query(
        f"""
        WITH {_sampled_cte(level)}
        SELECT
            s.community_id,
            t.taxref AS l2_key,
            COUNT(DISTINCT s.pub_id) AS n_articles
        FROM sampled s
        JOIN `{TBL_SCORES}` t
            ON CAST(t.publication_id AS INT64) = s.pub_id
        JOIN `{TBL_TAXONOMY}` tax
            ON tax.taxref = t.taxref
           AND tax.level = 'level_2'
           AND tax.axis = '{TOPIC_AXIS}'
        -- v6 scores the leaf one level deeper than v2. Score level 2 is the
        -- axis container; score level 3 is the level_2 topic.
        WHERE t.level = 3
          AND t.axis = '{TOPIC_AXIS}'
          AND t.in_top_k = TRUE
          AND t.is_weak_match = FALSE
        GROUP BY community_id, l2_key
    """
    ).to_dataframe()

    log.info(
        "(community, L2) pairs: %d | clusters with scores: %d",
        len(df_l2_counts),
        df_l2_counts["community_id"].nunique() if len(df_l2_counts) else 0,
    )

    # Merge taxonomy hierarchy
    df_l2_counts = df_l2_counts.merge(
        df_l2_map[
            ["l2_key", "l2_name", "l1_taxref", "l1_name", "l0_taxref", "l0_name"]
        ],
        on="l2_key",
        how="left",
    )
    df_l2_counts = df_l2_counts.dropna(subset=["l1_taxref"]).copy()
    df_l2_counts["l1_taxref"] = df_l2_counts["l1_taxref"].astype(int)
    df_l2_counts["l0_taxref"] = df_l2_counts["l0_taxref"].astype(int)

    log.info("(community, L2) pairs after taxonomy join: %d", len(df_l2_counts))
    return df_l2_counts


# ══════════════════════════════════════════════════════════════════════════════
# 5. BUILD PROFILES AND SCOPE FILTER
# ══════════════════════════════════════════════════════════════════════════════
def fetch_pub_year_counts(level: str) -> pd.DataFrame:
    """Papers per (cluster, publication year), aggregated in BigQuery."""
    log.info("Aggregating %s publication years in BigQuery...", level)

    df = bq.query(
        f"""
        WITH {_sampled_cte(level)}
        SELECT
            s.community_id,
            p.PublishedYear AS pub_year,
            COUNT(DISTINCT s.pub_id) AS n_articles
        FROM sampled s
        JOIN `{TBL_PUB}` p
            ON CAST(p.PublicationId AS INT64) = s.pub_id
        WHERE p.PublishedYear IS NOT NULL
        GROUP BY community_id, pub_year
    """
    ).to_dataframe()

    log.info("(community, year) pairs: %d", len(df))
    return df


def build_profiles(community_ids: list, df_pub_years: pd.DataFrame, totals: dict):
    """Build community profiles and compute in-scope L2 filter."""
    global profiles

    log.info("Building community profiles...")
    current_year = date.today().year

    years_by_comm = {
        int(cid): grp.sort_values("pub_year")
        for cid, grp in df_pub_years.groupby("community_id")
    }

    for cid in community_ids:
        total, n_sampled = totals.get(cid, (0, 0))

        # Size class
        if total < 50:
            size_class = "micro"
        elif total < 300:
            size_class = "small"
        elif total < 2000:
            size_class = "medium"
        elif total < 10000:
            size_class = "large"
        else:
            size_class = "mega"

        # Age and growth
        yr_grp = years_by_comm.get(cid)

        if yr_grp is not None and not yr_grp.empty:
            yr_grp = yr_grp.copy()
            yr_grp["cumpct"] = (
                yr_grp["n_articles"].cumsum() / yr_grp["n_articles"].sum()
            )
            start_row = yr_grp[yr_grp["cumpct"] >= 0.10].iloc[0]
            effective_start = int(start_row["pub_year"])
            age = max(1, current_year - effective_start)
            recent = int(
                yr_grp[yr_grp["pub_year"] >= current_year - 2]["n_articles"].sum()
            )
            early = int(
                yr_grp[yr_grp["pub_year"] <= effective_start + 2]["n_articles"].sum()
            )
            growth_ratio = recent / max(early, 1)

            age_class = (
                "new"
                if age < 3
                else "growing" if age < 7 else "established" if age < 15 else "mature"
            )
            growth_class = (
                "accelerating"
                if growth_ratio > 3.0
                else (
                    "growing"
                    if growth_ratio > 1.2
                    else "stable" if growth_ratio > 0.8 else "declining"
                )
            )
        else:
            effective_start, age, growth_ratio = current_year, 1, 1
            age_class = growth_class = "unknown"

        profiles[cid] = {
            "community_id": cid,
            "n_articles": total,
            "n_sampled": n_sampled,
            "effective_start": effective_start,
            "age_years": age,
            "growth_ratio": round(growth_ratio, 2),
            "size_class": size_class,
            "age_class": age_class,
            "growth_class": growth_class,
        }

    log.info("Profiles built for %d communities", len(profiles))


def mark_in_scope(df: pd.DataFrame) -> pd.DataFrame:
    """Apply adaptive in-scope filter."""
    df = df.copy()
    abs_floors = df["community_id"].map(
        lambda cid: SCOPE_ABS_FLOORS.get(
            profiles.get(cid, {}).get("size_class", "medium"), 5
        )
    )
    # Denominator is the sampled count, matching the numerator's population.
    total_arts = df["community_id"].map(
        lambda cid: profiles.get(cid, {}).get("n_sampled") or 1
    )
    df["pct"] = df["n_articles"] / total_arts
    df["in_scope"] = (df["n_articles"] >= abs_floors) | (df["pct"] >= SCOPE_PCT_FLOOR)
    return df[df["in_scope"]].drop(columns=["pct", "in_scope"])


# ══════════════════════════════════════════════════════════════════════════════
# 6. AGGREGATE L2 → L1 → L1-CLUSTER → L0
# ══════════════════════════════════════════════════════════════════════════════
def aggregate_to_higher_levels(df_l2_counts: pd.DataFrame):
    """Aggregate L2 counts to L1, L1-cluster, and L0 levels."""
    global df_scope, df_l1_sig, df_clusters_agg, df_l0_agg, df_l2_raw

    log.info("Aggregating to higher levels...")

    # Kept unfiltered for the naming rollup: the in-scope filter drops the long
    # tail of small L2 terms, which is exactly the mass a unit name should be
    # aggregating rather than discarding.
    df_l2_raw = df_l2_counts.copy()

    # Apply in-scope filter
    df_scope = mark_in_scope(df_l2_counts)
    df_scope = df_scope.rename(columns={"community_id": "journal_id"})
    log.info("In-scope (community, L2) pairs: %d", len(df_scope))

    # L1 aggregation
    df_l1_agg = (
        df_scope.groupby(["journal_id", "l1_taxref", "l1_name", "l0_taxref", "l0_name"])
        .agg(n_scope_l2=("l2_key", "count"), n_articles_in_l1=("n_articles", "sum"))
        .reset_index()
    )
    df_l1_agg["l1_vocab_size"] = (
        df_l1_agg["l1_taxref"].map(l1_vocab).fillna(1).astype(int)
    )
    df_l1_agg["depth"] = df_l1_agg["n_scope_l2"] / df_l1_agg["l1_vocab_size"]
    df_l1_agg["depth_class"] = pd.cut(
        df_l1_agg["depth"],
        bins=[-1, L1_DEPTH_PARTIAL, L1_DEPTH_FULL, 2.0],
        labels=["noise", "partial", "full"],
    )
    df_l1_sig = df_l1_agg[df_l1_agg["depth_class"] != "noise"].copy()
    log.info("Significant (journal, L1) pairs: %d", len(df_l1_sig))

    # L1-cluster aggregation
    cluster_rows = []
    for jid, jgrp in df_l1_sig.groupby("journal_id"):
        sig_l1s = set(jgrp["l1_taxref"].astype(int))
        full_l1s = set(jgrp[jgrp["depth_class"] == "full"]["l1_taxref"].astype(int))
        for ck, mems in l1c_members.items():
            active = mems & sig_l1s
            full = mems & full_l1s
            if not active or len(active) / len(mems) < 0.5:
                continue
            art_in_cluster = int(
                jgrp[jgrp["l1_taxref"].isin(active)]["n_articles_in_l1"].sum()
            )
            cluster_rows.append(
                {
                    "journal_id": int(jid),
                    "cluster_key": ck,
                    "cluster_name": l1c_meta[ck]["name"],
                    "l0_taxref": l1c_meta[ck]["l0_taxref"],
                    "l0_name": l1c_meta[ck]["l0_name"],
                    "n_l1s": len(mems),
                    "n_active_l1s": len(active),
                    "n_full_l1s": len(full),
                    "frac_active": round(len(active) / len(mems), 3),
                    "frac_full": round(len(full) / len(mems), 3),
                    "n_articles": art_in_cluster,
                }
            )
    df_clusters_agg = pd.DataFrame(cluster_rows)
    log.info("(journal, L1-cluster) pairs: %d", len(df_clusters_agg))

    # L0 aggregation
    l0_rows = []
    for jid, jgrp in df_l1_sig.groupby("journal_id"):
        sig_l1s = set(jgrp["l1_taxref"].astype(int))
        full_l1s = set(jgrp[jgrp["depth_class"] == "full"]["l1_taxref"].astype(int))
        j_total_arts = jgrp["n_articles_in_l1"].sum()
        concentrated_l1s = set(
            jgrp[jgrp["n_articles_in_l1"] / j_total_arts >= L1_ARTICLE_SHARE_FLOOR][
                "l1_taxref"
            ].astype(int)
        )

        for l0_txr, l0 in l0_members.items():
            active = l0["l1s"] & concentrated_l1s
            active_any = l0["l1s"] & sig_l1s
            full = l0["l1s"] & full_l1s
            if not active:
                continue
            frac_active = len(active) / len(l0["l1s"])
            art_in_l0 = int(
                jgrp[jgrp["l1_taxref"].isin(active_any)]["n_articles_in_l1"].sum()
            )
            l0_rows.append(
                {
                    "journal_id": int(jid),
                    "l0_taxref": l0_txr,
                    "l0_name": l0["name"],
                    "n_l1s": len(l0["l1s"]),
                    "n_active_l1s": len(active_any),
                    "n_full_l1s": len(full),
                    "frac_active": round(frac_active, 3),
                    "n_articles": art_in_l0,
                }
            )
    df_l0_agg = pd.DataFrame(l0_rows)
    log.info("(journal, L0) pairs: %d", len(df_l0_agg))


def build_deterministic_results(community_ids: list) -> pd.DataFrame:
    """Label clusters without an LLM, in the flatten_results schema.

    The in-scope L2 counts (df_scope) are rolled up to L1; the top MAX_CORE
    L1 topics by sampled-article count become tier "core" and the next
    MAX_BLEED become "bleed". Same output columns as the LLM path, so
    export_dashboard_labels, attach_l2_to_dashboard and the BigQuery upload
    are shared. Clusters with no in-scope taxonomy articles get no rows,
    matching the LLM path's coverage gaps.
    """
    if df_scope is None or df_scope.empty:
        log.warning("Deterministic naming: no in-scope L2 rows — no labels")
        return pd.DataFrame()

    l1 = (
        df_scope.groupby(
            ["journal_id", "l1_taxref", "l1_name", "l0_taxref", "l0_name"],
            dropna=False,
        )
        .agg(n_articles=("n_articles", "sum"), n_l2_topics=("l2_key", "nunique"))
        .reset_index()
        .rename(columns={"journal_id": "community_id"})
    )
    totals = l1.groupby("community_id")["n_articles"].transform("sum")
    l1["share"] = l1["n_articles"] / totals.where(totals > 0, 1)
    # l1_taxref breaks count ties so repeated runs resolve identically
    l1 = l1.sort_values(
        ["community_id", "n_articles", "l1_taxref"], ascending=[True, False, True]
    )
    l1["rank"] = l1.groupby("community_id").cumcount() + 1

    rows = []
    for r in l1.itertuples(index=False):
        if r.rank <= MAX_CORE:
            tier, tier_rank = "core", int(r.rank)
        elif r.rank <= MAX_CORE + MAX_BLEED:
            tier, tier_rank = "bleed", int(r.rank) - MAX_CORE
        else:
            continue
        rows.append(
            {
                "cluster_id": int(r.community_id),
                "community_id": int(r.community_id),
                "community_name": f"Cluster {int(r.community_id)}",
                "cluster_level": CLUSTER_LEVEL,
                "n_community_papers": int(
                    profiles.get(int(r.community_id), {}).get("n_articles", 0)
                ),
                "tier": tier,
                "cluster_rank": tier_rank,
                "cluster_key": str(int(r.l1_taxref)),
                "cluster_name": str(r.l1_name),
                "taxonomy_level": "level_1",
                "match_mode": "deterministic_taxonomy",
                "llm_confidence": "deterministic",
                "llm_rationale": (
                    f"{r.share:.1%} of the cluster's in-scope taxonomy articles "
                    f"({int(r.n_l2_topics)} L2 topics, L0 {r.l0_name})"
                ),
                "llm_reasoning": (
                    "Deterministic label: top Frontiers taxonomy topics of the "
                    "sampled papers, ranked by article count. No LLM was used."
                ),
                "run_date": RUN_DATE,
            }
        )
    df_out = pd.DataFrame(rows)
    log.info(
        "Deterministic labels: %d rows (%d communities)",
        len(df_out),
        df_out["community_id"].nunique() if len(df_out) else 0,
    )
    return df_out


# Per-level scope community profiles (person runs), collected across levels
# and published once by publish_person_outputs.
scope_profile_frames: list[pd.DataFrame] = []


def build_scope_community_profiles(
    level: str, totals: dict, dashboard: pd.DataFrame, l2_topics: pd.DataFrame
) -> pd.DataFrame:
    """One row per community: size, papers, journals, years, and its label.

    Person-run analogue of the paper scope community tables. Counts are over
    the distinct papers of the community's authors (author_papers_person),
    not the taxonomy sample; n_sampled_papers says how many of those papers
    the taxonomy labelling actually saw.
    """
    if not PERSON_NETWORK:
        return pd.DataFrame()
    _check_level(level)
    log.info("Building %s scope community profiles...", level)

    authors = bq.query(
        f"""
        SELECT CAST({level} AS INT64) AS community_id, COUNT(*) AS n_authors
        FROM `{TBL_CLASSIF}`
        WHERE {level} IS NOT NULL
        GROUP BY community_id
        """
    ).to_dataframe()
    papers = bq.query(
        f"""
        WITH cp AS (
            SELECT DISTINCT CAST(c.{level} AS INT64) AS community_id,
                   CAST(ap.publication_id AS INT64) AS publication_id
            FROM `{TBL_CLASSIF}` c
            JOIN `{TBL_AUTHOR_PAPERS}` ap ON c.int_id = ap.int_id
            WHERE c.{level} IS NOT NULL AND ap.publication_id IS NOT NULL
        )
        SELECT cp.community_id,
               COUNT(*) AS n_papers,
               COUNT(DISTINCT p.JournalId) AS n_journals,
               MIN(p.PublishedYear) AS year_min,
               MAX(p.PublishedYear) AS year_max
        FROM cp
        JOIN `{TBL_PUB}` p ON CAST(p.PublicationId AS INT64) = cp.publication_id
        GROUP BY cp.community_id
        """
    ).to_dataframe()

    out = authors.merge(papers, on="community_id", how="left")
    out["n_sampled_papers"] = out["community_id"].map(
        {cid: sampled for cid, (_, sampled) in totals.items()}
    )
    if dashboard is not None and not dashboard.empty:
        lab = dashboard[
            ["cluster_id", "short_label", "taxonomy_key", "taxonomy_level"]
        ].rename(columns={"cluster_id": "community_id"})
        out = out.merge(lab, on="community_id", how="left")
    for col in ("short_label", "taxonomy_key", "taxonomy_level"):
        if col not in out.columns:
            out[col] = ""
        out[col] = out[col].fillna("")
    if l2_topics is not None and not l2_topics.empty:
        top = (
            l2_topics[l2_topics["l2_rank"] == 1]
            .set_index("community_id")[
                ["unit_name", "l1_roll_name", "l1_roll_share", "l1_roll_margin",
                 "l2_top_name" if "l2_top_name" in l2_topics.columns else "l2_name"]
            ]
            .rename(columns={"l2_name": "l2_top_name"})
        )
        out = out.merge(top, left_on="community_id", right_index=True, how="left")
    for col, default in (
        ("unit_name", ""), ("l1_roll_name", ""), ("l2_top_name", ""),
        ("l1_roll_share", 0.0), ("l1_roll_margin", 0.0),
    ):
        if col not in out.columns:
            out[col] = default
        out[col] = out[col].fillna(default)
    out["labelled"] = out["short_label"].astype(str).str.strip() != ""
    out["label_source"] = NAMING_MODE
    out["level"] = level
    out["run_timestamp"] = RUN_TIMESTAMP
    front = ["run_timestamp", "level", "community_id"]
    out = out[front + [c for c in out.columns if c not in front]].sort_values(
        "community_id"
    )
    log.info(
        "Scope profiles for %s: %d communities (%d labelled)",
        level, len(out), int(out["labelled"].sum()),
    )
    scope_profile_frames.append(out)
    return out


def publish_person_outputs(timestamp: str) -> None:
    """Publish person-run outputs beyond the old taxonomy_labelling tables.

    Old schema: scope_community_profiles_person_{timestamp} in the person
    dataset (all levels, one table). Run-folder schema (see the run-folder
    layout): copies of every taxonomy and scope table for this run in the
    run_{timestamp} dataset. Copies only — the old-schema tables stay.
    """
    if not PERSON_NETWORK:
        return
    client = bigquery.Client(project=BQ_DEST_PROJECT, location=BQ_LOCATION)
    person_dataset = "raw_citation_network_data_person"

    scope_dest = None
    if scope_profile_frames:
        scope = pd.concat(scope_profile_frames, ignore_index=True)
        scope_dest = f"{person_dataset}.scope_community_profiles_person_{timestamp}"
        pandas_gbq.to_gbq(
            scope, scope_dest, project_id=BQ_DEST_PROJECT,
            if_exists="replace", location=BQ_LOCATION,
        )
        log.info("  → BigQuery: %s (%d rows)", scope_dest, len(scope))

    run_dataset = f"{BQ_DEST_PROJECT}.run_{timestamp}"
    ds = bigquery.Dataset(run_dataset)
    ds.location = BQ_LOCATION
    client.create_dataset(ds, exists_ok=True)
    copies = []
    for level in _levels_for_run():
        copies += [
            (f"{BQ_LABEL_DATASET}.cluster_labels_{level}_{timestamp}",
             f"taxonomy_cluster_labels_{level}"),
            (f"{BQ_LABEL_DATASET}.cluster_taxonomy_labels_{level}_{timestamp}",
             f"taxonomy_cluster_taxonomy_labels_{level}"),
            (f"{BQ_LABEL_DATASET}.cluster_l2_topics_{level}_{timestamp}",
             f"taxonomy_l2_topics_{level}"),
        ]
    if scope_dest:
        copies.append((scope_dest, "scope_community_profiles"))
    for src_name, dest_name in copies:
        src = f"{BQ_DEST_PROJECT}.{src_name}"
        try:
            client.get_table(src)
        except Exception:
            log.warning("Run-folder copy skipped, source missing: %s", src)
            continue
        dest = f"{run_dataset}.{dest_name}"
        job = client.copy_table(
            src, dest,
            job_config=bigquery.CopyJobConfig(
                write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE
            ),
        )
        job.result()
        log.info("  → run folder: %s", dest)


# ══════════════════════════════════════════════════════════════════════════════
# 7. BUILD CANDIDATE HIERARCHY
# ══════════════════════════════════════════════════════════════════════════════
def _l1_lead_margin(journal_id: int) -> float:
    """How far the leading L1 sits ahead of the runner-up, as a share of mass."""
    if df_l2_raw is None or df_l2_raw.empty or "community_id" not in df_l2_raw.columns:
        return 0.0
    rows = df_l2_raw[df_l2_raw["community_id"] == journal_id]
    if rows.empty:
        return 0.0
    by_l1 = rows.groupby("l1_taxref")["n_articles"].sum().sort_values(ascending=False)
    total = float(by_l1.sum())
    if total <= 0 or by_l1.empty:
        return 0.0
    top = float(by_l1.iloc[0]) / total
    second = float(by_l1.iloc[1]) / total if len(by_l1) > 1 else 0.0
    return round(top - second, 4)


def _l0_candidates_by_papers(journal_id: int) -> list:
    """L0 fields for one community, ranked by taxonomy-assignment mass."""
    if df_l2_raw is None or df_l2_raw.empty:
        return []
    rows = df_l2_raw[df_l2_raw["community_id"] == journal_id].dropna(subset=["l0_taxref"])
    if rows.empty:
        return []
    by_l0 = (
        rows.groupby(["l0_taxref", "l0_name"], dropna=False)["n_articles"]
        .sum()
        .reset_index()
        .sort_values(["n_articles", "l0_taxref"], ascending=[False, True])
    )
    total = float(by_l0["n_articles"].sum())
    candidates = []
    for _, lr in by_l0.iterrows():
        n_articles = int(lr["n_articles"])
        share = (n_articles / total) if total > 0 else 0.0
        if n_articles <= 0 or share < L0_SHARE_FLOOR:
            continue
        candidates.append(
            {
                "level": "l0_domain",
                "key": f"l0_{int(lr['l0_taxref'])}",
                "name": str(lr["l0_name"]),
                "n_l1s_total": 0,
                "n_active_l1s": 0,
                "n_full_l1s": 0,
                "frac_active": None,
                "paper_share": round(share, 4),
                "n_articles": n_articles,
                "clusters": [],
            }
        )
    return candidates


def build_candidates(journal_id: int) -> dict:
    """Build non-overlapping candidate hierarchy for one community."""
    profile = profiles.get(journal_id, {})
    l1_rows = df_l1_sig[df_l1_sig["journal_id"] == journal_id]
    clus_rows = df_clusters_agg[df_clusters_agg["journal_id"] == journal_id]
    l0_rows_j = df_l0_agg[df_l0_agg["journal_id"] == journal_id]

    sig_l1_set = set(l1_rows["l1_taxref"].astype(int))
    full_l1_set = set(
        l1_rows[l1_rows["depth_class"] == "full"]["l1_taxref"].astype(int)
    )
    covered_by_cluster = set()

    # Step A: L1 clusters
    surfaced_clusters = []
    for _, cr in clus_rows[clus_rows["n_full_l1s"] >= 2].iterrows():
        mems = l1c_members[cr["cluster_key"]]
        full_in_cluster = mems & full_l1_set
        surfaced_clusters.append(
            {
                "level": "l1_cluster",
                "key": cr["cluster_key"],
                "name": cr["cluster_name"],
                "l0_name": cr["l0_name"],
                "n_l1s": cr["n_l1s"],
                "n_full_l1s": cr["n_full_l1s"],
                "frac_full": cr["frac_full"],
                "n_articles": cr["n_articles"],
                "member_l1s": [
                    l1_rows[l1_rows["l1_taxref"] == t]["l1_name"].iloc[0]
                    for t in full_in_cluster
                    if len(l1_rows[l1_rows["l1_taxref"] == t]) > 0
                ],
            }
        )
        covered_by_cluster |= mems

    # Step B: L1 singles
    surfaced_l1s = []
    for _, lr in l1_rows[~l1_rows["l1_taxref"].isin(covered_by_cluster)].iterrows():
        l2s_for_l1 = (
            df_scope[
                (df_scope["journal_id"] == journal_id)
                & (df_scope["l1_taxref"] == lr["l1_taxref"])
            ]
            .sort_values("n_articles", ascending=False)
            .head(5)[["l2_key", "l2_name", "n_articles"]]
            .to_dict("records")
        )
        surfaced_l1s.append(
            {
                "level": "l1_single",
                "key": f"l1_{int(lr['l1_taxref'])}",
                "name": lr["l1_name"],
                "l0_name": lr["l0_name"],
                "depth": round(float(lr["depth"]), 3),
                "depth_class": str(lr["depth_class"]),
                "n_scope_l2": int(lr["n_scope_l2"]),
                "l1_vocab_size": int(lr["l1_vocab_size"]),
                "n_articles": int(lr["n_articles_in_l1"]),
                "top_l2s": l2s_for_l1,
            }
        )

    # Step C: L0 domains
    surfaced_l0s = []
    for _, lr in l0_rows_j[l0_rows_j["frac_active"] >= 0.5].iterrows():
        clusters_in_l0 = [c for c in surfaced_clusters if c["l0_name"] == lr["l0_name"]]
        if len(clusters_in_l0) < 2:
            continue
        surfaced_l0s.append(
            {
                "level": "l0_domain",
                "key": f"l0_{int(lr['l0_taxref'])}",
                "name": lr["l0_name"],
                "n_l1s_total": lr["n_l1s"],
                "n_active_l1s": lr["n_active_l1s"],
                "n_full_l1s": lr["n_full_l1s"],
                "frac_active": lr["frac_active"],
                "n_articles": lr["n_articles"],
                "clusters": [c["name"] for c in clusters_in_l0],
            }
        )

    # A wide community never clears the gate above, so its brief has no broad
    # field and the model is left naming it from a single L1. When no L1
    # actually leads, replace that list with every L0 ranked by paper mass.
    lead_margin = _l1_lead_margin(journal_id)
    prefer_l0 = lead_margin < L1_LEAD_MARGIN
    if prefer_l0:
        by_papers = _l0_candidates_by_papers(journal_id)
        if by_papers:
            surfaced_l0s = by_papers
            log.info(
                "Community %s: L1 lead margin %.4f < %.2f, offering %d L0 fields with share >= %.0f%% (%s)",
                journal_id,
                lead_margin,
                L1_LEAD_MARGIN,
                len(by_papers),
                L0_SHARE_FLOOR * 100,
                ", ".join(
                    f"{c['name']} {c['paper_share']:.0%}" for c in by_papers[:5]
                ),
            )
        else:
            prefer_l0 = False

    # Step D: L2 cluster fallback for niche communities
    is_niche = (
        not surfaced_l0s
        and not surfaced_clusters
        and (
            not surfaced_l1s
            or (
                profile.get("size_class") in ("micro", "small")
                and all(s["depth_class"] == "partial" for s in surfaced_l1s)
            )
        )
    )

    l2_clusters_out = []
    l2_fallback = False
    if is_niche:
        l2_rows = df_scope[df_scope["journal_id"] == journal_id]
        if not l2_rows.empty:
            l2_fallback = True
            surfaced_l1s = []
            jl2_keys = set(l2_rows["l2_key"].tolist())
            for ck, members in l2c_members.items():
                overlap = members & jl2_keys
                if not overlap:
                    continue
                art_count = int(
                    l2_rows[l2_rows["l2_key"].isin(overlap)]["n_articles"].sum()
                )
                meta = l2c_meta[ck]
                l2_clusters_out.append(
                    {
                        "level": "l2_cluster",
                        "key": ck,
                        "name": meta["name"],
                        "l1_name": meta["l1_name"],
                        "n_l2s_total": len(members),
                        "n_l2s_covered": len(overlap),
                        "frac_covered": round(len(overlap) / len(members), 3),
                        "n_articles": art_count,
                        "member_l2s": sorted(overlap)[:6],
                    }
                )
            l2_clusters_out.sort(key=lambda x: -x["n_articles"])

    return {
        "journal_id": journal_id,
        "journal_name": community_names.get(journal_id, str(journal_id)),
        "profile": profile,
        "l0_domains": surfaced_l0s,
        "l1_clusters": surfaced_clusters,
        "l1_singles": surfaced_l1s,
        "l2_clusters": l2_clusters_out,
        "n_scope_l2_total": int(
            df_scope[df_scope["journal_id"] == journal_id].shape[0]
        ),
        "_l2_fallback": l2_fallback,
        "prefer_l0": prefer_l0,
        "l1_lead_margin": lead_margin,
    }


def build_all_briefs(community_ids: list):
    """Build candidate briefs for all communities."""
    global briefs
    log.info("Building candidate briefs...")
    briefs = {cid: build_candidates(cid) for cid in community_ids}
    log.info("Candidate briefs built for %d communities", len(briefs))


# ══════════════════════════════════════════════════════════════════════════════
# 8. LLM JUDGMENT
# ══════════════════════════════════════════════════════════════════════════════
SYSTEM_PROMPT = dedent(
    """
    You are an expert in academic publishing and research taxonomy.
    Your task: determine the **academic topic position** of a publication community.
    
    You will receive a structured brief with candidate taxonomy clusters.
    Select 1-{max_core} **core** clusters (primary focus) and optionally 1-{max_bleed} **bleed** clusters (secondary).
    
    Keys must be copied exactly from the brief. Return JSON:
    ```json
    {{
      "core": [{{"key": "...", "name": "...", "level": "...", "rationale": "..."}}],
      "bleed": [...],
      "match_mode": "primary | combination",
      "confidence": "high | medium | low",
      "overall_reasoning": "..."
    }}
    ```
"""
).strip()


def format_brief(brief: dict, journal_name: str, used_labels: set = None) -> str:
    """Convert candidate brief to LLM prompt text.

    Args:
        brief: Candidate hierarchy for this community
        journal_name: Name of the community/cluster
        used_labels: Set of (key, name) tuples already assigned to other communities
    """
    p = brief["profile"]
    lines = [
        f"## Publication community: {journal_name}",
        f"Profile: {p.get('size_class','?')} ({p.get('n_articles','?')} papers), "
        f"{p.get('age_class','?')} ({p.get('age_years','?')} yrs), growth: {p.get('growth_class','?')}",
        f"Total in-scope L2 topics: {brief['n_scope_l2_total']}",
        "",
    ]

    if brief.get("prefer_l0") and brief.get("l0_domains"):
        lines.append(
            "The leading L1 is only "
            f"{brief.get('l1_lead_margin')} ahead of the next, so one discipline "
            "may not name this community. L0 fields listed below each hold at least "
            f"{L0_SHARE_FLOOR:.0%} of its papers. "
            "Put an L0 first in core only when the L1 candidates do not describe "
            "the community as a whole. When an L1 does describe it, put that L1 first. "
            "Do not name the community with a field that holds few of its papers."
        )
        lines.append("")

    # Option 1: Add warning about already-used labels
    if used_labels:
        used_names = sorted(set(name for _, name in used_labels))
        if used_names:
            lines.append(
                "### ⚠️ Labels already assigned to other communities (avoid if possible):"
            )
            for name in used_names[:15]:  # Show up to 15
                lines.append(f"  - {name}")
            if len(used_names) > 15:
                lines.append(f"  ... and {len(used_names) - 15} more")
            lines.append("")

    if brief["l0_domains"]:
        lines.append("### L0 Domain candidates")
        for d in sorted(brief["l0_domains"], key=lambda x: -x["n_articles"]):
            share = d.get("paper_share")
            share_txt = f"  share={share:.1%}" if isinstance(share, float) else ""
            lines.append(
                f"  key={d['key']}  name='{d['name']}'  articles={d['n_articles']:,}{share_txt}"
            )
        lines.append("")

    if brief["l1_clusters"]:
        lines.append("### L1 Cluster candidates")
        for c in sorted(brief["l1_clusters"], key=lambda x: -x["n_articles"]):
            lines.append(
                f"  key={c['key']}  name='{c['name']}'  articles={c['n_articles']:,}"
            )
        lines.append("")

    if brief["l1_singles"]:
        lines.append("### L1 Single-discipline candidates")
        for s in sorted(brief["l1_singles"], key=lambda x: -x["n_articles"]):
            top = ", ".join(
                t["l2_name"].split(" - ", 1)[-1] for t in s.get("top_l2s", [])[:3]
            )
            lines.append(
                f"  key={s['key']}  name='{s['name']}'  articles={s['n_articles']:,}  top: {top}"
            )
        lines.append("")

    if brief.get("l2_clusters"):
        lines.append("### L2 Cluster candidates (niche)")
        for c in brief["l2_clusters"][:10]:
            lines.append(
                f"  key={c['key']}  name='{c['name']}'  articles={c['n_articles']:,}"
            )
        lines.append("")

    return "\n".join(lines)


def parse_llm_response(text: str) -> dict:
    """Extract JSON from LLM response."""
    import re

    match = re.search(r"```json\s*([\s\S]+?)\s*```", text)
    if match:
        return json.loads(match.group(1))
    match = re.search(r"(\{[\s\S]+\})", text)
    if match:
        return json.loads(match.group(1))
    raise ValueError("No JSON found")


def call_llm(
    journal_id: int,
    journal_name: str,
    brief: dict,
    used_labels: set = None,
    force_unique: bool = False,
) -> dict:
    """Call LLM for one community.

    Args:
        journal_id: Community ID
        journal_name: Community name
        brief: Candidate hierarchy
        used_labels: Set of (key, name) tuples already assigned
        force_unique: If True, add stronger instruction to avoid duplicates (for retry pass)
    """
    user_text = format_brief(brief, journal_name, used_labels)
    system = SYSTEM_PROMPT.format(max_core=MAX_CORE, max_bleed=MAX_BLEED)

    # Option 4: Stronger uniqueness instruction for retry pass
    if force_unique and used_labels:
        used_names = [name for _, name in used_labels]
        system += (
            "\n\nIMPORTANT: The following labels are ALREADY ASSIGNED to other "
            f"communities and must NOT be used: {', '.join(used_names[:20])}. "
        )
        if brief.get("prefer_l0"):
            system += (
                "Name this community with the L1 that best describes it. "
                "Do not replace a taken broad field with a different broad field."
            )
        else:
            system += "Choose more specific alternatives."

    try:
        resp = oai.chat.completions.create(
            model=LLM_MODEL,
            temperature=LLM_TEMP,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user_text},
            ],
        )
        data = parse_llm_response(resp.choices[0].message.content)
    except AuthenticationError as e:
        # Retrying cannot help, and swallowing it leaves every community empty.
        raise RuntimeError(
            "OpenAI rejected the API key "
            "(set OPENAI_API_KEY or GPT4_OPENAI_KEY to a valid key): "
            f"{e}"
        ) from e
    except Exception as e:
        log.error("LLM error for %s: %s", journal_name, e)
        data = {
            "core": [],
            "bleed": [],
            "match_mode": "error",
            "confidence": "low",
            "overall_reasoning": str(e),
        }

    data["_journal_id"] = journal_id
    data["_journal_name"] = journal_name
    return data


# ══════════════════════════════════════════════════════════════════════════════
# 9. RUN LLM AND POST-PROCESS
# ══════════════════════════════════════════════════════════════════════════════
def extract_labels_from_result(result: dict) -> set:
    """Extract (key, name) tuples from an LLM result."""
    labels = set()
    for tier in ["core", "bleed"]:
        for sel in result.get(tier, []):
            key = sel.get("key", "")
            name = sel.get("name", "")
            if key and name:
                labels.add((key, name))
    return labels


def run_llm_for_all(community_ids: list) -> dict:
    """Run LLM for all communities with duplicate tracking (Option 1)."""
    log.info(
        "Running LLM for %d communities (Pass 1: with used-label tracking)...",
        len(community_ids),
    )
    llm_results = {}
    used_labels = set()  # Track (key, name) tuples already assigned

    for i, jid in enumerate(community_ids):
        jname = community_names.get(jid, str(jid))
        brief = briefs[jid]

        if not (
            brief["l0_domains"]
            or brief["l1_clusters"]
            or brief["l1_singles"]
            or brief.get("l2_clusters")
        ):
            log.warning(
                "[%d/%d] %s — no candidates, skipping", i + 1, len(community_ids), jname
            )
            llm_results[jid] = {
                "core": [],
                "bleed": [],
                "match_mode": "none",
                "confidence": "low",
                "overall_reasoning": "no candidates",
                "_journal_id": jid,
                "_journal_name": jname,
            }
            continue

        log.info("[%d/%d] %s...", i + 1, len(community_ids), jname)
        # Option 1: Pass used_labels to help LLM avoid duplicates
        llm_results[jid] = call_llm(jid, jname, brief, used_labels=used_labels)

        # Track newly assigned labels
        new_labels = extract_labels_from_result(llm_results[jid])
        used_labels.update(new_labels)

    log.info("Pass 1 complete for %d communities", len(llm_results))

    # Option 4: Detect duplicates and retry
    llm_results = resolve_duplicates(llm_results, community_ids)

    return llm_results


def filter_brief_candidates(brief: dict, taken_labels: set) -> dict:
    """Create a copy of brief with taken labels removed from candidates."""
    import copy

    filtered = copy.deepcopy(brief)

    taken_keys = {key for key, name in taken_labels}
    taken_names = {name for key, name in taken_labels}

    # Filter L0 domains
    if filtered.get("l0_domains"):
        filtered["l0_domains"] = [
            d
            for d in filtered["l0_domains"]
            if d.get("key") not in taken_keys and d.get("name") not in taken_names
        ]

    # Filter L1 clusters
    if filtered.get("l1_clusters"):
        filtered["l1_clusters"] = [
            c
            for c in filtered["l1_clusters"]
            if c.get("key") not in taken_keys and c.get("name") not in taken_names
        ]

    # Filter L1 singles
    if filtered.get("l1_singles"):
        filtered["l1_singles"] = [
            s
            for s in filtered["l1_singles"]
            if s.get("key") not in taken_keys and s.get("name") not in taken_names
        ]

    # Filter L2 clusters
    if filtered.get("l2_clusters"):
        filtered["l2_clusters"] = [
            c
            for c in filtered["l2_clusters"]
            if c.get("key") not in taken_keys and c.get("name") not in taken_names
        ]

    return filtered


def resolve_duplicates(llm_results: dict, community_ids: list) -> dict:
    """Option 4: Detect duplicate labels and re-run LLM for conflicts."""
    log.info("Checking for duplicate labels...")

    # Build label -> communities mapping (only for PRIMARY core label, rank 1)
    label_to_communities = {}
    for jid, res in llm_results.items():
        core_labels = res.get("core", [])
        if core_labels:
            # Only consider the FIRST (primary) core label
            sel = core_labels[0]
            key = sel.get("key", "")
            name = sel.get("name", "")
            if key and name:
                label_key = (key, name)
                if label_key not in label_to_communities:
                    label_to_communities[label_key] = []
                label_to_communities[label_key].append(
                    {
                        "jid": jid,
                        "jname": res.get("_journal_name", str(jid)),
                        "confidence": res.get("confidence", "low"),
                        "n_articles": profiles.get(jid, {}).get("n_articles", 0),
                    }
                )

    # Find duplicates
    duplicates = {k: v for k, v in label_to_communities.items() if len(v) > 1}

    if not duplicates:
        log.info("No duplicate labels found.")
        return llm_results

    log.info(
        "Found %d duplicate labels, starting Pass 2 (retry with filtered candidates)...",
        len(duplicates),
    )

    # For each duplicate, keep the best match (most articles) and retry the others
    retry_jids = set()
    for label, communities in duplicates.items():
        # Sort by article count descending - keep the largest
        communities.sort(key=lambda x: -x["n_articles"])
        keeper = communities[0]
        log.info(
            "  Label '%s': keeping %s (%d articles), will retry %d others",
            label[1],
            keeper["jname"],
            keeper["n_articles"],
            len(communities) - 1,
        )
        for c in communities[1:]:
            retry_jids.add(c["jid"])

    if not retry_jids:
        return llm_results

    # Collect PRIMARY labels that are "taken" (not from retry candidates)
    taken_labels = set()
    for jid, res in llm_results.items():
        if jid not in retry_jids:
            core_labels = res.get("core", [])
            if core_labels:
                sel = core_labels[0]  # Only primary label
                key = sel.get("key", "")
                name = sel.get("name", "")
                if key and name:
                    taken_labels.add((key, name))

    # Retry with filtered candidates (taken labels physically removed)
    for i, jid in enumerate(sorted(retry_jids)):
        jname = community_names.get(jid, str(jid))
        original_brief = briefs[jid]

        # Filter out taken labels from candidates
        filtered_brief = filter_brief_candidates(original_brief, taken_labels)

        # Check if any candidates remain
        has_candidates = (
            filtered_brief.get("l0_domains")
            or filtered_brief.get("l1_clusters")
            or filtered_brief.get("l1_singles")
            or filtered_brief.get("l2_clusters")
        )

        if not has_candidates:
            log.warning(
                "  [Retry %d/%d] %s — no candidates left after filtering, keeping original",
                i + 1,
                len(retry_jids),
                jname,
            )
            continue

        log.info(
            "  [Retry %d/%d] %s (filtered: removed %d taken labels)...",
            i + 1,
            len(retry_jids),
            jname,
            len(taken_labels),
        )
        llm_results[jid] = call_llm(
            jid, jname, filtered_brief, used_labels=taken_labels, force_unique=True
        )

        # Add new PRIMARY label to taken set for subsequent retries
        new_core = llm_results[jid].get("core", [])
        if new_core:
            sel = new_core[0]
            key = sel.get("key", "")
            name = sel.get("name", "")
            if key and name:
                taken_labels.add((key, name))

    log.info("Pass 2 complete. Retried %d communities.", len(retry_jids))
    return llm_results


def flatten_results(llm_results: dict, community_ids: list) -> pd.DataFrame:
    """Flatten LLM results to output DataFrame."""
    log.info("Flattening results...")
    output_rows = []

    for jid, res in llm_results.items():
        jname = community_names.get(jid, str(jid))
        total_arts = profiles.get(jid, {}).get("n_articles", 0)

        for tier in ["core", "bleed"]:
            for rank, sel in enumerate(res.get(tier, []), start=1):
                output_rows.append(
                    {
                        "cluster_id": int(jid),
                        "community_id": jid,
                        "community_name": jname,
                        "cluster_level": CLUSTER_LEVEL,
                        "n_community_papers": total_arts,
                        "tier": tier,
                        "cluster_rank": rank,
                        "cluster_key": sel.get("key", ""),
                        "cluster_name": sel.get("name", ""),
                        "taxonomy_level": sel.get("level", ""),
                        "match_mode": res.get("match_mode", ""),
                        "llm_confidence": res.get("confidence", ""),
                        "llm_rationale": sel.get("rationale", ""),
                        "llm_reasoning": res.get("overall_reasoning", ""),
                        "run_date": RUN_DATE,
                    }
                )

    if not output_rows:
        n_errors = sum(
            1 for r in llm_results.values() if r.get("match_mode") == "error"
        )
        reasons = {
            str(r.get("overall_reasoning", ""))[:200]
            for r in llm_results.values()
            if r.get("match_mode") == "error"
        }
        raise RuntimeError(
            f"No taxonomy labels produced for {len(community_ids)} {CLUSTER_LEVEL} "
            f"communities ({n_errors} of {len(llm_results)} LLM calls failed). "
            f"First failure: {next(iter(reasons), 'no LLM errors — check candidate briefs')}"
        )

    df_out = pd.DataFrame(output_rows)
    log.info(
        "Output: %d rows (%d communities)",
        len(df_out),
        df_out["community_id"].nunique(),
    )
    return df_out


def export_dashboard_labels(df_out: pd.DataFrame, cluster_level: str) -> pd.DataFrame:
    """Build one-row-per-community dashboard labels (uploaded to BigQuery).

    Uses the top-ranked core taxonomy name per community as short_label.
    """
    if df_out.empty:
        raise ValueError("No taxonomy label rows to export")

    core = df_out[df_out["tier"] == "core"].copy()
    if core.empty:
        core = df_out.copy()
    core = core.sort_values(["community_id", "cluster_rank"])
    top = core.groupby("community_id", as_index=False).first()

    rows = []
    for _, r in top.iterrows():
        name = str(r.get("cluster_name") or "").strip()
        if not name:
            name = f"Cluster {int(r['community_id'])}"
        # Title Case for dashboard consistency with former GPT labels
        short = " ".join(
            w if w.isupper() else w.capitalize() for w in name.replace("_", " ").split()
        )
        bleed = df_out[
            (df_out["community_id"] == r["community_id"]) & (df_out["tier"] == "bleed")
        ].sort_values("cluster_rank")
        keywords = [str(x) for x in bleed["cluster_name"].dropna().tolist()[:10]]
        rows.append(
            {
                "short_label": short,
                "long_label": short,
                "keywords": repr(keywords),
                "summary": str(r.get("llm_reasoning") or ""),
                "wikipedia_page": "",
                "coverage_pct": "",
                "level": cluster_level,
                "cluster_id": int(r["community_id"]),
                "n_papers": int(r.get("n_community_papers") or 0),
                "taxonomy_key": str(r.get("cluster_key") or ""),
                "taxonomy_level": str(r.get("taxonomy_level") or ""),
                "match_mode": str(r.get("match_mode") or ""),
                "source": "taxonomy",
            }
        )

    out = pd.DataFrame(rows).sort_values("cluster_id")
    log.info("Dashboard labels ready for %s (%d clusters)", cluster_level, len(out))
    return out


def build_l1_rollup(cluster_level: str) -> pd.DataFrame:
    """Each community's leading L1 parent, aggregated over every L2 row it has.

    A community's leading L2 terms are a poor name for it: at meso the top three
    cover a median 12% of the cluster, and rank 1 typically beats rank 4 by a
    handful of articles, so the name is an argmax over a long tail and moves if
    the sample moves. Rolling the same evidence up to the L1 parent aggregates
    that tail instead of picking from it, which is both broader and far more
    stable — the name stops claiming a specificity the counts do not support.

    Returns one row per community with the top L1 (and its L0 parent), the share
    of the community's L2 mass it accounts for, and how far clear of the runner
    up it sits.
    """
    if df_l2_raw is None or df_l2_raw.empty:
        log.warning("No L2 counts for %s — skipping L1 rollup", cluster_level)
        return pd.DataFrame()

    cols = ["community_id", "l1_taxref", "l1_name", "l0_taxref", "l0_name"]
    agg = (
        df_l2_raw.groupby(cols, dropna=False)["n_articles"].sum().reset_index()
    )
    totals = agg.groupby("community_id")["n_articles"].transform("sum")
    agg["l1_roll_share"] = (agg["n_articles"] / totals.where(totals > 0, 1)).round(4)
    # l1_taxref breaks ties so repeated runs resolve identically
    agg = agg.sort_values(
        ["community_id", "n_articles", "l1_taxref"], ascending=[True, False, True]
    )
    agg["rank"] = agg.groupby("community_id").cumcount() + 1

    top = agg[agg["rank"] == 1].set_index("community_id")
    second = agg[agg["rank"] == 2].set_index("community_id")["l1_roll_share"]
    out = top.reset_index()[
        ["community_id", "l1_taxref", "l1_name", "l0_taxref", "l0_name", "l1_roll_share"]
    ].rename(
        columns={
            "l1_taxref": "l1_roll_taxref",
            "l1_name": "l1_roll_name",
            "l0_taxref": "l0_roll_taxref",
            "l0_name": "l0_roll_name",
        }
    )
    out["l1_roll_margin"] = (
        out["l1_roll_share"]
        - out["community_id"].map(second).fillna(0.0)
    ).round(4)
    out["l1_roll_n_terms"] = out["community_id"].map(
        agg.groupby("community_id")["l1_taxref"].nunique()
    )

    log.info(
        "L1 rollup for %s: top parent covers a median %.0f%% of the cluster "
        "(vs %.0f%% for the leading L2 term), across %d communities",
        cluster_level,
        out["l1_roll_share"].median() * 100,
        (
            df_l2_raw.assign(
                share=df_l2_raw["n_articles"]
                / df_l2_raw.groupby("community_id")["n_articles"].transform("sum")
            )
            .groupby("community_id")["share"]
            .max()
            .median()
            * 100
        ),
        len(out),
    )
    return out


def _disambiguate(names: pd.Series, qualifiers: pd.Series) -> pd.Series:
    """Append a qualifier only where the base name repeats across communities.

    L1 names are reused heavily — the taxonomy has 2,272 L1 terms against ~3k micro
    communities, so "Cardiology" alone lands on many of them. Where a name is
    already unique it is left clean; where it collides the leading L2 term is
    added to say which part of the parent this unit occupies.
    """
    base = names.astype(str).str.strip()
    qual = qualifiers.astype(str).str.strip()
    duped = base.duplicated(keep=False) & (base != "")
    out = base.copy()
    add = duped & (qual != "") & (qual.str.lower() != base.str.lower())
    out.loc[add] = base[add] + " — " + qual[add]
    return out


def export_l2_topics(cluster_level: str, top_n: int = TOP_L2_TOPICS) -> pd.DataFrame:
    """Top L2 topics per community, ranked by in-scope article count.

    `df_scope` is the in-scope (community, L2) table that
    `aggregate_to_higher_levels` rolls up to L1 and then discards. These are the
    only rows that name a community at launch granularity, so they are kept.

    Each row also carries the community's L1 rollup and the `unit_name` built
    from it, so downstream consumers get a name backed by the whole cluster
    rather than by whichever leaf terms happened to top a sample.
    """
    if df_scope is None or df_scope.empty:
        log.warning("No in-scope L2 rows for %s — skipping L2 export", cluster_level)
        return pd.DataFrame()

    scope = df_scope.rename(columns={"journal_id": "community_id"}).copy()
    totals = scope.groupby("community_id")["n_articles"].transform("sum")
    scope["l2_share"] = (scope["n_articles"] / totals.where(totals > 0, 1)).round(4)
    # l2_key breaks count ties so repeated runs order identically
    scope = scope.sort_values(
        ["community_id", "n_articles", "l2_key"], ascending=[True, False, True]
    )
    scope["l2_rank"] = scope.groupby("community_id").cumcount() + 1

    out = scope[scope["l2_rank"] <= top_n].copy()
    out["level"] = cluster_level

    rollup = build_l1_rollup(cluster_level)
    if not rollup.empty:
        lead_l2 = (
            out[out["l2_rank"] == 1].set_index("community_id")["l2_name"].astype(str)
        )
        rollup["unit_name"] = _disambiguate(
            rollup["l1_roll_name"],
            rollup["community_id"].map(lead_l2).fillna(""),
        )
        out = out.merge(rollup, on="community_id", how="left")
    for col, default in (
        ("l1_roll_name", ""),
        ("l0_roll_name", ""),
        ("unit_name", ""),
        ("l1_roll_share", 0.0),
        ("l1_roll_margin", 0.0),
        ("l1_roll_n_terms", 0),
    ):
        if col not in out.columns:
            out[col] = default
        out[col] = out[col].fillna(default)

    keep = [
        "community_id",
        "level",
        "unit_name",
        "l1_roll_name",
        "l1_roll_share",
        "l1_roll_margin",
        "l1_roll_n_terms",
        "l0_roll_name",
        "l2_rank",
        "l2_key",
        "l2_name",
        "l2_share",
        "n_articles",
        "l1_taxref",
        "l1_name",
        "l0_taxref",
        "l0_name",
    ]
    out = out[[c for c in keep if c in out.columns]]
    log.info(
        "L2 topics for %s: %d rows across %d communities (top %d each)",
        cluster_level,
        len(out),
        out["community_id"].nunique(),
        top_n,
    )
    return out


def attach_l2_to_dashboard(
    dashboard: pd.DataFrame, l2_topics: pd.DataFrame
) -> pd.DataFrame:
    """Carry the leading L2 topics onto the one-row-per-cluster labels."""
    out = dashboard.copy()
    out["l2_top_name"] = ""
    out["l2_top_share"] = 0.0
    out["l2_topics"] = ""
    if l2_topics is None or l2_topics.empty:
        return out

    ranked = l2_topics.sort_values(["community_id", "l2_rank"])
    joined = ranked.groupby("community_id")["l2_name"].apply(
        lambda s: "; ".join(str(x) for x in s if str(x).strip())
    )
    first = ranked.groupby("community_id").first()
    cid = out["cluster_id"]
    out["l2_top_name"] = cid.map(first["l2_name"]).fillna("")
    out["l2_top_share"] = cid.map(first["l2_share"]).fillna(0.0)
    out["l2_topics"] = cid.map(joined).fillna("")
    n_named = int((out["l2_top_name"].astype(str).str.strip() != "").sum())
    log.info(
        "L2 topic attached to %d / %d %s clusters",
        n_named,
        len(out),
        dashboard["level"].iloc[0] if "level" in dashboard.columns and len(dashboard) else "",
    )
    return out


def ensure_label_dataset() -> None:
    """Create taxonomy_labelling in EU if it does not exist."""
    from google.cloud.exceptions import NotFound

    client = bigquery.Client(project=BQ_DEST_PROJECT, location=BQ_LOCATION)
    ds_id = f"{BQ_DEST_PROJECT}.{BQ_LABEL_DATASET}"
    try:
        client.get_dataset(ds_id)
        log.info("BigQuery dataset exists: %s", ds_id)
    except NotFound:
        ds = bigquery.Dataset(ds_id)
        ds.location = BQ_LOCATION
        client.create_dataset(ds, exists_ok=True)
        log.info("Created BigQuery dataset %s (%s)", ds_id, BQ_LOCATION)


def upload_labels_to_bigquery(
    df_out: pd.DataFrame,
    dashboard: pd.DataFrame,
    run_timestamp: str,
    l2_topics: pd.DataFrame | None = None,
) -> None:
    """Write labels to taxonomy_labelling; cluster_id joins classification_raw_{ts}.{level}."""
    pandas_gbq.context.location = BQ_LOCATION
    ensure_label_dataset()

    join_col = CLUSTER_LEVEL  # classification_raw has micro / meso / macro

    # The L2 layer can be published on its own for a level the LLM naming step
    # has not been run for, so empty label frames must not replace existing
    # tables with an empty one.
    if dashboard is not None and not dashboard.empty:
        dash = dashboard.copy()
        dash["cluster_id"] = dash["cluster_id"].astype("int64")
        dash["run_timestamp"] = run_timestamp
        dash["classification_join_column"] = join_col
        front = ["cluster_id", "run_timestamp", "classification_join_column"]
        dash = dash[front + [c for c in dash.columns if c not in front]]
        dest_labels = f"{BQ_LABEL_DATASET}.cluster_labels_{join_col}_{run_timestamp}"
        pandas_gbq.to_gbq(
            dash,
            dest_labels,
            project_id=BQ_DEST_PROJECT,
            if_exists="replace",
            location=BQ_LOCATION,
        )
        log.info("  → BigQuery: %s.%s", BQ_DEST_PROJECT, dest_labels)

    if df_out is not None and not df_out.empty:
        long = df_out.copy()
        if "cluster_id" not in long.columns:
            long["cluster_id"] = long["community_id"]
        long["cluster_id"] = long["cluster_id"].astype("int64")
        long["run_timestamp"] = run_timestamp
        long["classification_join_column"] = join_col
        long_front = ["cluster_id", "run_timestamp", "classification_join_column"]
        long = long[long_front + [c for c in long.columns if c not in long_front]]
        dest_long = (
            f"{BQ_LABEL_DATASET}.cluster_taxonomy_labels_{join_col}_{run_timestamp}"
        )
        pandas_gbq.to_gbq(
            long,
            dest_long,
            project_id=BQ_DEST_PROJECT,
            if_exists="replace",
            location=BQ_LOCATION,
        )
        log.info("  → BigQuery: %s.%s", BQ_DEST_PROJECT, dest_long)

    if l2_topics is not None and not l2_topics.empty:
        l2 = l2_topics.copy()
        l2["cluster_id"] = l2["community_id"].astype("int64")
        l2["run_timestamp"] = run_timestamp
        l2["classification_join_column"] = join_col
        l2_front = ["cluster_id", "run_timestamp", "classification_join_column"]
        l2 = l2[l2_front + [c for c in l2.columns if c not in l2_front]]
        dest_l2 = f"{BQ_LABEL_DATASET}.cluster_l2_topics_{join_col}_{run_timestamp}"
        pandas_gbq.to_gbq(
            l2,
            dest_l2,
            project_id=BQ_DEST_PROJECT,
            if_exists="replace",
            location=BQ_LOCATION,
        )
        log.info("  → BigQuery: %s.%s", BQ_DEST_PROJECT, dest_l2)

    log.info(
        "Join to scope-drift classification: "
        "classification_raw_%s.%s = cluster_labels_%s_%s.cluster_id",
        run_timestamp,
        join_col,
        join_col,
        run_timestamp,
    )


def resolve_timestamp(timestamp: str | None = None) -> str:
    """Same id as classification_raw_{timestamp}: arg, then module, then env."""
    ts = (timestamp or RUN_TIMESTAMP or os.environ.get("RUN_TIMESTAMP") or "").strip()
    if not ts:
        raise ValueError(
            "Set timestamp: taxonomy_naming.main(timestamp), "
            "taxonomy_naming.RUN_TIMESTAMP = timestamp, "
            "or env RUN_TIMESTAMP (same value as the scope-drift run)."
        )
    return ts


def run_one_level(level: str, timestamp: str) -> pd.DataFrame:
    """Label all clusters at one CWTS level (micro / meso / macro)."""
    global CLUSTER_LEVEL, profiles, briefs, df_scope, df_l2_raw, df_l1_sig
    global df_clusters_agg, df_l0_agg

    CLUSTER_LEVEL = level
    profiles = {}
    briefs = {}
    df_scope = None
    df_l2_raw = None
    df_l1_sig = None
    df_clusters_agg = None
    df_l0_agg = None

    log.info("=" * 60)
    log.info("Level: %s", level)
    log.info("=" * 60)

    comm_data = load_level_communities(level)
    community_ids = comm_data["community_ids"]
    totals = comm_data["totals"]
    if not community_ids:
        log.warning("No %s clusters — skipping", level)
        return pd.DataFrame()

    df_l2_counts = pull_taxonomy_scores(level)
    build_profiles(community_ids, fetch_pub_year_counts(level), totals)
    aggregate_to_higher_levels(df_l2_counts)
    if NAMING_MODE == "deterministic":
        df_out = build_deterministic_results(community_ids)
    else:
        build_all_briefs(community_ids)
        llm_results = run_llm_for_all(community_ids)
        df_out = flatten_results(llm_results, community_ids)

    dashboard = export_dashboard_labels(df_out, level)
    l2_topics = export_l2_topics(level)
    dashboard = attach_l2_to_dashboard(dashboard, l2_topics)

    try:
        upload_labels_to_bigquery(df_out, dashboard, timestamp, l2_topics)
    except Exception:
        log.exception(
            "BigQuery upload for %s failed",
            level,
        )
    if PERSON_NETWORK:
        try:
            build_scope_community_profiles(level, totals, dashboard, l2_topics)
        except Exception:
            log.exception("Scope community profiles for %s failed", level)
    return df_out


def main(timestamp: str | None = None):
    """Run taxonomy naming for micro, meso, and macro on one timestamp.

    Args:
        timestamp: Scope-drift run id (e.g. "20260818_090851"). Reads
            classification_raw_{timestamp} and writes
            cluster_labels_{level}_{timestamp}. If omitted, uses
            taxonomy_naming.RUN_TIMESTAMP or env RUN_TIMESTAMP.
    """
    global TBL_CLASSIF, TBL_PUB_META, TBL_AUTHOR_PAPERS, PERSON_NETWORK
    global RUN_TIMESTAMP, LEIDEN_ONLY_SQL

    timestamp = resolve_timestamp(timestamp)
    RUN_TIMESTAMP = timestamp
    os.environ["RUN_TIMESTAMP"] = timestamp

    log_path = setup_logging(timestamp)

    PERSON_NETWORK = os.environ.get("NETWORK_ENTITY", "").strip().lower() == "person"
    if PERSON_NETWORK:
        person_dataset = "raw_citation_network_data_person"
        TBL_CLASSIF = (
            f"{BQ_SRC_PROJECT}.{person_dataset}.classification_raw_person_{timestamp}"
        )
        TBL_AUTHOR_PAPERS = (
            f"{BQ_SRC_PROJECT}.{person_dataset}.author_papers_person_{timestamp}"
        )
        TBL_PUB_META = None
        log.info(
            "Person network: communities are authors, labelled from their papers"
        )
    else:
        TBL_CLASSIF = f"{BQ_SRC_PROJECT}.{BQ_SRC_DATASET}.classification_raw_{timestamp}"
        TBL_PUB_META = f"{BQ_SRC_PROJECT}.{BQ_SRC_DATASET}.pub_metadata_raw_{timestamp}"
        TBL_AUTHOR_PAPERS = None
    LEIDEN_ONLY_SQL = ""
    try:
        probe = bigquery.Client(project=PROJECT_BILL, location=BQ_LOCATION)
        fields = {field.name for field in probe.get_table(TBL_CLASSIF).schema}
        if "assignment_method" in fields:
            LEIDEN_ONLY_SQL = (
                "AND (c.assignment_method IS NULL OR c.assignment_method = 'leiden')"
            )
            log.info("Naming uses Leiden rows only (assignment_method = leiden)")
    except Exception:
        log.warning("Could not read classification schema; naming will use every row")

    log.info("=" * 60)
    log.info("Taxonomy Naming Pipeline")
    log.info("Run timestamp: %s", timestamp)
    log.info("Log file: %s", log_path)
    levels = _levels_for_run()
    log.info("Cluster levels: %s", ", ".join(levels))
    if NAMING_MODE not in ("llm", "deterministic"):
        raise ValueError(
            f"Unknown TAXONOMY_NAMING_MODE {NAMING_MODE!r}; expected llm or deterministic"
        )
    log.info("Naming mode: %s", NAMING_MODE)
    log.info("=" * 60)

    init_clients()
    load_taxonomy()

    parts = []
    for level in levels:
        df_level = run_one_level(level, timestamp)
        if df_level is not None and not df_level.empty:
            parts.append(df_level)
            core = df_level[df_level["tier"] == "core"]
            log.info(
                "%s: %d clusters labelled",
                level,
                core["community_id"].nunique() if len(core) else 0,
            )

    df_out = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()

    if PERSON_NETWORK:
        try:
            publish_person_outputs(timestamp)
        except Exception:
            log.exception("Publishing person-run scope/run-folder outputs failed")

    log.info("=" * 60)
    log.info("Summary")
    log.info("=" * 60)
    if not df_out.empty and "tier" in df_out.columns:
        print(
            df_out[df_out["tier"] == "core"]
            .groupby(["cluster_level", "community_name"])["cluster_name"]
            .first()
            .to_string()
        )
    return df_out


if __name__ == "__main__":
    import sys

    ts = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("RUN_TIMESTAMP", "")
    if not ts:
        print("Usage: python taxonomy_naming.py <timestamp>")
        print("   or: RUN_TIMESTAMP=... python taxonomy_naming.py")
        print("Example: python taxonomy_naming.py 20260818_090851")
        sys.exit(1)
    main(ts)

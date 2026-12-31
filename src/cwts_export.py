"""
cwts_export.py
==============
Standalone script: pull the citation network from BigQuery, apply edge
weights (temporal decay + journal self-citation discount + optional
bibliographic coupling), then upload CWTS tables to BigQuery.

All network artefacts are uploaded to BigQuery only (no lasting local data files).
Cluster assignment is handled separately by subprocess_leiden.py.

BigQuery (ocean-tech-adv-analytics-c-tfs.raw_citation_network_data):
    pubs_raw_{timestamp}
    pub_metadata_raw_{timestamp}
    cit_links_raw_{timestamp}
    run_metadata_{timestamp}

Usage
-----
    python cwts_export.py
    OR nohup python cwts_export.py &
    OR nohup python cwts_export.py > nohup_out.log 2>&1 & AND tail -f nohup_out.log


Optional env vars (all have defaults):
    JOURNAL_IDS             str   comma-separated IDs, required for ego and full
    START_YEAR              int   default 2021
    END_YEAR                int   default 2025
    NETWORK_MODE            str   "global" (default, global market) | "ego" | "full"
    ENABLE_EDGE_WEIGHTS     bool  default true
    TEMPORAL_DECAY_TAU      float default 5.0
    SELF_CITE_JOURNAL_WEIGHT float default 0.5
    ENABLE_BC_EDGES         bool  default true
    BC_MIN_SHARED_REFS      int   default 3
    MAX_EXTERNAL_PAPERS     int   default 50000  (ego mode only)

"""

import logging
import math
import os
import sys
from collections import defaultdict
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd
from google.cloud import bigquery

from datetime import datetime
import pandas_gbq


# ---------------------------------------------------------------------------
# Config — mirrors scope_drift_airak_global.py so results are comparable
# ---------------------------------------------------------------------------
BQ_PROJECT = "ocean-tech-adv-analytics-c-tfs"
AIRAK_DATASET = "ocean-breeze-tier-1.airak"
pandas_gbq.context.location = "EU"
FRONTIERS_PUBLISHER_ID = 1563368095744

# Empty unless JOURNAL_IDS is set. Ego and full need that list.
# Global (the default) is the global market: no journal filter.
JOURNAL_IDS_OVERRIDE = os.environ.get("JOURNAL_IDS", "").strip()


START_YEAR = int(os.environ.get("START_YEAR", "2023"))
END_YEAR = int(os.environ.get("END_YEAR", "2026"))
RUN_TIMESTAMP = os.environ.get(
    "RUN_TIMESTAMP", datetime.now().strftime("%Y%m%d_%H%M%S")
)
YEAR_RANGE = (START_YEAR, END_YEAR)

NETWORK_MODE = os.environ.get("NETWORK_MODE", "global").strip().lower()
if NETWORK_MODE not in ("ego", "full", "global"):
    print(f"[WARNING] Unknown NETWORK_MODE '{NETWORK_MODE}', defaulting to 'global'")
    NETWORK_MODE = "global"

ENABLE_EDGE_WEIGHTS = os.environ.get("ENABLE_EDGE_WEIGHTS", "true").lower() in (
    "1",
    "true",
    "yes",
)
TEMPORAL_DECAY_TAU = float(os.environ.get("TEMPORAL_DECAY_TAU", "5.0"))
SELF_CITE_JOURNAL_WEIGHT = float(os.environ.get("SELF_CITE_JOURNAL_WEIGHT", "0.5"))
ENABLE_BC_EDGES = os.environ.get("ENABLE_BC_EDGES", "true").lower() in (
    "1",
    "true",
    "yes",
)
BC_MIN_SHARED_REFS = int(os.environ.get("BC_MIN_SHARED_REFS", "3"))
MAX_EXTERNAL_PAPERS = int(os.environ.get("MAX_EXTERNAL_PAPERS", "50000"))

LOG_DIR = Path(r"C:\Users\sophie.wilson\Documents\scope_drift_outputs\logs\cwts_output")
LOG_DIR.mkdir(parents=True, exist_ok=True)

# Windows consoles / redirected pipes default to cp1252, which cannot encode the
# arrows and box characters used in log messages.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(
            LOG_DIR / f"cwts_export{RUN_TIMESTAMP}.log",
            mode="w",
            encoding="utf-8",
        ),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger(__name__)
log.info("=" * 60)
log.info("Configuration")
log.info("=" * 60)
log.info(f"  BQ_PROJECT              : {BQ_PROJECT}")
log.info(f"  AIRAK_DATASET           : {AIRAK_DATASET}")
log.info(f"  NETWORK_MODE            : {NETWORK_MODE}")
log.info(f"  START_YEAR              : {START_YEAR}")
log.info(f"  END_YEAR                : {END_YEAR}")
if NETWORK_MODE == "global":
    log.info("  Market                  : global (no journal filter)")
elif JOURNAL_IDS_OVERRIDE:
    _n_journals = len([part for part in JOURNAL_IDS_OVERRIDE.split(",") if part.strip()])
    log.info(f"  Journal filter          : {_n_journals} journals")
else:
    log.info("  Journal filter          : none")
log.info(f"  ENABLE_EDGE_WEIGHTS     : {ENABLE_EDGE_WEIGHTS}")
log.info(f"  TEMPORAL_DECAY_TAU      : {TEMPORAL_DECAY_TAU}")
log.info(f"  SELF_CITE_JOURNAL_WEIGHT: {SELF_CITE_JOURNAL_WEIGHT}")
log.info(f"  ENABLE_BC_EDGES         : {ENABLE_BC_EDGES}")
log.info(f"  BC_MIN_SHARED_REFS      : {BC_MIN_SHARED_REFS}")
log.info(f"  MAX_EXTERNAL_PAPERS     : {MAX_EXTERNAL_PAPERS}")
log.info("=" * 60)


# ---------------------------------------------------------------------------
# BigQuery helpers
# ---------------------------------------------------------------------------
def bq_client() -> bigquery.Client:
    return bigquery.Client(project=BQ_PROJECT)


def query_df(sql: str, params: list | None = None) -> pd.DataFrame:
    job_config = None
    if params:
        job_config = bigquery.QueryJobConfig(query_parameters=params)
    return bq_client().query(sql, job_config=job_config).to_dataframe()


def _int_array(name: str, values) -> bigquery.ArrayQueryParameter:
    """Pass ids as a query parameter so they are not written into the SQL text."""
    return bigquery.ArrayQueryParameter(name, "INT64", [int(v) for v in values])


# ---------------------------------------------------------------------------
# Seed publication IDs (ego and full only)
# ---------------------------------------------------------------------------
def get_frontiers_pub_ids(journal_ids: list[int]) -> set[int]:
    log.info("Fetching seed publication IDs...")
    q = f"""
    SELECT PublicationId
    FROM `{AIRAK_DATASET}.Publication`
    WHERE JournalId IN UNNEST(@journal_ids)
      AND PublishedYear BETWEEN {YEAR_RANGE[0]} AND {YEAR_RANGE[1]}
    """
    df = query_df(q, [_int_array("journal_ids", journal_ids)])
    pub_ids = set(df["PublicationId"].tolist())
    log.info(f"  {len(pub_ids):,} Frontiers publications")
    return pub_ids


# ---------------------------------------------------------------------------
# Step 3a: Ego network edges (Frontiers papers + direct citations)
# ---------------------------------------------------------------------------
def get_ego_network_edges(frontiers_pub_ids: set[int]) -> tuple[pd.DataFrame, set[int]]:
    log.info(f"Building ego network (top {MAX_EXTERNAL_PAPERS:,} external papers)...")
    ids_list = list(frontiers_pub_ids)
    batch_size = 50_000
    all_edges = []

    for i in range(0, len(ids_list), batch_size):
        batch = ids_list[i : i + batch_size]
        batch_no = i // batch_size + 1
        n_batches = math.ceil(len(ids_list) / batch_size)
        log.info(f"  Ego batch {batch_no}/{n_batches} ({len(batch):,} papers)...")

        for col_a in ("PublicationId", "CitedPublicationId"):
            q = f"""
            SELECT PublicationId AS src, CitedPublicationId AS tgt
            FROM `{AIRAK_DATASET}.PublicationCitation`
            WHERE {col_a} IN UNNEST(@pub_ids)
            """
            all_edges.append(query_df(q, [_int_array("pub_ids", batch)]))

    df_edges = pd.concat(all_edges, ignore_index=True).drop_duplicates()
    log.info(f"  Raw edges: {len(df_edges):,}")

    # Keep only top MAX_EXTERNAL_PAPERS most-connected external nodes
    all_nodes = set(df_edges["src"]) | set(df_edges["tgt"])
    external_nodes = all_nodes - frontiers_pub_ids

    src_counts = df_edges["src"].value_counts()
    tgt_counts = df_edges["tgt"].value_counts()
    ext_src = src_counts[src_counts.index.isin(external_nodes)]
    ext_tgt = tgt_counts[tgt_counts.index.isin(external_nodes)]
    ext_counts = ext_src.add(ext_tgt, fill_value=0)

    top_external = set(ext_counts.nlargest(MAX_EXTERNAL_PAPERS).index)
    keep_nodes = frontiers_pub_ids | top_external
    df_filtered = df_edges[
        df_edges["src"].isin(keep_nodes) & df_edges["tgt"].isin(keep_nodes)
    ].copy()
    final_nodes = set(df_filtered["src"]) | set(df_filtered["tgt"])

    log.info(f"  Filtered: {len(df_filtered):,} edges, {len(final_nodes):,} nodes")
    return df_filtered, final_nodes


# ---------------------------------------------------------------------------
# Step 3a-bis: Global network edges (every paper published in the year range)
# ---------------------------------------------------------------------------
def get_global_network_edges() -> tuple[pd.DataFrame, set[int]]:
    """All citation edges where both endpoints were published in YEAR_RANGE.

    No journal filter. This is the global market for the year window.
    Warning: can be very large; pair with a narrow year range (e.g. 2025-2025).
    """
    log.info(
        f"Building global market network for {YEAR_RANGE[0]}-{YEAR_RANGE[1]} "
        f"(every publication, no journal filter)..."
    )
    q = f"""
    SELECT pc.PublicationId AS src, pc.CitedPublicationId AS tgt
    FROM `{AIRAK_DATASET}.PublicationCitation` pc
    JOIN `{AIRAK_DATASET}.Publication` p1 ON pc.PublicationId      = p1.PublicationId
    JOIN `{AIRAK_DATASET}.Publication` p2 ON pc.CitedPublicationId = p2.PublicationId
    WHERE p1.PublishedYear BETWEEN {YEAR_RANGE[0]} AND {YEAR_RANGE[1]}
      AND p2.PublishedYear BETWEEN {YEAR_RANGE[0]} AND {YEAR_RANGE[1]}
    """
    df_edges = query_df(q).drop_duplicates()
    final_nodes = set(df_edges["src"]) | set(df_edges["tgt"])
    log.info(f"  {len(df_edges):,} edges, {len(final_nodes):,} nodes")
    return df_edges, final_nodes


# ---------------------------------------------------------------------------
# Step 3b: Full network edges (Frontiers + related journals)
# ---------------------------------------------------------------------------
def get_full_network_edges(
    frontiers_pub_ids: set[int],
    journal_ids: list[int],
) -> tuple[pd.DataFrame, set[int], set[int]]:
    log.info("Building full network (seed journals + related journals)...")
    journal_param = [_int_array("journal_ids", journal_ids)]

    def find_related(direction_sql: str, label: str) -> pd.DataFrame:
        log.info(f"  Finding journals {label} the seed set...")
        return query_df(direction_sql, journal_param)

    q_citing = f"""
    SELECT j.JournalId
    FROM `{AIRAK_DATASET}.PublicationCitation` pc
    JOIN `{AIRAK_DATASET}.Publication` p1 ON pc.PublicationId      = p1.PublicationId
    JOIN `{AIRAK_DATASET}.Publication` p2 ON pc.CitedPublicationId = p2.PublicationId
    JOIN `{AIRAK_DATASET}.Journal`     j  ON p1.JournalId          = j.JournalId
    WHERE p2.JournalId IN UNNEST(@journal_ids)
      AND p1.PublishedYear BETWEEN {YEAR_RANGE[0]} AND {YEAR_RANGE[1]}
      AND p2.PublishedYear BETWEEN {YEAR_RANGE[0]} AND {YEAR_RANGE[1]}
      AND p1.JournalId NOT IN UNNEST(@journal_ids)
    GROUP BY j.JournalId
    HAVING COUNT(*) >= 50
    """

    q_cited = f"""
    SELECT j.JournalId
    FROM `{AIRAK_DATASET}.PublicationCitation` pc
    JOIN `{AIRAK_DATASET}.Publication` p1 ON pc.PublicationId      = p1.PublicationId
    JOIN `{AIRAK_DATASET}.Publication` p2 ON pc.CitedPublicationId = p2.PublicationId
    JOIN `{AIRAK_DATASET}.Journal`     j  ON p2.JournalId          = j.JournalId
    WHERE p1.JournalId IN UNNEST(@journal_ids)
      AND p1.PublishedYear BETWEEN {YEAR_RANGE[0]} AND {YEAR_RANGE[1]}
      AND p2.PublishedYear BETWEEN {YEAR_RANGE[0]} AND {YEAR_RANGE[1]}
      AND p2.JournalId NOT IN UNNEST(@journal_ids)
    GROUP BY j.JournalId
    HAVING COUNT(*) >= 50
    """

    df_citing = find_related(q_citing, "citing")
    df_cited_by = find_related(q_cited, "cited by")
    related_ids = set(df_citing["JournalId"].tolist()) | set(
        df_cited_by["JournalId"].tolist()
    )
    all_j_ids = related_ids | set(journal_ids)
    log.info(
        "  %s journals in network (%s related + %s seed)",
        f"{len(all_j_ids):,}",
        f"{len(related_ids):,}",
        f"{len(journal_ids):,}",
    )

    # All publications from those journals
    q_pubs = f"""
    SELECT PublicationId
    FROM `{AIRAK_DATASET}.Publication`
    WHERE JournalId IN UNNEST(@journal_ids)
      AND PublishedYear BETWEEN {YEAR_RANGE[0]} AND {YEAR_RANGE[1]}
    """
    all_pub_ids = set(
        query_df(q_pubs, [_int_array("journal_ids", all_j_ids)])["PublicationId"].tolist()
    )
    log.info(f"  {len(all_pub_ids):,} publications")

    # Citation edges between those publications (batched)
    pub_list = list(all_pub_ids)
    batch_sz = 50_000
    all_edges = []
    n_batches = math.ceil(len(pub_list) / batch_sz)

    for i in range(0, len(pub_list), batch_sz):
        batch = pub_list[i : i + batch_sz]
        log.info(
            "  Citation batch %s/%s (%s papers)...",
            i // batch_sz + 1,
            n_batches,
            f"{len(batch):,}",
        )
        q = f"""
        SELECT pc.PublicationId AS src, pc.CitedPublicationId AS tgt
        FROM `{AIRAK_DATASET}.PublicationCitation` pc
        JOIN `{AIRAK_DATASET}.Publication` p ON pc.CitedPublicationId = p.PublicationId
        WHERE pc.PublicationId IN UNNEST(@pub_ids)
          AND p.JournalId IN UNNEST(@journal_ids)
          AND p.PublishedYear BETWEEN {YEAR_RANGE[0]} AND {YEAR_RANGE[1]}
        """
        all_edges.append(
            query_df(
                q,
                [
                    _int_array("pub_ids", batch),
                    _int_array("journal_ids", all_j_ids),
                ],
            )
        )

    df_edges = pd.concat(all_edges, ignore_index=True).drop_duplicates()
    final_nodes = set(df_edges["src"]) | set(df_edges["tgt"])
    log.info(f"  {len(df_edges):,} edges, {len(final_nodes):,} nodes")
    return df_edges, final_nodes, all_j_ids


# ---------------------------------------------------------------------------
# Step 4: Node metadata
# ---------------------------------------------------------------------------
def get_global_node_metadata() -> pd.DataFrame:
    """Metadata for every citation endpoint in the year window.

    The node set is the same as get_global_network_edges, found again in
    BigQuery. No publication id list is sent or written into the query.
    """
    log.info(
        "Fetching metadata for %s-%s (global market, no id list)...",
        YEAR_RANGE[0],
        YEAR_RANGE[1],
    )
    q = f"""
    WITH nodes AS (
      SELECT pc.PublicationId AS PublicationId
      FROM `{AIRAK_DATASET}.PublicationCitation` pc
      JOIN `{AIRAK_DATASET}.Publication` p1 ON pc.PublicationId = p1.PublicationId
      JOIN `{AIRAK_DATASET}.Publication` p2 ON pc.CitedPublicationId = p2.PublicationId
      WHERE p1.PublishedYear BETWEEN {YEAR_RANGE[0]} AND {YEAR_RANGE[1]}
        AND p2.PublishedYear BETWEEN {YEAR_RANGE[0]} AND {YEAR_RANGE[1]}
      UNION DISTINCT
      SELECT pc.CitedPublicationId
      FROM `{AIRAK_DATASET}.PublicationCitation` pc
      JOIN `{AIRAK_DATASET}.Publication` p1 ON pc.PublicationId = p1.PublicationId
      JOIN `{AIRAK_DATASET}.Publication` p2 ON pc.CitedPublicationId = p2.PublicationId
      WHERE p1.PublishedYear BETWEEN {YEAR_RANGE[0]} AND {YEAR_RANGE[1]}
        AND p2.PublishedYear BETWEEN {YEAR_RANGE[0]} AND {YEAR_RANGE[1]}
    )
    SELECT
      p.PublicationId,
      p.PublishedYear,
      j.JournalId,
      j.PublisherId = {FRONTIERS_PUBLISHER_ID} AS IsFrontiers
    FROM nodes n
    JOIN `{AIRAK_DATASET}.Publication` p ON p.PublicationId = n.PublicationId
    LEFT JOIN `{AIRAK_DATASET}.Journal` j ON p.JournalId = j.JournalId
    """
    df_meta = query_df(q)
    n_core = int(df_meta["IsFrontiers"].fillna(False).sum())
    log.info(f"  {len(df_meta):,} nodes ({n_core:,} Frontiers papers)")
    return df_meta.set_index("PublicationId")


def get_node_metadata(
    node_ids: set[int], frontiers_journal_ids: list[int]
) -> pd.DataFrame:
    log.info(f"Fetching metadata for {len(node_ids):,} nodes...")
    ids_list = list(node_ids)
    batch_sz = 20_000
    n_batches = math.ceil(len(ids_list) / batch_sz) or 1
    if frontiers_journal_ids:
        frontiers_sql = "j.JournalId IN UNNEST(@journal_ids)"
    else:
        frontiers_sql = f"j.PublisherId = {FRONTIERS_PUBLISHER_ID}"
    all_meta = []

    for i in range(0, len(ids_list), batch_sz):
        batch = ids_list[i : i + batch_sz]
        log.info(
            "  Metadata batch %s/%s (%s papers)...",
            i // batch_sz + 1,
            n_batches,
            f"{len(batch):,}",
        )
        params = [_int_array("pub_ids", batch)]
        if frontiers_journal_ids:
            params.append(_int_array("journal_ids", frontiers_journal_ids))
        q = f"""
        SELECT
          p.PublicationId,
          p.PublishedYear,
          j.JournalId,
          CASE WHEN {frontiers_sql} THEN TRUE ELSE FALSE END AS IsFrontiers
        FROM `{AIRAK_DATASET}.Publication` p
        LEFT JOIN `{AIRAK_DATASET}.Journal` j ON p.JournalId = j.JournalId
        WHERE p.PublicationId IN UNNEST(@pub_ids)
        """
        all_meta.append(query_df(q, params))

    df_meta = pd.concat(all_meta, ignore_index=True)
    n_core = int(df_meta["IsFrontiers"].sum())
    log.info(f"  {len(df_meta):,} nodes ({n_core:,} Frontiers core)")
    return df_meta.set_index("PublicationId")


# ---------------------------------------------------------------------------
# Step 5a: Temporal decay + self-citation discount
# ---------------------------------------------------------------------------
def apply_edge_weights(
    df_edges: pd.DataFrame, node_lookup: pd.DataFrame
) -> pd.DataFrame:
    log.info("Applying edge weights (temporal decay + self-citation discount)...")
    end_year = YEAR_RANGE[1]

    pub_years = node_lookup["PublishedYear"].fillna(end_year).to_dict()
    pub_journals = node_lookup["JournalId"].to_dict()

    df = df_edges.copy()
    df["tgt_year"] = df["tgt"].map(pub_years).fillna(end_year)
    df["src_journal"] = df["src"].map(pub_journals)
    df["tgt_journal"] = df["tgt"].map(pub_journals)

    # Temporal decay on cited paper age
    df["decay"] = np.exp(-(end_year - df["tgt_year"]) / TEMPORAL_DECAY_TAU).clip(
        lower=0.01
    )

    # Journal self-citation discount
    same_journal = (
        df["src_journal"].notna()
        & df["tgt_journal"].notna()
        & (df["src_journal"] == df["tgt_journal"])
    )
    df["self_factor"] = np.where(same_journal, SELF_CITE_JOURNAL_WEIGHT, 1.0)
    df["weight"] = (df["decay"] * df["self_factor"]).clip(lower=0.01)

    log.info(
        f"  Decay mean={df['decay'].mean():.3f}  |  Self-citations: {same_journal.sum():,}"
    )
    log.info(f"  Combined weight mean={df['weight'].mean():.3f}")
    return df[["src", "tgt", "weight"]]


# ---------------------------------------------------------------------------
# Step 5b: Bibliographic coupling edges
# ---------------------------------------------------------------------------
def get_bc_edges(
    frontiers_pub_ids: set[int], all_journal_ids: set[int]
) -> pd.DataFrame:
    if not ENABLE_BC_EDGES:
        log.info("BC edges disabled (ENABLE_BC_EDGES=false)")
        return pd.DataFrame(columns=["src", "tgt", "weight"])

    log.info(
        f"Computing bibliographic coupling (min shared refs={BC_MIN_SHARED_REFS})..."
    )
    fr_list = list(frontiers_pub_ids)
    batch_sz = 20_000
    n_batches = math.ceil(len(fr_list) / batch_sz) or 1
    all_bc = []

    for i in range(0, len(fr_list), batch_sz):
        batch = fr_list[i : i + batch_sz]
        log.info(
            "  BC batch %s/%s (%s papers)...",
            i // batch_sz + 1,
            n_batches,
            f"{len(batch):,}",
        )
        params = [
            _int_array("pub_ids", batch),
            _int_array("journal_ids", all_journal_ids),
        ]
        q = f"""
        WITH frontiers_refs AS (
          SELECT PublicationId, CitedPublicationId
          FROM `{AIRAK_DATASET}.PublicationCitation`
          WHERE PublicationId IN UNNEST(@pub_ids)
        ),
        network_refs AS (
          SELECT pc.PublicationId, pc.CitedPublicationId
          FROM `{AIRAK_DATASET}.PublicationCitation` pc
          JOIN `{AIRAK_DATASET}.Publication` p ON pc.PublicationId = p.PublicationId
          WHERE p.JournalId IN UNNEST(@journal_ids)
            AND p.PublishedYear BETWEEN {YEAR_RANGE[0]} AND {YEAR_RANGE[1]}
        ),
        ref_counts_fr AS (
          SELECT PublicationId, COUNT(*) AS ref_count
          FROM `{AIRAK_DATASET}.PublicationCitation`
          WHERE PublicationId IN UNNEST(@pub_ids)
          GROUP BY PublicationId
        ),
        ref_counts_net AS (
          SELECT pc.PublicationId, COUNT(*) AS ref_count
          FROM `{AIRAK_DATASET}.PublicationCitation` pc
          JOIN `{AIRAK_DATASET}.Publication` p ON pc.PublicationId = p.PublicationId
          WHERE p.JournalId IN UNNEST(@journal_ids)
            AND p.PublishedYear BETWEEN {YEAR_RANGE[0]} AND {YEAR_RANGE[1]}
          GROUP BY pc.PublicationId
        )
        SELECT
          fr.PublicationId AS src,
          nr.PublicationId AS tgt,
          SAFE_DIVIDE(
            CAST(COUNT(*) AS FLOAT64),
            SQRT(CAST(rc_src.ref_count AS FLOAT64) * CAST(rc_tgt.ref_count AS FLOAT64))
          ) AS weight
        FROM frontiers_refs fr
        JOIN network_refs   nr  ON fr.CitedPublicationId = nr.CitedPublicationId
                                AND fr.PublicationId    != nr.PublicationId
        JOIN ref_counts_fr  rc_src ON rc_src.PublicationId = fr.PublicationId
        JOIN ref_counts_net rc_tgt ON rc_tgt.PublicationId = nr.PublicationId
        GROUP BY fr.PublicationId, nr.PublicationId, rc_src.ref_count, rc_tgt.ref_count
        HAVING COUNT(*) >= {BC_MIN_SHARED_REFS}
        """
        df_bc = query_df(q, params)
        if len(df_bc):
            all_bc.append(df_bc)
        log.info(f"    {len(df_bc):,} BC edges")

    if not all_bc:
        return pd.DataFrame(columns=["src", "tgt", "weight"])

    result = pd.concat(all_bc, ignore_index=True).drop_duplicates(subset=["src", "tgt"])
    result["weight"] = result["weight"].fillna(0).clip(upper=1.0)
    log.info(f"  Total BC edges: {len(result):,}")
    return result[["src", "tgt", "weight"]]


# ---------------------------------------------------------------------------
# Step 5c: Merge direct + BC edge lists
# ---------------------------------------------------------------------------
def merge_edges(df_direct: pd.DataFrame, df_bc: pd.DataFrame) -> pd.DataFrame:
    log.info("Merging direct citation and BC edges...")

    def normalise(df: pd.DataFrame) -> pd.DataFrame:
        mask = df["src"] > df["tgt"]
        out = df.copy()
        out.loc[mask, ["src", "tgt"]] = out.loc[mask, ["tgt", "src"]].values
        return out

    merged = (
        pd.concat([normalise(df_direct), normalise(df_bc)], ignore_index=True)
        .groupby(["src", "tgt"], as_index=False)["weight"]
        .sum()
    )
    merged["weight"] = merged["weight"].clip(upper=2.0)
    log.info(
        f"  Merged: {len(merged):,} edges (mean weight={merged['weight'].mean():.3f})"
    )
    return merged


# Step 6: Upload CWTS tables to BigQuery
# ---------------------------------------------------------------------------
BQ_DEST_PROJECT = "ocean-tech-adv-analytics-c-tfs"
BQ_DEST_DATASET = "raw_citation_network_data"

# pandas_gbq ignores chunksize on the parquet path, and one parquet string
# column cannot pass 2 GiB. Slice first so each load stays under that limit.
_LOAD_CHUNK_ROWS = 250_000


def upload_dataframe(df: pd.DataFrame, table: str) -> None:
    """Replace a BigQuery table, in fixed-size parquet chunks."""
    n = len(df)
    if n == 0:
        pandas_gbq.to_gbq(df, table, project_id=BQ_DEST_PROJECT, if_exists="replace")
        return
    parts = math.ceil(n / _LOAD_CHUNK_ROWS)
    log.info(
        "  %s: uploading %s rows in %s chunks of %s",
        table,
        f"{n:,}",
        parts,
        f"{_LOAD_CHUNK_ROWS:,}",
    )
    for part, start in enumerate(range(0, n, _LOAD_CHUNK_ROWS), start=1):
        pandas_gbq.to_gbq(
            df.iloc[start : start + _LOAD_CHUNK_ROWS],
            table,
            project_id=BQ_DEST_PROJECT,
            if_exists="replace" if start == 0 else "append",
        )
        log.info(
            "  %s: chunk %s/%s (%s rows)",
            table,
            part,
            parts,
            f"{min(_LOAD_CHUNK_ROWS, n - start):,}",
        )


# ---------------------------------------------------------------------------
# Step 6: Upload CWTS tables to BigQuery (no lasting local data files)
# ---------------------------------------------------------------------------
def materialize_pub_metadata(id_map: pd.DataFrame, timestamp: str) -> None:
    """Write pub_metadata from the id map joined to Publication and Journal.

    int_id is the only value that does not already exist in BigQuery. Title,
    journal, date, and the Frontiers flag are filled in by the query, so the
    text columns never pass through a Parquet upload.
    """
    map_table = f"{BQ_DEST_DATASET}.pub_id_map_{timestamp}"
    meta_table = f"{BQ_DEST_DATASET}.pub_metadata_raw_{timestamp}"
    upload_dataframe(id_map, map_table)

    if NETWORK_MODE != "global" and JOURNAL_IDS_OVERRIDE:
        journal_ids = [
            int(part.strip())
            for part in JOURNAL_IDS_OVERRIDE.split(",")
            if part.strip()
        ]
        frontiers_expr = "j.JournalId IN UNNEST(@journal_ids)"
        params = [_int_array("journal_ids", journal_ids)]
    else:
        frontiers_expr = f"j.PublisherId = {FRONTIERS_PUBLISHER_ID}"
        params = []

    sql = f"""
    CREATE OR REPLACE TABLE `{BQ_PROJECT}.{meta_table}` AS
    SELECT
      m.int_id,
      m.pub_id,
      IF({frontiers_expr}, 1, 0) AS is_frontiers,
      TRIM(REPLACE(
        COALESCE(NULLIF(j.DisplayName, ''), CAST(j.JournalId AS STRING), ''),
        CHR(9), ' '
      )) AS journal,
      COALESCE(
        NULLIF(TRIM(COALESCE(
          CAST(p.PublishedDate AS STRING),
          CAST(p.PublishedYear AS STRING),
          ''
        )), ''),
        '0000-01-01'
      ) AS date,
      TRIM(REPLACE(REPLACE(COALESCE(p.Title, ''), CHR(9), ' '), CHR(10), ' ')) AS title
    FROM `{BQ_PROJECT}.{map_table}` m
    LEFT JOIN `{AIRAK_DATASET}.Publication` p ON p.PublicationId = m.pub_id
    LEFT JOIN `{AIRAK_DATASET}.Journal` j ON p.JournalId = j.JournalId
    """
    client = bq_client()
    try:
        job_config = bigquery.QueryJobConfig(query_parameters=params) if params else None
        client.query(sql, job_config=job_config, location="EU").result()
        counts = list(
            client.query(
                f"""
                SELECT COUNT(*) AS n, SUM(is_frontiers) AS n_frontiers
                FROM `{BQ_PROJECT}.{meta_table}`
                """,
                location="EU",
            ).result()
        )[0]
    finally:
        client.delete_table(f"{BQ_PROJECT}.{map_table}", not_found_ok=True)
    log.info(
        "  pub_metadata    : %s rows (%s Frontiers), built in BigQuery",
        f"{counts.n:,}",
        f"{int(counts.n_frontiers or 0):,}",
    )
    log.info(f"  → BigQuery: {meta_table}")


def materialize_global_network() -> tuple[int, int, int]:
    """Build the global-market tables in BigQuery.

    The node ids, titles, and citation links never come down to Python.
    int_id is ROW_NUMBER() of the sorted publication id, which is the same
    order write_cwts_files used. Returns (nodes, directed edges, link rows).
    """
    if ENABLE_EDGE_WEIGHTS and TEMPORAL_DECAY_TAU <= 0:
        raise SystemExit("TEMPORAL_DECAY_TAU must be positive")

    pubs_table = f"{BQ_DEST_DATASET}.pubs_raw_{RUN_TIMESTAMP}"
    links_table = f"{BQ_DEST_DATASET}.cit_links_raw_{RUN_TIMESTAMP}"
    meta_table = f"{BQ_DEST_DATASET}.pub_metadata_raw_{RUN_TIMESTAMP}"
    map_table = f"{BQ_DEST_DATASET}.pub_id_map_{RUN_TIMESTAMP}"
    frontiers_expr = f"j.PublisherId = {FRONTIERS_PUBLISHER_ID}"
    if ENABLE_EDGE_WEIGHTS:
        weight_expr = """
          GREATEST(
            0.01,
            GREATEST(
              0.01,
              EXP(-(@end_year - COALESCE(p_tgt.PublishedYear, @end_year)) / @tau)
            ) * IF(
              p_src.JournalId IS NOT NULL
              AND p_tgt.JournalId IS NOT NULL
              AND p_src.JournalId = p_tgt.JournalId,
              @self_weight,
              1.0
            )
          )
        """
    else:
        weight_expr = "1.0"

    sql = f"""
    CREATE TEMP TABLE edges AS
    SELECT DISTINCT pc.PublicationId AS src, pc.CitedPublicationId AS tgt
    FROM `{AIRAK_DATASET}.PublicationCitation` pc
    JOIN `{AIRAK_DATASET}.Publication` p1 ON pc.PublicationId = p1.PublicationId
    JOIN `{AIRAK_DATASET}.Publication` p2 ON pc.CitedPublicationId = p2.PublicationId
    WHERE p1.PublishedYear BETWEEN @start_year AND @end_year
      AND p2.PublishedYear BETWEEN @start_year AND @end_year;

    CREATE OR REPLACE TABLE `{BQ_PROJECT}.{map_table}` AS
    SELECT
      pub_id,
      ROW_NUMBER() OVER (ORDER BY pub_id) - 1 AS int_id
    FROM (
      SELECT src AS pub_id FROM edges
      UNION DISTINCT
      SELECT tgt AS pub_id FROM edges
    );

    CREATE OR REPLACE TABLE `{BQ_PROJECT}.{pubs_table}` AS
    SELECT int_id, CAST(1 AS INT64) AS core_pub
    FROM `{BQ_PROJECT}.{map_table}`;

    CREATE OR REPLACE TABLE `{BQ_PROJECT}.{links_table}` AS
    WITH weighted AS (
      SELECT
        s.int_id AS src_int,
        t.int_id AS tgt_int,
        {weight_expr} AS weight
      FROM edges e
      JOIN `{BQ_PROJECT}.{map_table}` s ON e.src = s.pub_id
      JOIN `{BQ_PROJECT}.{map_table}` t ON e.tgt = t.pub_id
      JOIN `{AIRAK_DATASET}.Publication` p_src ON e.src = p_src.PublicationId
      JOIN `{AIRAK_DATASET}.Publication` p_tgt ON e.tgt = p_tgt.PublicationId
    ),
    undirected AS (
      SELECT
        IF(src_int < tgt_int, src_int, tgt_int) AS lo,
        IF(src_int < tgt_int, tgt_int, src_int) AS hi,
        SUM(weight) AS weight
      FROM weighted
      WHERE src_int != tgt_int
      GROUP BY lo, hi
    )
    SELECT lo AS int_id1, hi AS int_id2, weight FROM undirected
    UNION ALL
    SELECT hi AS int_id1, lo AS int_id2, weight FROM undirected;

    CREATE OR REPLACE TABLE `{BQ_PROJECT}.{meta_table}` AS
    SELECT
      m.int_id,
      m.pub_id,
      IF({frontiers_expr}, 1, 0) AS is_frontiers,
      TRIM(REPLACE(
        COALESCE(NULLIF(j.DisplayName, ''), CAST(j.JournalId AS STRING), ''),
        CHR(9), ' '
      )) AS journal,
      COALESCE(
        NULLIF(TRIM(COALESCE(
          CAST(p.PublishedDate AS STRING),
          CAST(p.PublishedYear AS STRING),
          ''
        )), ''),
        '0000-01-01'
      ) AS date,
      TRIM(REPLACE(REPLACE(COALESCE(p.Title, ''), CHR(9), ' '), CHR(10), ' ')) AS title
    FROM `{BQ_PROJECT}.{map_table}` m
    LEFT JOIN `{AIRAK_DATASET}.Publication` p ON p.PublicationId = m.pub_id
    LEFT JOIN `{AIRAK_DATASET}.Journal` j ON p.JournalId = j.JournalId;

    SELECT
      (SELECT COUNT(*) FROM `{BQ_PROJECT}.{map_table}`) AS n_nodes,
      (SELECT COUNT(*) FROM edges) AS n_edges,
      (SELECT COUNT(*) FROM `{BQ_PROJECT}.{links_table}`) AS n_links,
      (SELECT SUM(is_frontiers) FROM `{BQ_PROJECT}.{meta_table}`) AS n_frontiers;
    """
    log.info(
        "Building the global market in BigQuery for %s-%s "
        "(nodes, metadata, and citation links)...",
        YEAR_RANGE[0],
        YEAR_RANGE[1],
    )
    client = bq_client()
    job_config = bigquery.QueryJobConfig(
        query_parameters=[
            bigquery.ScalarQueryParameter("start_year", "INT64", START_YEAR),
            bigquery.ScalarQueryParameter("end_year", "INT64", END_YEAR),
            bigquery.ScalarQueryParameter("tau", "FLOAT64", TEMPORAL_DECAY_TAU),
            bigquery.ScalarQueryParameter(
                "self_weight", "FLOAT64", SELF_CITE_JOURNAL_WEIGHT
            ),
        ]
    )
    try:
        counts = list(client.query(sql, job_config=job_config, location="EU").result())[0]
    finally:
        client.delete_table(f"{BQ_PROJECT}.{map_table}", not_found_ok=True)

    n_nodes = int(counts.n_nodes or 0)
    n_edges = int(counts.n_edges or 0)
    n_links = int(counts.n_links or 0)
    if n_nodes == 0 or n_links == 0:
        raise SystemExit("Global export wrote no nodes or no citation links")
    log.info(
        "  pubs            : %s rows (%s Frontiers)",
        f"{n_nodes:,}",
        f"{int(counts.n_frontiers or 0):,}",
    )
    log.info("  pub_metadata    : %s rows, built in BigQuery", f"{n_nodes:,}")
    log.info(
        "  cit_links       : %s rows (%s directed edges, both directions stored)",
        f"{n_links:,}",
        f"{n_edges:,}",
    )
    log.info("  → BigQuery: %s", pubs_table)
    log.info("  → BigQuery: %s", meta_table)
    log.info("  → BigQuery: %s", links_table)
    return n_nodes, n_edges, n_links


def write_cwts_files(
    df_edges: pd.DataFrame,
    final_nodes: set[int],
    node_lookup: pd.DataFrame,
    upload_to_bq: bool = True,
) -> None:
    """
    Build CWTS tables and upload them to BigQuery.

    Returns:
      None
    """
    sorted_pids = sorted(final_nodes)
    pid_to_int = {pid: i for i, pid in enumerate(sorted_pids)}
    timestamp = RUN_TIMESTAMP

    log.info(f"Building CWTS tables for BigQuery  ({len(sorted_pids):,} nodes)...")

    # 1. pubs
    pubs_df = pd.DataFrame(
        {
            "int_id": np.arange(len(sorted_pids), dtype="int64"),
            "core_pub": np.int64(1),
        }
    )
    if "IsFrontiers" in node_lookup.columns:
        n_core = int(
            node_lookup["IsFrontiers"].reindex(sorted_pids).fillna(False).sum()
        )
    else:
        n_core = 0
    log.info(f"  pubs            : {len(pubs_df):,} rows  ({n_core:,} Frontiers)")

    if upload_to_bq:
        upload_dataframe(pubs_df, f"{BQ_DEST_DATASET}.pubs_raw_{timestamp}")
        log.info(f"  → BigQuery: {BQ_DEST_DATASET}.pubs_raw_{timestamp}")

    # 2. pub_metadata — id map only. Title, journal, and date stay in BigQuery.
    if upload_to_bq:
        id_map = pd.DataFrame(
            {
                "int_id": np.arange(len(sorted_pids), dtype="int64"),
                "pub_id": np.asarray(sorted_pids, dtype="int64"),
            }
        )
        materialize_pub_metadata(id_map, timestamp)

    # 3. cit_links
    df = df_edges.copy()
    df["src_int"] = df["src"].map(pid_to_int)
    df["tgt_int"] = df["tgt"].map(pid_to_int)
    df = df.dropna(subset=["src_int", "tgt_int"])
    df[["src_int", "tgt_int"]] = df[["src_int", "tgt_int"]].astype(int)

    # Dedupe undirected pairs (src < tgt), sum weights
    swap = df["src_int"] > df["tgt_int"]
    df.loc[swap, ["src_int", "tgt_int"]] = df.loc[swap, ["tgt_int", "src_int"]].values
    df = df[df["src_int"] != df["tgt_int"]]
    df = df.groupby(["src_int", "tgt_int"], as_index=False)["weight"].sum()

    # Both directions (A→B and B→A)
    df_rev = df.rename(columns={"src_int": "tgt_int", "tgt_int": "src_int"})
    cit_links_df = (
        pd.concat([df, df_rev[["src_int", "tgt_int", "weight"]]], ignore_index=True)
        .sort_values(["src_int", "tgt_int"])
        .reset_index(drop=True)
    )
    log.info(
        f"  cit_links       : {len(cit_links_df):,} rows  ({len(df):,} unique × 2 directions)"
    )

    if upload_to_bq:
        cit_links_bq = cit_links_df.rename(
            columns={"src_int": "int_id1", "tgt_int": "int_id2"}
        )
        upload_dataframe(
            cit_links_bq, f"{BQ_DEST_DATASET}.cit_links_raw_{timestamp}"
        )
        log.info(f"  → BigQuery: {BQ_DEST_DATASET}.cit_links_raw_{timestamp}")

    return None


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    try:
        log.info("=" * 60)
        log.info("CWTS Export — Edge Weight Builder")
        log.info(
            f"  Mode: {NETWORK_MODE.upper()}  |  Years: {YEAR_RANGE[0]}-{YEAR_RANGE[1]}"
        )
        log.info(f"  Edge weights: {'ON' if ENABLE_EDGE_WEIGHTS else 'OFF'}")
        log.info("=" * 60)

        journal_ids: list[int] = []
        frontiers_pub_ids: set[int] = set()
        all_journal_ids: set[int] = set()
        bc_enabled = ENABLE_BC_EDGES

        if NETWORK_MODE == "global":
            log.info(
                "Market: global (every publication in the year window, no journal filter)"
            )
            # No bounded journal set in global mode — BC's `JournalId IN (...)`
            # filter would be meaningless and the cross-join would explode.
            if bc_enabled:
                log.warning(
                    "Global market: disabling bibliographic-coupling edges "
                    "(no journal scope; query would be unbounded)."
                )
                bc_enabled = False
            n_nodes, n_edges, _n_links = materialize_global_network()
        else:
            if not JOURNAL_IDS_OVERRIDE:
                raise SystemExit(
                    "ego and full need JOURNAL_IDS. "
                    "Leave it unset and use NETWORK_MODE=global for the global market."
                )
            journal_ids = [
                int(x.strip()) for x in JOURNAL_IDS_OVERRIDE.split(",") if x.strip()
            ]
            log.info("Journal filter: %s journals", f"{len(journal_ids):,}")
            frontiers_pub_ids = get_frontiers_pub_ids(journal_ids)
            all_journal_ids = set(journal_ids)
            if NETWORK_MODE == "full":
                df_edges, final_nodes, all_journal_ids = get_full_network_edges(
                    frontiers_pub_ids, journal_ids
                )
            else:
                df_edges, final_nodes = get_ego_network_edges(frontiers_pub_ids)

            # Seed papers with no citation edge never appear as endpoints.
            # Keep them as nodes so they get an int_id. Do not invent edges;
            # Leiden still drops isolates when largest_component_only is true.
            isolated = frontiers_pub_ids - final_nodes
            if isolated:
                log.info(
                    "Including %s seed papers with no citation edges",
                    f"{len(isolated):,}",
                )
            final_nodes = final_nodes | frontiers_pub_ids

            # Step 4: Node metadata (year + journal — needed for weights).
            node_lookup = get_node_metadata(final_nodes, journal_ids)

            # Step 5: Edge weights
            if ENABLE_EDGE_WEIGHTS:
                df_edges = apply_edge_weights(df_edges, node_lookup)
                df_bc = get_bc_edges(frontiers_pub_ids, all_journal_ids)
                if len(df_bc):
                    df_edges = merge_edges(df_edges, df_bc)
            else:
                log.info("Edge weighting disabled — using weight=1.0")
                df_edges["weight"] = 1.0

            # Step 6: Upload tables to BigQuery (no lasting local data files)
            write_cwts_files(df_edges, final_nodes, node_lookup)
            n_nodes = len(final_nodes)
            n_edges = len(df_edges)

        # Step 7: Save run metadata to BigQuery for dashboards
        import json

        metadata_row = {
            "run_timestamp": RUN_TIMESTAMP,
            "generated_utc": datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC"),
            "bq_source_project": BQ_PROJECT,
            "bq_source_dataset": AIRAK_DATASET,
            "network_mode": NETWORK_MODE,
            "start_year": START_YEAR,
            "end_year": END_YEAR,
            "top_n_journals": 0,
            "journal_ids": json.dumps(journal_ids),
            "edge_weighting_enabled": ENABLE_EDGE_WEIGHTS,
            "temporal_decay_tau": TEMPORAL_DECAY_TAU,
            "self_cite_journal_weight": SELF_CITE_JOURNAL_WEIGHT,
            "bc_edges_enabled": bc_enabled,
            "bc_min_shared_refs": BC_MIN_SHARED_REFS,
            "total_nodes": n_nodes,
            "total_edges": n_edges,
        }
        metadata_df = pd.DataFrame([metadata_row])
        upload_dataframe(
            metadata_df, f"{BQ_DEST_DATASET}.run_metadata_{RUN_TIMESTAMP}"
        )
        log.info(f"  → BigQuery: {BQ_DEST_DATASET}.run_metadata_{RUN_TIMESTAMP}")

    except Exception as e:
        log.exception("An error occurred during execution of the CWTS export:")
        raise e
    log.info("Done!!!!")


if __name__ == "__main__":
    main()

"""
CWTS Leiden classification: read pubs/cit_links from BigQuery, run the Java jar,
upload classification_raw_{timestamp}.

Timestamp resolution (first match wins):
  1. env RUN_TIMESTAMP  — set by main.py (-t / --export / --leiden)
  2. DATA_TIMESTAMP below — edit this to cluster a specific existing export
     when running the script directly

    python src/subprocess_leiden.py
    python main.py --leiden -t 20260818_090851
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

from google.cloud import bigquery, storage

# Edit this when running Leiden alone on a specific export (ignored if
# RUN_TIMESTAMP is set in the environment / by main).
DATA_TIMESTAMP = "20260818_090851"  # global run 2023-2026

# --- Parameters ---
# paper is the default. Set NETWORK_ENTITY=person to use the person block.
# Edit the numbers in that block; they are not copied from the paper block.
run_type = (os.environ.get("NETWORK_ENTITY") or "paper").strip().lower()
if run_type == "person":
    seeded_person_run = bool(
        (os.environ.get("PERSON_SEED_AUTHOR_IDS") or "").strip()
        or (os.environ.get("PERSON_SEED_COUNTRIES") or "").strip()
    )
    params = {
        # A seeded run may contain a separate field around each seed. Retaining
        # every component guarantees that no requested seed is discarded.
        "largest_component_only": "false" if seeded_person_run else "true",
        "iterations": "1000",
        "micro_resolution": "6e-5",
        "micro_min_cluster_size": "500",
        "meso_resolution": "1e-5",
        "meso_min_cluster_size": "1000",
        # Author graph is ~21x smaller than the paper graph. 2e-7 found 2
        # macros and the 100000 minimum left 1. 4e-6 and 5000 scale those
        # paper macro settings so this run can land near the paper's 19 macros.
        "macro_resolution": "2e-6",
        "macro_min_cluster_size": "5000",
    }
elif run_type == "paper":
    params = {
        "largest_component_only": "true",
        "iterations": "1000",
        "micro_resolution": "1e-5",
        "micro_min_cluster_size": "500",
        "meso_resolution": "2e-6",
        "meso_min_cluster_size": "5000",
        "macro_resolution": "2e-7",
        "macro_min_cluster_size": "100000",
    }
else:
    raise SystemExit(f"NETWORK_ENTITY must be paper or person, got {run_type!r}")

run_timestamp = (os.environ.get("RUN_TIMESTAMP") or "").strip() or DATA_TIMESTAMP

# -- logging setup --
LOG_DIR = Path(
    r"C:\Users\sophie.wilson\Documents\scope_drift_outputs\logs\subprocess_leiden"
)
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
            LOG_DIR / f"subprocess_leiden_{run_type}_{run_timestamp}.log",
            mode="w",
            encoding="utf-8",
        ),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger(__name__)
log.info("CWTS Publication Classification Run")
log.info("=" * 50)
log.info("Timestamp : %s", run_timestamp)
log.info("Run type : %s", run_type)
log.info("Parameters")
log.info("-" * 30)
for k, v in params.items():
    log.info("  %-26s: %s", k, v)

# --- Source: BigQuery tables written by cwts_export.py or person_network_export.py ---
BQ_PROJECT = os.environ.get("BQ_PROJECT", "ocean-tech-adv-analytics-c-tfs")
if run_type == "person":
    BQ_DATASET = "raw_citation_network_data_person"
    table_mark = "_person_"
else:
    BQ_DATASET = os.environ.get("BQ_DATASET", "raw_citation_network_data")
    table_mark = "_"
pubs_table = f"pubs_raw{table_mark}{run_timestamp}"
links_table = f"cit_links_raw{table_mark}{run_timestamp}"
class_table = f"classification_raw{table_mark}{run_timestamp}"

log.info("  BQ_PROJECT              : %s", BQ_PROJECT)
log.info("  BQ_DATASET              : %s", BQ_DATASET)
log.info("  PUBS_TABLE              : %s", pubs_table)
log.info("  LINKS_TABLE             : %s", links_table)

client = bigquery.Client(project=BQ_PROJECT)
# EU dataset exports only to an EU bucket. Created on first use when unset.
EXPORT_BUCKET = (
    os.environ.get("LEIDEN_EXPORT_BUCKET") or f"{BQ_PROJECT}-leiden-export"
).strip()


def export_bucket() -> storage.Bucket:
    """Bucket that receives the jar's input files. BigQuery writes them; we only copy."""
    storage_client = storage.Client(project=BQ_PROJECT)
    bucket = storage_client.bucket(EXPORT_BUCKET)
    if bucket.exists():
        return bucket
    log.info("Creating export bucket gs://%s (EU)", EXPORT_BUCKET)
    return storage_client.create_bucket(bucket, location="EU")


def export_query_to_file(sql: str, dest: str, prefix: str) -> int:
    """EXPORT DATA to Cloud Storage, then concatenate the shards into one local file."""
    bucket = export_bucket()
    folder = f"scope-drift/{run_type}/{run_timestamp}/{prefix}"
    uri = f"gs://{bucket.name}/{folder}/*.tsv"
    export_sql = f"""
    EXPORT DATA OPTIONS (
      uri = '{uri}',
      format = 'CSV',
      overwrite = true,
      header = false,
      field_delimiter = '\\t'
    ) AS
    {sql}
    """
    log.info("Exporting %s", uri)
    client.query(export_sql, location="EU").result()
    blobs = sorted(bucket.list_blobs(prefix=f"{folder}/"), key=lambda blob: blob.name)
    if not blobs:
        raise SystemExit(f"BigQuery export wrote no files to {uri}")
    rows = 0
    with open(dest, "wb") as handle:
        for blob in blobs:
            log.info("  copying gs://%s/%s", bucket.name, blob.name)
            with blob.open("rb") as src:
                while True:
                    chunk = src.read(8 * 1024 * 1024)
                    if not chunk:
                        break
                    handle.write(chunk)
                    rows += chunk.count(b"\n")
            blob.delete()
    log.info("  %s rows written to %s", f"{rows:,}", dest)
    return rows


def classification_ids_collapsed(path: str) -> bool:
    """True when a multi-row file has only one publication id."""
    seen: set[str] = set()
    rows = 0
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            rows += 1
            seen.add(line.split("\t", 1)[0].strip())
            if len(seen) > 1:
                return False
    return rows > 1


def load_classification(path: str) -> None:
    """One load job of the file the jar wrote. The file is not read into pandas."""
    table_id = f"{BQ_PROJECT}.{BQ_DATASET}.{class_table}"
    job_config = bigquery.LoadJobConfig(
        source_format=bigquery.SourceFormat.CSV,
        field_delimiter="\t",
        write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
        schema=[
            bigquery.SchemaField("int_id", "INTEGER"),
            bigquery.SchemaField("micro", "INTEGER"),
            bigquery.SchemaField("meso", "INTEGER"),
            bigquery.SchemaField("macro", "INTEGER"),
        ],
    )
    with open(path, "rb") as handle:
        client.load_table_from_file(
            handle, table_id, job_config=job_config, location="EU"
        ).result()
    log.info("  → BigQuery: %s.%s", BQ_DATASET, class_table)


def java_bin() -> str:
    """Path to java. The Batch Python image does not ship a JRE."""
    override = (os.environ.get("JAVA_BIN") or "").strip()
    if override:
        return override
    found = shutil.which("java")
    if found:
        return found
    apt = shutil.which("apt-get")
    if not apt:
        raise SystemExit(
            "java is not installed and apt-get is not available. "
            "Install a JRE on the image or set JAVA_BIN."
        )
    log.info("java not found; installing openjdk-17-jre-headless")
    env = os.environ.copy()
    env["DEBIAN_FRONTEND"] = "noninteractive"
    subprocess.run([apt, "update"], check=True, env=env)
    subprocess.run(
        [apt, "install", "-y", "openjdk-17-jre-headless"], check=True, env=env
    )
    found = shutil.which("java")
    if not found:
        raise SystemExit("openjdk-17-jre-headless installed but java is still not on PATH")
    return found


def java_heap() -> str:
    """Heap for the jar. Leave RAM for the OS, or honour JAVA_XMX (for example 700g)."""
    override = (os.environ.get("JAVA_XMX") or "").strip()
    if override:
        return override if override.startswith("-Xmx") else f"-Xmx{override}"
    if sys.platform.startswith("linux"):
        try:
            mem_kb = 0
            for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
                if line.startswith("MemTotal:"):
                    mem_kb = int(line.split()[1])
                    break
            # The file cache is reclaimable. Keep 16 GB for the OS.
            heap_gb = max(8, (mem_kb // 1024 // 1024) - 16)
            return f"-Xmx{heap_gb}g"
        except (OSError, ValueError):
            pass
    return "-Xmx350g"


# --- Plain text files for the CWTS jar (cleaned up after upload) ---
# Per-entity, per-run directory: a paper and a person Leiden can then run
# at the same time under one run id without overwriting each other.
INPUT_DIR = f"leiden_input_{run_type}_{run_timestamp}"
os.makedirs(INPUT_DIR, exist_ok=True)
pubs_path = os.path.join(INPUT_DIR, "pubs.txt")
cit_links_path = os.path.join(INPUT_DIR, "cit_links.txt")
classification_path = os.path.join(INPUT_DIR, "classification.txt")

export_query_to_file(
    f"SELECT int_id, core_pub FROM `{BQ_PROJECT}.{BQ_DATASET}.{pubs_table}`",
    pubs_path,
    "pubs",
)
export_query_to_file(
    f"SELECT int_id1, int_id2, weight FROM `{BQ_PROJECT}.{BQ_DATASET}.{links_table}`",
    cit_links_path,
    "cit_links",
)
log.info("temp files created for leiden")

jar_path = Path(__file__).resolve().parent / "publicationclassification.jar"
if not jar_path.exists():
    raise SystemExit(f"Missing CWTS jar: {jar_path}")

heap = java_heap()
java = java_bin()
log.info("Java heap: %s", heap)
log.info("Java binary: %s", java)
result = subprocess.run(
    [
        java,
        heap,
        "-cp",
        str(jar_path),
        "nl.cwts.publicationclassification.run.PublicationClassificationCreator",
        pubs_path,
        cit_links_path,
        classification_path,
        params["largest_component_only"],
        params["iterations"],
        params["micro_resolution"],
        params["micro_min_cluster_size"],
        params["meso_resolution"],
        params["meso_min_cluster_size"],
        params["macro_resolution"],
        params["macro_min_cluster_size"],
    ],
    capture_output=True,
    text=True,
)
log.info("Leiden jar finished (return code %s)", result.returncode)

if result.stdout:
    log.info("stdout: %s", result.stdout)
if result.stderr:
    log.error("stderr: %s", result.stderr)
if result.returncode != 0:
    shutil.rmtree(INPUT_DIR, ignore_errors=True)
    raise SystemExit(f"Leiden failed with return code {result.returncode}")

if classification_ids_collapsed(classification_path):
    preview = Path(classification_path).read_text(encoding="utf-8")[:500]
    log.error("Classification file does not contain publication ids:\n%s", preview)
    raise SystemExit(
        "Classification publication ids collapsed to one value. "
        "The file was left in leiden_input and was not uploaded."
    )

print(f"Log written to: {LOG_DIR}")
load_classification(classification_path)
print(f"  → BigQuery: {BQ_DATASET}.{class_table}")

shutil.rmtree(INPUT_DIR, ignore_errors=True)
log.info("leiden_input files removed")
log.info("Script finished successfully")

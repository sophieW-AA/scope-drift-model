"""
Scope drift pipeline orchestrator.

Default (no flags): a new network export, then Leiden, taxonomy naming,
scope scoring to BigQuery, the journal-opportunities mapper for that run,
and the clean data push to leiden_output last.
HTML dashboards are off unless --html is passed. No PDFs are produced.
Pass --timestamp to reuse an existing BigQuery export instead of building
a new network (or --export with -t to force a new network under that id).

Optional: --gt (GT map). Use --skip-leiden to reuse an existing
classification_raw_{timestamp}.

Examples:
  # Reuse export + classification (skip re-clustering)
  python main.py --timestamp 20260721_122750 --skip-leiden
  python main.py -t 20260721_122750 --skip-leiden --gt

  # New export (Leiden runs by default), then the rest
  python main.py --export --start-year 2025 --end-year 2026 --network-mode ego
  python main.py --export -t 20260828_120000 --start-year 2023 --end-year 2026

  # Re-cluster an existing export, then dashboards
  python main.py -t 20260828_120000

  # Quarterly update: copy the previous run, add papers through its end year,
  # keep its community labels, and reuse its LLM verdicts.
  python main.py -t 20260827_081311 --skip-leiden --citation-enrichment
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parent

def load_dotenv(path: Path) -> None:
    # .env wins over the launching shell: a stale OPENAI_API_KEY left in a
    # terminal session used to shadow the real key and 401 every LLM call.
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export ") :].strip()
        os.environ[key] = value.strip().strip('"').strip("'")


def run_step(
    name: str, script: Path, env: dict[str, str], extra_args: list[str] | None = None
) -> None:
    if not script.exists():
        raise SystemExit(f"[{name}] missing script: {script}")
    cmd = [sys.executable, str(script), *(extra_args or [])]
    print(f"\n{'=' * 60}")
    print(f"[{name}] {' '.join(cmd)}")
    print(f"{'=' * 60}\n", flush=True)
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(REPO),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
    except OSError as exc:
        raise SystemExit(f"[{name}] could not start: {exc}") from exc
    tail: deque[str] = deque(maxlen=40)
    assert proc.stdout is not None
    for line in proc.stdout:
        sys.stdout.write(line)
        sys.stdout.flush()
        stored = line.rstrip("\n")
        if len(stored) > 500:
            stored = stored[:500] + " …"
        tail.append(stored)
    returncode = proc.wait()
    if returncode != 0:
        reason = "\n".join(tail).strip() or "(no output)"
        raise SystemExit(
            f"[{name}] failed with exit code {returncode}\n\nLast output:\n{reason}"
        )
    print(f"\n[{name}] OK", flush=True)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=(
            "Run the scope-drift pipeline. With no flags this builds a new "
            "network, then Leiden, taxonomy, scope, and the clean data push. "
            "Pass --timestamp to reuse an existing export. "
            "Use --skip-leiden to reuse clusters."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument(
        "-t",
        "--timestamp",
        default=os.environ.get("RUN_TIMESTAMP", ""),
        help=(
            "BigQuery / cwts run id to build outputs from. "
            "Omit it for a new network export under a fresh run id."
        ),
    )
    p.add_argument(
        "--cluster-level", default="macro", choices=["micro", "meso", "macro"]
    )
    p.add_argument(
        "--journals",
        default="",
        help=(
            "Comma-separated journal names for the scope step. "
            "Omit this for a global-market run (no journal list)."
        ),
    )
    p.add_argument(
        "--journals-file",
        default="",
        help="Text file of journal names, one per line. Overrides --journals.",
    )
    p.add_argument(
        "--start-year",
        default="",
        help=(
            "First publication year. Used with --export. "
            "Default: 5 years before the current year (rolling)."
        ),
    )
    p.add_argument(
        "--end-year",
        default="",
        help=(
            "Last publication year. Export defaults to the current year "
            "when this is omitted (rolling, 5 years after --start-year). "
            "Citation enrichment defaults to the source run's end year, and this "
            "flag is how you extend that year."
        ),
    )
    p.add_argument(
        "--network-mode",
        default="global",
        choices=["ego", "full", "global"],
        help=(
            "Network mode (default: global market — every citation in the year "
            "window, no journal filter). Paper export also accepts ego and "
            "full, which need JOURNAL_IDS. Person export: global is the "
            "global market; pass full for a journal window (also needs JOURNAL_IDS)."
        ),
    )
    p.add_argument(
        "--first-last-only",
        action="store_true",
        help=(
            "Person export only. Drop middle authors, so links join a first or "
            "last author to a first or last author. A sole author counts as both."
        ),
    )
    p.add_argument(
        "--person-seed-author-ids",
        default="",
        help=(
            "Comma-separated AIRAK AuthorIds. A person export becomes a seeded "
            "citation-neighbourhood network and always keeps these authors."
        ),
    )
    p.add_argument(
        "--person-citation-hops",
        type=int,
        default=2,
        choices=[1, 2, 3],
        help=(
            "Citation hops around the starting papers. Each hop adds papers "
            "cited by the current set and papers that cite it."
        ),
    )
    p.add_argument(
        "--person-seed-all-years",
        action="store_true",
        help=(
            "Person seed export only. Keep every paper by the seed authors, "
            "then walk --person-citation-hops with no year cutoff. "
            "--end-year is only the decay reference."
        ),
    )
    p.add_argument(
        "--person-seed-countries",
        default="",
        help=(
            "Comma-separated ISO alpha-3 country codes, such as BEL,USA,ESP,ITA. "
            "A person export starts from papers with an organization in those "
            "countries, then expands by --person-citation-hops. All authors are "
            "kept unless --first-last-only is also set."
        ),
    )
    p.add_argument(
        "--network-entity",
        default="paper",
        choices=["paper", "person", "both"],
        help=(
            "paper uses the paper Leiden block. "
            "person uses the person Leiden block, then deterministic taxonomy "
            "labelling and scope community profiles (no LLM). "
            "both runs the paper and person pipelines at the same time, as two "
            "child processes under one run id; each exports by default when no "
            "timestamp is given, and all outputs write to BigQuery."
        ),
    )

    p.add_argument(
        "--export",
        action="store_true",
        help=(
            "Run the network export first (slow). This is the default when "
            "no --timestamp is given; with -t it forces a new network under "
            "that run id. Without it and with -t, the existing export is reused."
        ),
    )
    p.add_argument(
        "--gt",
        action="store_true",
        help="Build GT network map after dashboards (needs local truth ODS).",
    )
    p.add_argument(
        "--skip-leiden",
        action="store_true",
        help="Skip clustering; reuse existing classification_raw_{timestamp}.",
    )
    p.add_argument(
        "--citation-enrichment",
        action="store_true",
        help=(
            "Copy this run and place new Frontiers papers into the existing "
            "communities by the papers they cite. Papers with fewer than two "
            "in-network citations are then placed by taxonomy. Does not "
            "re-cluster. Off unless this flag is set. Later steps use the copy."
        ),
    )
    p.add_argument(
        "--citation-dest",
        default="",
        help=(
            "Run id for the citation-enrichment copy. "
            "Default: a new timestamp. The source run is left as it is."
        ),
    )
    p.add_argument(
        "--taxonomy-enrichment",
        action="store_true",
        help=(
            "After Leiden, assign uncited Frontiers papers into "
            "classification_raw using taxonomy v6. Off unless this flag is set."
        ),
    )
    p.add_argument(
        "--skip-taxonomy-enrichment",
        action="store_true",
        help="Do not run taxonomy assignment even if --taxonomy-enrichment is set.",
    )
    p.add_argument("--skip-taxonomy", action="store_true")
    p.add_argument("--skip-dashboard", action="store_true")
    p.add_argument(
        "--skip-opportunities",
        action="store_true",
        help="Skip the journal-opportunities step (runs by default after the clean data push).",
    )
    p.add_argument(
        "--skip-disambiguation",
        action="store_true",
        help="Person runs only: skip author disambiguation (runs by default on every person run).",
    )
    p.add_argument(
        "--html",
        action="store_true",
        help="Also write the HTML dashboards. Off by default. No PDFs are produced.",
    )
    return p.parse_args()


CACHE_DIR = Path(r"C:\Users\sophie.wilson\Documents\scope_drift_outputs\cache")
LLM_CACHE_PREFIXES = ("scope_llm_borderline", "scope_paper_llm")


def carry_scope_llm_caches(source: str, dest: str) -> int:
    """Copy borderline and paper-LLM verdicts onto the new run id.

    The dashboard keys these files by run id. A copied verdict is reused only
    when that journal's community set still matches, so a changed journal is
    judged again and the others keep the previous call.
    """
    if not CACHE_DIR.exists():
        print(f"LLM caches: no cache directory at {CACHE_DIR}")
        return 0
    copied = 0
    for prefix in LLM_CACHE_PREFIXES:
        for src in CACHE_DIR.glob(f"{prefix}_{source}_*.json"):
            dest_path = CACHE_DIR / src.name.replace(
                f"{prefix}_{source}_", f"{prefix}_{dest}_", 1
            )
            if dest_path.exists():
                print(f"LLM cache already present: {dest_path.name}")
                continue
            shutil.copy2(src, dest_path)
            copied += 1
            print(f"LLM cache copied: {src.name} -> {dest_path.name}")
    if copied == 0:
        print(f"LLM caches: none found for {source}")
    return copied


def base_env(args: argparse.Namespace, timestamp: str) -> dict[str, str]:
    env = os.environ.copy()

    # Step scripts log arrows and box characters; without this children inherit
    # the Windows cp1252 default and every such line raises in the log handler.
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    env["RUN_TIMESTAMP"] = timestamp
    env["CLUSTER_LEVEL"] = args.cluster_level
    if args.journals_file:
        env["JOURNALS_FILE"] = args.journals_file
        env.pop("JOURNALS", None)
    elif (args.journals or "").strip():
        env["JOURNALS"] = args.journals.strip()
        env.pop("JOURNALS_FILE", None)
    else:
        env.pop("JOURNALS", None)
        env.pop("JOURNALS_FILE", None)

    # Unified dashboard scope defaults (match run_pipeline.ipynb Step 3)
    env.setdefault("SCOPE_LLM_BORDERLINE_ENABLED", "1")
    env.setdefault("SCOPE_LLM_BORDERLINE_MODEL", "gpt-4o-mini")
    env.setdefault("SCOPE_LLM_BORDERLINE_PROMPT_VERSION", "v2")
    env.setdefault("SCOPE_DISTANCE_ENABLED", "0")
    env.setdefault("SCOPE_HARD_NEGATIVES_ENABLED", "1")
    env.setdefault("SCOPE_PAPER_LLM_ENABLED", "1")
    env.setdefault("SCOPE_PAPER_LLM_MODEL", "gpt-4o-mini")
    env.setdefault("LAYOUT_SEED", "42")
    if args.html:
        env["SCOPE_HTML_ENABLED"] = "1"
    return env


def run_person(args: argparse.Namespace, env: dict[str, str], timestamp: str) -> None:
    """Author network and Leiden. The person parameter block is selected here."""
    env = env.copy()
    if args.network_mode == "ego":
        raise SystemExit(
            "A person network does not support --network-mode ego. "
            "Omit the flag for the global market, or pass --network-mode full "
            "with JOURNAL_IDS for a journal window."
        )
    env["NETWORK_ENTITY"] = "person"
    if args.person_seed_all_years and not args.person_seed_author_ids:
        raise SystemExit(
            "--person-seed-all-years needs --person-seed-author-ids."
        )
    if args.person_seed_author_ids and args.person_seed_countries:
        raise SystemExit(
            "Pass either --person-seed-author-ids or --person-seed-countries, not both."
        )
    if args.person_seed_author_ids:
        env["NETWORK_MODE"] = "seed"
        env["PERSON_SEED_AUTHOR_IDS"] = args.person_seed_author_ids
        env.pop("PERSON_SEED_COUNTRIES", None)
        env["PERSON_CITATION_HOPS"] = str(args.person_citation_hops)
        if args.person_seed_all_years:
            env["PERSON_SEED_ALL_YEARS"] = "1"
        else:
            env.pop("PERSON_SEED_ALL_YEARS", None)
    elif args.person_seed_countries:
        env["NETWORK_MODE"] = "country"
        env["PERSON_SEED_COUNTRIES"] = args.person_seed_countries
        env.pop("PERSON_SEED_AUTHOR_IDS", None)
        env["PERSON_CITATION_HOPS"] = str(args.person_citation_hops)
    else:
        env["NETWORK_MODE"] = (
            "global" if args.network_mode == "global" else "journal_window"
        )
    env["PERSON_AUTHOR_ROLES"] = "first_last" if args.first_last_only else "all"
    env["START_YEAR"] = args.start_year
    env["END_YEAR"] = args.end_year or str(datetime.now().year)
    env["RUN_TIMESTAMP"] = timestamp
    env["BQ_PROJECT"] = "ocean-tech-adv-analytics-c-tfs"

    print("Mode:         person network")
    print(f"Network mode: {env['NETWORK_MODE']}")
    if env["NETWORK_MODE"] == "global":
        print("Market:       global (no journal filter)")
    print(f"Authors:      {env['PERSON_AUTHOR_ROLES']}")
    if env["NETWORK_MODE"] == "country":
        print(f"Countries:    {env['PERSON_SEED_COUNTRIES']}")
        print(f"Citation hops:{env['PERSON_CITATION_HOPS']}")
    elif env["NETWORK_MODE"] == "seed":
        print(f"Citation hops:{env['PERSON_CITATION_HOPS']}")
        if args.person_seed_all_years:
            print("Years:        all papers by the seed authors, then the citation steps")
            print(f"Decay year:   {args.end_year}")
    if not (env["NETWORK_MODE"] == "seed" and args.person_seed_all_years):
        print(f"Years:        {args.start_year}-{env['END_YEAR']}")
    print(f"RUN_TIMESTAMP={timestamp}")
    print("Dataset:      ocean-tech-adv-analytics-c-tfs.raw_citation_network_data_person")
    if (
        not args.export
        and args.skip_leiden
        and args.skip_taxonomy
        and args.skip_disambiguation
    ):
        raise SystemExit(
            "Nothing to do: pass --export, or drop --skip-leiden to cluster an existing person export, "
            "or drop --skip-taxonomy to label an existing classification, "
            "or drop --skip-disambiguation to disambiguate an existing person run."
        )

    if args.export:
        run_step("person-export", REPO / "src" / "person_network_export.py", env)
    if not args.skip_leiden:
        run_step("leiden", REPO / "src" / "subprocess_leiden.py", env)

    if not args.skip_taxonomy:
        # Deterministic taxonomy labelling of the author communities (top
        # Frontiers-taxonomy topics of each community's papers; no LLM), plus
        # scope community profiles, all in the person raw dataset.
        # --skip-taxonomy keeps the old Leiden-only behaviour.
        env["TAXONOMY_NAMING_MODE"] = "deterministic"
        run_step(
            "taxonomy-person",
            REPO / "src" / "taxonomy_naming.py",
            env,
            extra_args=[timestamp],
        )

    if not args.skip_disambiguation:
        # Every person run: group same-name AuthorIds into people. Reads this
        # run's person tables plus AIRAK, prints the merged groups, and
        # writes them to the raw person dataset.
        run_step(
            "disambiguation",
            REPO / "src" / "author_identity.py",
            env,
            extra_args=["--all", "--timestamp", timestamp],
        )

    print(f"\nPerson network finished for RUN_TIMESTAMP={timestamp}")
    print(f"  Clusters: classification_raw_person_{timestamp}")
    if not args.skip_taxonomy:
        print(f"  Taxonomy: raw_citation_network_data_person.cluster_labels_micro/meso/macro_{timestamp}")
        print(f"  Scope:    raw_citation_network_data_person.scope_community_profiles_person_{timestamp}")
    if not args.skip_disambiguation:
        print(f"  Disambiguation: raw_citation_network_data_person.author_disambiguation_person_{timestamp}")


def _child_argv(entity: str, timestamp: str, force_export: bool) -> list[str]:
    """This run's arguments with the entity swapped and the run id pinned."""
    argv: list[str] = []
    tokens = sys.argv[1:]
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--network-entity":
            index += 2
            continue
        if token.startswith("--network-entity="):
            index += 1
            continue
        if token in ("-t", "--timestamp"):
            index += 2
            continue
        if token.startswith("--timestamp="):
            index += 1
            continue
        argv.append(token)
        index += 1
    argv += ["--network-entity", entity, "-t", timestamp]
    if force_export and "--export" not in argv:
        argv.append("--export")
    return argv


def run_both(args: argparse.Namespace, timestamp: str) -> None:
    """Run paper and person at the same time, under one run id.

    Two child processes, so each branch keeps its own step order; they are
    independent (different BigQuery datasets, and the Leiden/taxonomy temp
    and log files are per-entity). Both export when this run exported.
    A failure in either branch fails the whole run once both have finished.
    """
    print("Mode:         paper + person (concurrent)")
    print(f"RUN_TIMESTAMP={timestamp} (shared by both branches)")
    if args.network_mode == "global":
        print("Market:       global (no journal filter)")
    print("Paper:        raw_citation_network_data -> leiden_output")
    print("Person:       raw_citation_network_data_person (+ disambiguation)")

    processes = {}
    for entity in ("paper", "person"):
        cmd = [
            sys.executable,
            str(Path(__file__).resolve()),
            *_child_argv(entity, timestamp, args.export),
        ]
        print(f"\n[{entity}] {' '.join(cmd)}\n", flush=True)
        processes[entity] = subprocess.Popen(cmd, cwd=str(REPO))

    codes = {entity: proc.wait() for entity, proc in processes.items()}
    failed = {entity: code for entity, code in codes.items() if code != 0}
    if failed:
        raise SystemExit(f"both-mode run failed: {failed} (run id {timestamp})")
    print(f"\nBoth branches finished for RUN_TIMESTAMP={timestamp}")


def main() -> None:
    os.chdir(REPO)
    load_dotenv(REPO / ".env")
    args = parse_args()

    timestamp = (args.timestamp or "").strip()
    if not timestamp:
        # Default run: a fresh network export under a new run id.
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        args.export = True

    # Rolling 5-year window by default: current year back 5 years.
    # (Citation enrichment keeps an empty --end-year: it means "the source
    # run's end year", so don't fill it in there.)
    if not args.start_year:
        args.start_year = str(datetime.now().year - 5)
    if not args.end_year and not args.citation_enrichment:
        args.end_year = str(datetime.now().year)

    citation_dest = ""
    if args.citation_enrichment:
        citation_dest = (args.citation_dest or "").strip()
        if not citation_dest:
            citation_dest = datetime.now().strftime("%Y%m%d_%H%M%S")
            if citation_dest == timestamp:
                citation_dest = (
                    datetime.strptime(timestamp, "%Y%m%d_%H%M%S") + timedelta(seconds=1)
                ).strftime("%Y%m%d_%H%M%S")
        if not citation_dest or citation_dest == timestamp:
            raise SystemExit(
                "--citation-dest must be a different run id from --timestamp. "
                f"Both are {timestamp}."
            )

    env = base_env(args, timestamp)
    if args.network_entity == "both":
        run_both(args, timestamp)
        return
    if args.network_entity == "person":
        run_person(args, env, timestamp)
        return
    env["NETWORK_ENTITY"] = "paper"
    parts = []
    if args.export:
        parts.append("export")
    if not args.skip_leiden:
        parts.append("leiden")
    if args.citation_enrichment:
        parts.append("citation-enrichment")
        if not args.skip_taxonomy_enrichment:
            parts.append("taxonomy-few-citations")
    elif args.taxonomy_enrichment and not args.skip_taxonomy_enrichment:
        parts.append("taxonomy-enrichment")
    print(f"Mode:         {' + '.join(parts) + ' + ' if parts else ''}pipeline")
    print(f"RUN_TIMESTAMP={timestamp}")
    print(f"CLUSTER_LEVEL={args.cluster_level}")
    print(f"Network mode: {args.network_mode}")
    if args.network_mode == "global":
        print("Market:       global (no journal filter)")
    if args.citation_enrichment:
        through = args.end_year or "the source run's end year"
        print(
            f"Citation enrichment: {timestamp} -> {citation_dest} "
            f"(papers through {through}; source run stays as it is)"
        )
        print("Taxonomy naming: skipped so the copied community labels stay")
        if not args.skip_taxonomy_enrichment:
            print(
                "Taxonomy fallback: papers with fewer than 2 in-network citations"
            )
    else:
        print(
            "Citation enrichment: off "
            "(pass --citation-enrichment to add papers by what they cite)"
        )
    if args.journals_file:
        print(f"Scope journals file: {args.journals_file}")
    elif (args.journals or "").strip():
        print(f"Scope journals: {args.journals.strip()}")
    else:
        print("Scope journals: none (global market)")

    if args.export:
        export_env = env.copy()
        export_env["START_YEAR"] = args.start_year
        export_env["END_YEAR"] = args.end_year or str(datetime.now().year)
        export_env["NETWORK_MODE"] = args.network_mode
        export_env["RUN_TIMESTAMP"] = timestamp
        run_step("export", REPO / "src" / "cwts_export.py", export_env)

    if not args.skip_leiden:
        run_step("leiden", REPO / "src" / "subprocess_leiden.py", env)

    if args.citation_enrichment:
        citation_args = [
            "--timestamp",
            timestamp,
            "--dest",
            citation_dest,
            "--write",
        ]
        if args.end_year:
            citation_args.extend(["--through-year", str(args.end_year)])
        run_step(
            "citation-enrichment",
            REPO / "src" / "citation_assignment.py",
            env,
            extra_args=citation_args,
        )
        print(
            f"\nCitation enrichment kept {timestamp} unchanged. "
            f"Later steps use {citation_dest}.\n",
            flush=True,
        )
        carry_scope_llm_caches(timestamp, citation_dest)
        timestamp = citation_dest
        env = base_env(args, timestamp)
        if not args.skip_taxonomy_enrichment:
            run_step(
                "taxonomy-few-citations",
                REPO / "src" / "taxonomy_assignment.py",
                env,
                extra_args=[
                    "--timestamp",
                    timestamp,
                    "--few-citations",
                    "--write",
                ],
            )

    if (
        args.taxonomy_enrichment
        and not args.citation_enrichment
        and not args.skip_taxonomy_enrichment
    ):
        run_step(
            "taxonomy-enrichment",
            REPO / "src" / "taxonomy_assignment.py",
            env,
            extra_args=["--timestamp", timestamp, "--write"],
        )

    if not args.skip_taxonomy and not args.citation_enrichment:
        run_step(
            "taxonomy",
            REPO / "src" / "taxonomy_naming.py",
            env,
            extra_args=[timestamp],
        )

    if not args.skip_dashboard:
        run_step("dashboard", REPO / "src" / "build_unified_dashboard.py", env)

    if not args.skip_opportunities:
        # After scope, before the clean push: the mapper reads only the raw
        # run tables and writes back into raw, so the clean push stays last.
        run_step(
            "opportunities",
            REPO / "src" / "opportunities" / "run.py",
            env,
            extra_args=["--run", timestamp],
        )

    if args.gt and args.html:
        run_step("gt_map", REPO / "scripts" / "build_gt_network_map.py", env)

    # Mandatory, last: leiden_output is the clean default output.
    # clean_data_push generates the stakeholder tables from the raw tables
    # (append-only, replaces nothing), validates their columns, and fails
    # the run otherwise.
    run_step(
        "clean_data_push",
        REPO / "src" / "clean_data_push.py",
        env,
        extra_args=["--timestamp", timestamp],
    )

    out = Path(r"C:\Users\sophie.wilson\Documents\scope_drift_outputs\dashboards")
    print(f"\nPipeline finished for RUN_TIMESTAMP={timestamp}")
    print(
        "  BigQuery (raw_citation_network_data, "
        f"suffix _{timestamp}): paper_scope, journal_summary, "
        "scope_journal_communities, scope_journal_drift_yearly, "
        "scope_example_papers, scope_communities, scope_community_edges, "
        "scope_cluster_profiles, scope_cluster_keywords, scope_run_config. "
        "Scope tables hold macro and meso; filter on cluster_level."
    )
    if args.html:
        print(f"  Dashboards: {out / 'combined_dashboard.html'}")
    if args.gt and args.html:
        print("  GT map:     (see scripts/build_gt_network_map.py OUT_HTML)")
    read_dataset = os.environ.get("BQ_READ_DATASET", "leiden_output")
    print(
        f"  Clean stakeholder data (from clean_data_push): {read_dataset}.papers, "
        f"{read_dataset}.communities, {read_dataset}.journals"
    )
    if not args.skip_opportunities:
        print(
            "  Opportunities: raw_citation_network_data.final_journal_opportunities_"
            f"{timestamp} (+ stakeholder runs/subfields rows), "
            "Excel/JSON under scope_drift_outputs/opportunities/output"
        )


if __name__ == "__main__":
    main()

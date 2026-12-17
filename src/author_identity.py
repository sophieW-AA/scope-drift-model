"""
author_identity.py
==================
Decide whether AIRAK AuthorIds that share a name are one person or two.

The rules were set on Axel Cleeremans. His 309-paper profile cites three
sole-authored works that AIRAK stored under other AuthorIds, and a 2018
many-author paper under a fifth AuthorId cites that profile and shares
coauthors with it. A second person with the same name would carry a different
ORCID, or a sizeable career with no citations and no coauthors in common.

Usage
-----
    python src/author_identity.py --self-check
    python src/author_identity.py --name "Axel Cleeremans" --timestamp 20261023_114612
    python src/author_identity.py --all --timestamp 20261023_114612

`--timestamp` limits the name search to one person-network run. The paper
counts, citations, and coauthors are then read from the full AIRAK career,
not only the papers that fell inside that network.

`--all` also writes the merged groups to BigQuery raw:
``raw_citation_network_data_person.author_disambiguation_person_{timestamp}``
(one row per merged AuthorId). `--name` and `--self-check` write nothing.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, replace
from types import SimpleNamespace

from google.cloud import bigquery

BQ_READ_PROJECT = "ocean-tech-adv-analytics-p-usr"
AIRAK = "ocean-breeze-tier-1.airak"
PERSON_DATASET = "ocean-tech-adv-analytics-c-tfs.raw_citation_network_data_person"

# A record with this many papers or fewer can be an unmerged work of a larger
# profile. Above it, one citation is not enough to merge two careers.
STUB_MAX_PAPERS = 3
# Two long records with no shared papers, citations, or coauthors stay apart.
SUBSTANTIAL_PAPERS = 10
SHARED_COAUTHORS_MIN = 3
# A shared organization counts only when at most this many same-name AuthorIds
# list it. Very large institutions match too many unrelated people.
SHARED_ORG_MAX_AUTHORS = 100
# Same micro community with no other link is not enough to merge by default. No labelled
# pair measures it, and it adds millions of unvalidated merges (see the v3 run).
MICRO_ONLY_MERGES = False
# Same meso community plus a shared small organization is scored (v7) but not merged
# until it is checked against the labelled test set.
MESO_ORG_MERGES = False
# v4 (default): a stub can join two sizeable records of the same name. Set True to block
# that (v6). Blocking cut recall on the labelled test set by about 6 points.
BLOCK_STUB_BRIDGES = False
# Long records (both above STUB_MAX_PAPERS) that share SHARED_COAUTHORS_MIN or more coauthors
# and overlap in years, with no shared paper, are a medium same-person verdict (R10b). Off
# until the labelled test set supports it: on the 414 test pairs only 13 match, 9 same.
LONG_COAUTHOR_MERGES = False
# Shared coauthors needed for R10b. Raised from 3 only if a stricter cut validates on dev.
LONG_COAUTHOR_MIN = 3

ORCID_RE = re.compile(r"\d{4}-\d{4}-\d{4}-\d{3}[\dXx]")


@dataclass(frozen=True)
class AuthorProfile:
    author_id: int
    name: str
    n_papers: int
    year_min: int | None
    year_max: int | None
    orcids: frozenset[str]
    n_coauthors: int


@dataclass(frozen=True)
class PairEvidence:
    shared_papers: int
    cites_a_to_b: int
    cites_b_to_a: int
    shared_coauthors: int
    # Network signal from the person run. Same micro community is used in verdicts (R9);
    # meso, macro and link_weight are shown in the report only.
    # community: how close the two AuthorIds sit in the Leiden hierarchy.
    # link_weight: weight of the direct edge in the run's citation network (0 = none).
    community: str = "not checked"
    link_weight: float | None = None
    # Number of organizations shared by the two AuthorIds, counting only
    # organizations listed by 2 to SHARED_ORG_MAX_AUTHORS same-name AuthorIds.
    shared_small_orgs: int = 0


@dataclass(frozen=True)
class Verdict:
    label: str
    strength: str
    reason: str
    # Amount of supporting evidence. Same-person pairs of equal strength are applied
    # heaviest first, so strong evidence forms groups before weak evidence can block them.
    weight: float = 0.0


def _years_overlap(a: AuthorProfile, b: AuthorProfile) -> bool:
    if None in (a.year_min, a.year_max, b.year_min, b.year_max):
        return False
    return a.year_min <= b.year_max and b.year_min <= a.year_max


def decide_pair(a: AuthorProfile, b: AuthorProfile, evidence: PairEvidence) -> Verdict:
    """Classify one pair. `a` and `b` are interchangeable.

    Same-person verdicts carry a weight (the amount of supporting evidence), which
    `group_same_people` uses to apply heavier evidence first within a strength tier.
    """
    verdict = _decide_pair(a, b, evidence)
    if verdict.label == "same_person":
        mass = (
            evidence.shared_papers
            + evidence.shared_coauthors
            + evidence.cites_a_to_b
            + evidence.cites_b_to_a
            + evidence.shared_small_orgs
        )
        return replace(verdict, weight=float(mass))
    return verdict


def _decide_pair(a: AuthorProfile, b: AuthorProfile, evidence: PairEvidence) -> Verdict:
    if a.orcids and b.orcids and a.orcids.isdisjoint(b.orcids):
        return Verdict(
            "different_people",
            "strong",
            "the two records carry different ORCIDs",
        )
    if a.orcids and b.orcids and not a.orcids.isdisjoint(b.orcids):
        return Verdict(
            "same_person",
            "strong",
            "both records carry the same ORCID",
        )
    # A shared paper counts when one record is a stub or both sit in one micro
    # community. Two sizeable records in different communities that happen to share
    # a paper are often namesakes listed together (dev split of the labelled test set).
    if evidence.shared_papers and (
        min(a.n_papers, b.n_papers) <= STUB_MAX_PAPERS or evidence.community == "same micro"
    ):
        # Medium, not strong: two different people with a common name can both be
        # listed on one paper.
        return Verdict(
            "same_person",
            "medium",
            f"{evidence.shared_papers} publication(s) list both AuthorIds",
        )

    larger, smaller = (a, b) if a.n_papers >= b.n_papers else (b, a)
    large_cites_small = (
        evidence.cites_a_to_b if larger is a else evidence.cites_b_to_a
    )
    small_cites_large = (
        evidence.cites_b_to_a if larger is a else evidence.cites_a_to_b
    )

    if large_cites_small and smaller.n_papers <= STUB_MAX_PAPERS:
        return Verdict(
            "same_person",
            "strong",
            (
                f"the {larger.n_papers}-paper record cites the "
                f"{smaller.n_papers}-paper record in {large_cites_small} paper(s)"
            ),
        )
    if (
        small_cites_large
        and smaller.n_papers <= STUB_MAX_PAPERS
        and evidence.shared_coauthors >= SHARED_COAUTHORS_MIN
        and _years_overlap(a, b)
    ):
        return Verdict(
            "same_person",
            "medium",
            (
                f"the {smaller.n_papers}-paper record cites the larger one and "
                f"they share {evidence.shared_coauthors} coauthors"
            ),
        )
    if (
        evidence.shared_coauthors >= SHARED_COAUTHORS_MIN
        and _years_overlap(a, b)
        and smaller.n_papers <= STUB_MAX_PAPERS
    ):
        return Verdict(
            "same_person",
            "medium",
            f"they share {evidence.shared_coauthors} coauthors and their years overlap",
        )
    if (
        a.n_papers >= SUBSTANTIAL_PAPERS
        and b.n_papers >= SUBSTANTIAL_PAPERS
        and evidence.shared_papers == 0
        and evidence.shared_coauthors == 0
        and evidence.cites_a_to_b == 0
        and evidence.cites_b_to_a == 0
    ):
        return Verdict(
            "different_people",
            "medium",
            (
                "both records have at least "
                f"{SUBSTANTIAL_PAPERS} papers and share no papers, coauthors, or citations"
            ),
        )
    # Same micro community with another link (coauthor, citation or shared small
    # organization) is a medium same-person verdict at any record size (v4).
    if evidence.community == "same micro":
        has_other_link = (
            evidence.shared_coauthors > 0
            or evidence.cites_a_to_b > 0
            or evidence.cites_b_to_a > 0
            or evidence.shared_small_orgs > 0
        )
        if has_other_link:
            return Verdict("same_person", "medium", "same micro community, plus another link")
        if MICRO_ONLY_MERGES:
            return Verdict("same_person", "medium", "same micro community only")
    # Same meso community with a shared small organization (v7). Scored as uncertain, so it
    # does not merge, unless MESO_ORG_MERGES is turned on after it is validated.
    if evidence.community == "same meso" and evidence.shared_small_orgs > 0:
        if MESO_ORG_MERGES:
            return Verdict("same_person", "medium", "same meso community and shared small organization")
        return Verdict(
            "uncertain",
            "weak",
            "same meso community and shared small organization (not merged)",
        )
    # R10b: two long records with shared coauthors in overlapping years (no shared paper).
    if (
        LONG_COAUTHOR_MERGES
        and evidence.shared_papers == 0
        and evidence.shared_coauthors >= LONG_COAUTHOR_MIN
        and _years_overlap(a, b)
        and min(a.n_papers, b.n_papers) > STUB_MAX_PAPERS
    ):
        return Verdict(
            "same_person",
            "medium",
            (
                f"they share {evidence.shared_coauthors} coauthors, their years overlap, "
                f"and both records have more than {STUB_MAX_PAPERS} papers"
            ),
        )
    return Verdict(
        "uncertain",
        "weak",
        "no shared identifier, paper, citation, or coauthor overlap strong enough to decide",
    )


def group_same_people(
    profiles: list[AuthorProfile],
    pair_verdicts: dict[tuple[int, int], Verdict],
) -> tuple[list[list[int]], list[tuple[int, int]]]:
    """Merge same_person pairs into groups. Return groups and blocked merges.

    Strong verdicts are applied before medium ones. A same_person pair is not
    applied (and is returned as blocked) when merging its two groups would put a
    different_people pair inside one group. So no group ever holds a pair the
    rules have judged different.
    """
    members: dict[int, list[int]] = {p.author_id: [p.author_id] for p in profiles}
    group_of: dict[int, int] = {p.author_id: p.author_id for p in profiles}
    n_papers = {p.author_id: p.n_papers for p in profiles}
    # Does the group hold a sizeable record? A stub must not bridge two sizeable ones.
    sizeable = {p.author_id: p.n_papers >= SUBSTANTIAL_PAPERS for p in profiles}

    different: dict[int, set[int]] = {}
    for (left, right), verdict in pair_verdicts.items():
        if verdict.label == "different_people":
            different.setdefault(left, set()).add(right)
            different.setdefault(right, set()).add(left)

    same_pairs = [
        (pair, verdict)
        for pair, verdict in pair_verdicts.items()
        if verdict.label == "same_person"
    ]
    same_pairs.sort(key=lambda item: (item[1].strength != "strong", -item[1].weight))

    blocked: list[tuple[int, int]] = []
    for (left, right), _ in same_pairs:
        root_left, root_right = group_of[left], group_of[right]
        if root_left == root_right:
            continue
        right_side = set(members[root_right])
        if any(not different.get(member, set()).isdisjoint(right_side) for member in members[root_left]):
            blocked.append((left, right))
            continue
        if (
            BLOCK_STUB_BRIDGES
            and sizeable[root_left]
            and sizeable[root_right]
            and not (n_papers[left] >= SUBSTANTIAL_PAPERS and n_papers[right] >= SUBSTANTIAL_PAPERS)
        ):
            # Joining two groups that each hold a sizeable record, through a pair that has a
            # stub in it. The stub fits both; that does not make the two careers one.
            blocked.append((left, right))
            continue
        either_sizeable = sizeable[root_left] or sizeable[root_right]
        if len(members[root_left]) < len(members[root_right]):
            root_left, root_right = root_right, root_left
        for member in members[root_right]:
            group_of[member] = root_left
        members[root_left].extend(members.pop(root_right))
        sizeable[root_left] = either_sizeable
        sizeable.pop(root_right, None)

    ordered = [sorted(group) for group in members.values()]
    ordered.sort(key=lambda group: (-len(group), group[0] if group else 0))
    return ordered, blocked


def _profile(
    author_id: int,
    n_papers: int,
    year_min: int,
    year_max: int,
    orcids: frozenset[str] = frozenset(),
    n_coauthors: int = 0,
    name: str = "Axel Cleeremans",
) -> AuthorProfile:
    return AuthorProfile(author_id, name, n_papers, year_min, year_max, orcids, n_coauthors)


def self_check() -> None:
    """The Cleeremans numbers, plus a conflicting-ORCID pair and a namesake."""
    main = _profile(1, 309, 1989, 2026, frozenset({"0000-0002-9757-5235"}), 400)
    book_1993 = _profile(2, 1, 1993, 1993, n_coauthors=0)
    chapter_1997 = _profile(3, 1, 1997, 1997, n_coauthors=0)
    book_2003 = _profile(4, 1, 2003, 2003, n_coauthors=1)
    paper_2018 = _profile(5, 1, 2018, 2018, n_coauthors=40)
    other = _profile(
        6, 40, 2000, 2020, frozenset({"0000-0001-1111-1111-1111"}), 80, "Alex Example"
    )
    namesake = _profile(7, 1, 2020, 2020, n_coauthors=2, name="Axel Cleeremans")

    cases = [
        (main, book_1993, PairEvidence(0, 9, 0, 0), "same_person"),
        (main, chapter_1997, PairEvidence(0, 9, 0, 0), "same_person"),
        (main, book_2003, PairEvidence(0, 6, 0, 0), "same_person"),
        (main, paper_2018, PairEvidence(0, 0, 1, 6), "same_person"),
        (book_1993, chapter_1997, PairEvidence(0, 0, 0, 0), "uncertain"),
        (main, other, PairEvidence(0, 0, 0, 0), "different_people"),
        (main, namesake, PairEvidence(0, 0, 1, 0), "uncertain"),
    ]
    for left, right, evidence, expected in cases:
        got = decide_pair(left, right, evidence)
        if got.label != expected:
            raise SystemExit(
                f"self-check failed for {left.author_id}/{right.author_id}: "
                f"expected {expected}, got {got.label} ({got.reason})"
            )

    profiles = [main, book_1993, chapter_1997, book_2003, paper_2018]
    verdicts = {}
    for left_i, left in enumerate(profiles):
        for right in profiles[left_i + 1 :]:
            evidence = PairEvidence(0, 0, 0, 0)
            if {left.author_id, right.author_id} == {1, 2}:
                evidence = PairEvidence(0, 9, 0, 0)
            elif {left.author_id, right.author_id} == {1, 3}:
                evidence = PairEvidence(0, 9, 0, 0)
            elif {left.author_id, right.author_id} == {1, 4}:
                evidence = PairEvidence(0, 6, 0, 0)
            elif {left.author_id, right.author_id} == {1, 5}:
                evidence = PairEvidence(0, 0, 1, 6)
            pair = tuple(sorted((left.author_id, right.author_id)))
            verdicts[pair] = decide_pair(left, right, evidence)
    groups, conflicts = group_same_people(profiles, verdicts)
    if conflicts or len(groups) != 1 or set(groups[0]) != {1, 2, 3, 4, 5}:
        raise SystemExit(f"self-check grouping failed: {groups} conflicts={conflicts}")

    expected_labels = [
        ((1, 2, 3), (1, 2, 3), "same micro"),
        ((1, 2, 3), (4, 2, 3), "same meso"),
        ((1, 2, 3), (4, 5, 3), "same macro"),
        ((1, 2, 3), (4, 5, 6), "different macro"),
        ((1, 2, 3), None, "not in run"),
    ]
    for a, b, want in expected_labels:
        if closeness_label(a, b) != want:
            raise SystemExit(f"closeness self-check failed: {a} {b} expected {want}")
    # Community plus a shared small organization is a medium same-person verdict.
    micro_org = PairEvidence(0, 0, 0, 0, community="same micro", shared_small_orgs=2)
    left_5 = _profile(31, 5, 1990, 1995)
    right_5 = _profile(32, 5, 2010, 2015)
    stub_2 = _profile(33, 2, 2012, 2013)
    if decide_pair(stub_2, right_5, micro_org).label != "same_person":
        raise SystemExit("R9 self-check failed: micro community plus shared organization")
    if decide_pair(left_5, right_5, micro_org).label != "same_person":
        raise SystemExit("R9 self-check failed: two sizeable records in one micro community with a link should merge (v4)")
    if decide_pair(left_5, right_5, PairEvidence(0, 0, 0, 0, community="same macro", shared_small_orgs=2)).label != "uncertain":
        raise SystemExit("R9 self-check failed: macro community should not merge")

    # Same micro community alone does not merge unless MICRO_ONLY_MERGES is on.
    micro_only = decide_pair(left_5, right_5, PairEvidence(0, 0, 0, 0, community="same micro"))
    if micro_only.label != "uncertain":
        raise SystemExit(f"R9 self-check failed: micro community alone gave {micro_only}")
    micro_link = decide_pair(stub_2, right_5, PairEvidence(0, 0, 0, 2, community="same micro"))
    if micro_link.label != "same_person" or "plus another link" not in micro_link.reason:
        raise SystemExit(f"R9 self-check failed: micro community plus coauthors gave {micro_link}")
    # Same meso plus a shared small organization is scored but not merged (v7 default).
    meso_org = decide_pair(left_5, right_5, PairEvidence(0, 0, 0, 0, community="same meso", shared_small_orgs=1))
    if meso_org.label != ("same_person" if MESO_ORG_MERGES else "uncertain"):
        raise SystemExit(f"meso+org self-check failed: {meso_org}")
    # Shared paper is medium, and counts only for a stub or a same-micro pair.
    shared_paper = decide_pair(left_5, right_5, PairEvidence(1, 0, 0, 0, community="same micro"))
    if shared_paper.label != "same_person" or shared_paper.strength != "medium":
        raise SystemExit(f"R3 self-check failed: shared paper gave {shared_paper}")
    namesakes = decide_pair(left_5, right_5, PairEvidence(1, 0, 0, 0, community="different macro"))
    if namesakes.label != "uncertain":
        raise SystemExit(f"R3 self-check failed: two sizeable records in different communities gave {namesakes}")
    stub_paper = decide_pair(stub_2, right_5, PairEvidence(1, 0, 0, 0, community="different macro"))
    if stub_paper.label != "same_person":
        raise SystemExit(f"R3 self-check failed: stub sharing a paper gave {stub_paper}")
    # Heavier evidence is applied first within a strength tier.
    if shared_paper.weight <= 0:
        raise SystemExit("weight self-check failed: same-person verdict has no weight")

    # Chain blocking: A=B and B=C are same, but A and C are known different.
    chain = [_profile(41, 3, 2000, 2005), _profile(42, 3, 2000, 2005), _profile(43, 3, 2000, 2005)]
    chain_verdicts = {
        (41, 42): Verdict("same_person", "medium", "test"),
        (42, 43): Verdict("same_person", "medium", "test"),
        (41, 43): Verdict("different_people", "strong", "test"),
    }
    chain_groups, chain_blocked = group_same_people(chain, chain_verdicts)
    if any({41, 43} <= set(group) for group in chain_groups) or len(chain_blocked) != 1:
        raise SystemExit(f"chain-blocking self-check failed: {chain_groups} blocked={chain_blocked}")

    # Stub bridge: a 2-paper record matches two sizeable records. v4 (BLOCK_STUB_BRIDGES False)
    # joins them through the stub; v6 (True) blocks the second join.
    bridge = [_profile(51, 40, 2000, 2010), _profile(52, 60, 2005, 2015), _profile(53, 2, 2008, 2009)]
    bridge_verdicts = {
        (51, 53): Verdict("same_person", "medium", "test", 5.0),
        (52, 53): Verdict("same_person", "medium", "test", 3.0),
    }
    bridge_groups, bridge_blocked = group_same_people(bridge, bridge_verdicts)
    if BLOCK_STUB_BRIDGES:
        ok = any({51, 52} <= set(group) for group in bridge_groups) is False and bridge_blocked == [(52, 53)]
    else:
        ok = len(bridge_groups) == 1 and bridge_blocked == []
    if not ok:
        raise SystemExit(f"stub-bridge self-check failed: {bridge_groups} blocked={bridge_blocked}")
    direct = group_same_people(
        bridge[:2], {(51, 52): Verdict("same_person", "medium", "test", 1.0)}
    )[0]
    if len(direct) != 1:
        raise SystemExit(f"direct sizeable pair should merge: {direct}")

    # R10b: long records with shared coauthors and overlapping years. Off by default.
    long_a = _profile(61, 5, 2000, 2010)
    long_b = _profile(62, 8, 2005, 2015)
    long_stub = _profile(63, 2, 2005, 2015)
    coauthors_only = PairEvidence(0, 0, 0, 3, community="different macro")
    previous = LONG_COAUTHOR_MERGES
    try:
        globals()["LONG_COAUTHOR_MERGES"] = False
        if decide_pair(long_a, long_b, coauthors_only).label != "uncertain":
            raise SystemExit("R10b self-check failed: rule should be off by default")
        globals()["LONG_COAUTHOR_MERGES"] = True
        got = decide_pair(long_a, long_b, coauthors_only)
        if got.label != "same_person" or got.strength != "medium":
            raise SystemExit(f"R10b self-check failed: expected medium same, got {got}")
        if decide_pair(long_a, long_b, PairEvidence(0, 0, 0, 2, community="different macro")).label != "uncertain":
            raise SystemExit("R10b self-check failed: two shared coauthors should not be enough")
        if decide_pair(long_a, long_stub, coauthors_only).label != "same_person":
            raise SystemExit("R10b self-check failed: stub with 3 coauthors and overlap is R6, should merge")
        if decide_pair(long_a, _profile(64, 8, 2020, 2025), coauthors_only).label != "uncertain":
            raise SystemExit("R10b self-check failed: years must overlap")
        if decide_pair(long_a, long_b, PairEvidence(1, 0, 0, 3, community="different macro")).label != "uncertain":
            raise SystemExit("R10b self-check failed: a shared paper in different communities should not reach R10b")
    finally:
        globals()["LONG_COAUTHOR_MERGES"] = previous

    print("self-check ok")


def _orcid(value: str | None) -> str | None:
    if not value:
        return None
    match = ORCID_RE.search(value)
    return match.group(0).upper() if match else None


def _metadata_table(timestamp: str) -> str:
    if not re.fullmatch(r"\d{8}_\d{6}", timestamp):
        raise SystemExit(f"timestamp must look like YYYYMMDD_HHMMSS, got {timestamp!r}")
    return f"`{PERSON_DATASET}.pub_metadata_raw_person_{timestamp}`"


def _rows(job):
    """Yield a query job's rows as attribute objects. Uses the BigQuery Storage API (fast) and falls back to REST if the API is not allowed. Rows are converted in chunks so the full result is never held as Python objects."""
    try:
        table = job.result().to_arrow(create_bqstorage_client=True)
    except Exception as error:  # e.g. missing readsessions permission
        print(f"Storage API unavailable ({type(error).__name__}); using REST", flush=True)
        table = job.result().to_arrow(create_bqstorage_client=False)
    for batch in table.to_batches(max_chunksize=100_000):
        for row in batch.to_pylist():
            yield SimpleNamespace(**row)


def closeness_label(
    a: tuple[int, int, int] | None, b: tuple[int, int, int] | None
) -> str:
    """Deepest shared level of two (micro, meso, macro) tuples. Levels nest, so a shared micro implies a shared meso and macro."""
    if a is None or b is None:
        return "not in run"
    if a[0] == b[0]:
        return "same micro"
    if a[1] == b[1]:
        return "same meso"
    if a[2] == b[2]:
        return "same macro"
    return "different macro"


def _community_lookup(
    author_ids: list[int], timestamp: str
) -> tuple[dict[int, tuple[int, int, int]], dict[tuple[int, int], float]]:
    """Leiden labels and direct citation-network weight for these AuthorIds in one run."""
    if not author_ids:
        return {}, {}
    metadata = _metadata_table(timestamp)
    classif = f"`{PERSON_DATASET}.classification_raw_person_{timestamp}`"
    links = f"`{PERSON_DATASET}.cit_links_raw_person_{timestamp}`"
    job_config = bigquery.QueryJobConfig(
        query_parameters=[
            bigquery.ArrayQueryParameter("author_ids", "INT64", sorted(set(author_ids)))
        ]
    )
    client = bigquery.Client(project=BQ_READ_PROJECT, location="EU")

    comm_rows = _rows(client.query(
        f"""
        SELECT m.author_id, c.micro, c.meso, c.macro
        FROM {metadata} m
        JOIN {classif} c ON c.int_id = m.int_id
        WHERE m.author_id IN UNNEST(@author_ids)
        """,
        job_config=job_config,
    ))
    communities = {
        row.author_id: (row.micro, row.meso, row.macro) for row in comm_rows
    }

    link_rows = _rows(client.query(
        f"""
        WITH ids AS (
          SELECT int_id, author_id
          FROM {metadata}
          WHERE author_id IN UNNEST(@author_ids)
        )
        SELECT a.author_id AS lo, b.author_id AS hi, MAX(l.weight) AS weight
        FROM {links} l
        JOIN ids a ON a.int_id = l.int_id1
        JOIN ids b ON b.int_id = l.int_id2
        WHERE a.author_id < b.author_id
        GROUP BY lo, hi
        """,
        job_config=job_config,
    ))
    link_weights = {(row.lo, row.hi): float(row.weight) for row in link_rows}
    return communities, link_weights


def _attach_community(
    evidence: dict[tuple[int, int], PairEvidence],
    communities: dict[int, tuple[int, int, int]],
    link_weights: dict[tuple[int, int], float],
) -> dict[tuple[int, int], PairEvidence]:
    """Add the community label and direct link weight to each pair's evidence."""
    attached = {}
    for pair, pair_evidence in evidence.items():
        lo, hi = pair
        attached[pair] = replace(
            pair_evidence,
            community=closeness_label(communities.get(lo), communities.get(hi)),
            link_weight=link_weights.get(pair, 0.0),
        )
    return attached


def _community_text(pair_evidence: PairEvidence) -> str:
    weight = (
        "not checked"
        if pair_evidence.link_weight is None
        else f"{pair_evidence.link_weight:.2f}"
    )
    return f"community: {pair_evidence.community}; direct link weight {weight}"


def _fetch(name: str, timestamp: str) -> tuple[list[AuthorProfile], dict[tuple[int, int], PairEvidence]]:
    metadata = _metadata_table(timestamp)
    sql = f"""
    CREATE TEMP TABLE axels AS
    SELECT author_id, ANY_VALUE(name) AS name
    FROM {metadata}
    WHERE LOWER(name) = LOWER(@name)
    GROUP BY author_id;

    CREATE TEMP TABLE papers AS
    SELECT DISTINCT
      pa.AuthorId AS author_id,
      pa.PublicationId AS publication_id,
      p.PublishedYear AS year
    FROM `{AIRAK}.PublicationAuthor` pa
    JOIN axels a ON a.author_id = pa.AuthorId
    JOIN `{AIRAK}.Publication` p ON p.PublicationId = pa.PublicationId
    WHERE pa.AuthorId IS NOT NULL;

    CREATE TEMP TABLE coauthors AS
    SELECT DISTINCT focus.author_id AS axel_id, pa.AuthorId AS coauthor_id
    FROM papers focus
    JOIN `{AIRAK}.PublicationAuthor` pa
      ON pa.PublicationId = focus.publication_id
    WHERE pa.AuthorId IS NOT NULL
      AND pa.AuthorId != focus.author_id
      AND pa.AuthorId NOT IN (SELECT author_id FROM axels);

    SELECT kind, a, b, c, d FROM (
      SELECT
        'author' AS kind,
        CAST(axels.author_id AS STRING) AS a,
        axels.name AS b,
        CAST(COUNT(DISTINCT papers.publication_id) AS STRING) AS c,
        CONCAT(
          IFNULL(CAST(MIN(papers.year) AS STRING), ''), '|',
          IFNULL(CAST(MAX(papers.year) AS STRING), ''), '|',
          IFNULL((
            SELECT STRING_AGG(DISTINCT s.SourceValue, ',')
            FROM `{AIRAK}.AuthorSource` s
            WHERE s.AuthorId = axels.author_id AND s.SourceId = 10
          ), ''),
          '|',
          CAST((
            SELECT COUNT(DISTINCT coauthor_id) FROM coauthors
            WHERE axel_id = axels.author_id
          ) AS STRING)
        ) AS d
      FROM axels
      LEFT JOIN papers ON papers.author_id = axels.author_id
      GROUP BY axels.author_id, axels.name
      UNION ALL
      SELECT
        'pair',
        CAST(lo.author_id AS STRING),
        CAST(hi.author_id AS STRING),
        CONCAT(
          CAST(COUNT(DISTINCT IF(p1.publication_id = p2.publication_id, p1.publication_id, NULL)) AS STRING),
          '|',
          CAST((
            SELECT COUNT(DISTINCT co1.coauthor_id)
            FROM coauthors co1
            JOIN coauthors co2
              ON co2.coauthor_id = co1.coauthor_id
             AND co2.axel_id = hi.author_id
            WHERE co1.axel_id = lo.author_id
          ) AS STRING)
        ),
        CONCAT(
          CAST((
            SELECT COUNT(DISTINCT pc.PublicationId)
            FROM `{AIRAK}.PublicationCitation` pc
            JOIN papers citing ON citing.publication_id = pc.PublicationId AND citing.author_id = lo.author_id
            JOIN papers cited ON cited.publication_id = pc.CitedPublicationId AND cited.author_id = hi.author_id
            WHERE pc.PublicationId != pc.CitedPublicationId
          ) AS STRING),
          '|',
          CAST((
            SELECT COUNT(DISTINCT pc.PublicationId)
            FROM `{AIRAK}.PublicationCitation` pc
            JOIN papers citing ON citing.publication_id = pc.PublicationId AND citing.author_id = hi.author_id
            JOIN papers cited ON cited.publication_id = pc.CitedPublicationId AND cited.author_id = lo.author_id
            WHERE pc.PublicationId != pc.CitedPublicationId
          ) AS STRING)
        )
      FROM axels lo
      JOIN axels hi ON lo.author_id < hi.author_id
      LEFT JOIN papers p1 ON p1.author_id = lo.author_id
      LEFT JOIN papers p2 ON p2.author_id = hi.author_id AND p2.publication_id = p1.publication_id
      GROUP BY lo.author_id, hi.author_id
    )
    ORDER BY kind, a
    """
    client = bigquery.Client(project=BQ_READ_PROJECT, location="EU")
    job_config = bigquery.QueryJobConfig(
        query_parameters=[bigquery.ScalarQueryParameter("name", "STRING", name)]
    )
    job = client.query(sql, job_config=job_config)
    rows = _rows(job)
    print(f"Query scanned {job.total_bytes_processed or 0:,} bytes", flush=True)

    profiles: list[AuthorProfile] = []
    evidence: dict[tuple[int, int], PairEvidence] = {}
    for row in rows:
        if row.kind == "author":
            year_min_s, year_max_s, orcid_raw, n_coauthors_s = (row.d or "|||").split("|")
            orcids = frozenset(
                code for code in (_orcid(part) for part in orcid_raw.split(",")) if code
            )
            profiles.append(
                AuthorProfile(
                    author_id=int(row.a),
                    name=row.b,
                    n_papers=int(row.c or 0),
                    year_min=int(year_min_s) if year_min_s not in ("", "None") else None,
                    year_max=int(year_max_s) if year_max_s not in ("", "None") else None,
                    orcids=orcids,
                    n_coauthors=int(n_coauthors_s or 0),
                )
            )
        elif row.kind == "pair":
            shared_s, coauthor_s = row.c.split("|")
            cites_lo_s, cites_hi_s = row.d.split("|")
            evidence[(int(row.a), int(row.b))] = PairEvidence(
                shared_papers=int(shared_s),
                cites_a_to_b=int(cites_lo_s),
                cites_b_to_a=int(cites_hi_s),
                shared_coauthors=int(coauthor_s),
            )
    if not profiles:
        raise SystemExit(f"No author named {name!r} in run {timestamp}")
    communities, link_weights = _community_lookup(
        [profile.author_id for profile in profiles], timestamp
    )
    evidence = _attach_community(evidence, communities, link_weights)
    return profiles, evidence


def report(profiles: list[AuthorProfile], evidence: dict[tuple[int, int], PairEvidence]) -> None:
    by_id = {profile.author_id: profile for profile in profiles}
    verdicts: dict[tuple[int, int], Verdict] = {}
    for pair, pair_evidence in evidence.items():
        verdicts[pair] = decide_pair(by_id[pair[0]], by_id[pair[1]], pair_evidence)
    groups, conflicts = group_same_people(profiles, verdicts)

    print(f"\n{profiles[0].name}: {len(profiles)} AuthorIds, {len(groups)} person group(s)")
    for index, members in enumerate(groups, start=1):
        print(f"\nGroup {index}")
        for author_id in members:
            profile = by_id[author_id]
            orcid = ", ".join(sorted(profile.orcids)) or "none"
            years = (
                f"{profile.year_min}–{profile.year_max}"
                if profile.year_min is not None
                else "no years"
            )
            print(
                f"  {author_id}  {profile.n_papers} papers  {years}  "
                f"coauthors {profile.n_coauthors}  ORCID {orcid}"
            )
    print("\nPair decisions")
    for pair in sorted(verdicts):
        verdict = verdicts[pair]
        pair_evidence = evidence[pair]
        print(
            f"  {pair[0]} / {pair[1]}: {verdict.label} ({verdict.strength}) — {verdict.reason}"
            f"  [shared papers {pair_evidence.shared_papers},"
            f" citations {pair_evidence.cites_a_to_b}+{pair_evidence.cites_b_to_a},"
            f" shared coauthors {pair_evidence.shared_coauthors}]"
            f"  [{_community_text(pair_evidence)}]"
        )
    if conflicts:
        print("\nBlocked merges: applying them would put a different-people pair in one group")
        for left, right in conflicts:
            print(f"  {left} / {right}")
    elif len(groups) == 1:
        print("\nOne person. Every same-person link leads back to a single group.")
    else:
        print(f"\n{len(groups)} people. Records in different groups were not linked.")


def _rows_to_people(
    rows: list,
) -> dict[str, tuple[list[AuthorProfile], dict[tuple[int, int], PairEvidence]]]:
    """Group query rows by exact lower-cased name."""
    profiles: dict[str, list[AuthorProfile]] = {}
    evidence: dict[str, dict[tuple[int, int], PairEvidence]] = {}
    for row in rows:
        key = row.name_key
        if row.kind == "author":
            year_min_s, year_max_s, orcid_raw, n_coauthors_s = (row.d or "|||").split("|")
            orcids = frozenset(
                code for code in (_orcid(part) for part in orcid_raw.split(",")) if code
            )
            profiles.setdefault(key, []).append(
                AuthorProfile(
                    author_id=int(row.a),
                    name=row.b,
                    n_papers=int(row.c or 0),
                    year_min=int(year_min_s) if year_min_s not in ("", "None") else None,
                    year_max=int(year_max_s) if year_max_s not in ("", "None") else None,
                    orcids=orcids,
                    n_coauthors=int(n_coauthors_s or 0),
                )
            )
        elif row.kind == "pair":
            shared_s, coauthor_s, *rest = row.c.split("|")
            orgs_s = rest[0] if rest else "0"
            cites_lo_s, cites_hi_s = row.d.split("|")
            community, weight_s = (row.e or "not in run|0").split("|")
            evidence.setdefault(key, {})[(int(row.a), int(row.b))] = PairEvidence(
                shared_papers=int(shared_s),
                cites_a_to_b=int(cites_lo_s),
                cites_b_to_a=int(cites_hi_s),
                shared_coauthors=int(coauthor_s),
                community=community,
                link_weight=float(weight_s),
                shared_small_orgs=int(orgs_s),
            )
    return {key: (profiles[key], evidence.get(key, {})) for key in profiles}


def _fetch_network(
    timestamp: str,
    min_ids: int = 2,
    max_ids: int | None = None,
    bucket: int = 0,
    buckets: int = 1,
) -> dict[str, tuple[list[AuthorProfile], dict[tuple[int, int], PairEvidence]]]:
    """Repeated exact names in one person-network run, one batch at a time.

    Only names with min_ids..max_ids AuthorIds are fetched. Names are split into
    `buckets` groups by a hash of the name, and only group `bucket` is returned.
    Only pairs with some evidence (shared paper, shared coauthor, citation, both
    ORCIDs present, or the same micro community) are returned, since other pairs
    cannot be merged. A shared small organization is reported on returned pairs.
    """
    metadata = _metadata_table(timestamp)
    classif = f"`{PERSON_DATASET}.classification_raw_person_{timestamp}`"
    links = f"`{PERSON_DATASET}.cit_links_raw_person_{timestamp}`"
    upper = max_ids if max_ids is not None else 10**9
    sql = f"""
    CREATE TEMP TABLE axels AS
    WITH base AS (
      SELECT author_id, ANY_VALUE(int_id) AS int_id, ANY_VALUE(name) AS name
      FROM {metadata}
      WHERE TRIM(IFNULL(name, '')) != ''
      GROUP BY author_id
    ),
    rep AS (
      SELECT author_id, int_id, name, LOWER(TRIM(name)) AS name_key
      FROM base
      QUALIFY COUNT(*) OVER (PARTITION BY LOWER(TRIM(name))) BETWEEN {min_ids} AND {upper}
    )
    SELECT author_id, int_id, name, name_key
    FROM rep
    WHERE MOD(ABS(FARM_FINGERPRINT(name_key)), {buckets}) = {bucket};

    CREATE TEMP TABLE papers AS
    SELECT DISTINCT
      pa.AuthorId AS author_id,
      pa.PublicationId AS publication_id,
      p.PublishedYear AS year
    FROM `{AIRAK}.PublicationAuthor` pa
    JOIN axels a ON a.author_id = pa.AuthorId
    JOIN `{AIRAK}.Publication` p ON p.PublicationId = pa.PublicationId
    WHERE pa.AuthorId IS NOT NULL;

    CREATE TEMP TABLE coauthors AS
    SELECT DISTINCT focus.author_id AS axel_id, pa.AuthorId AS coauthor_id
    FROM papers focus
    JOIN axels focus_name ON focus_name.author_id = focus.author_id
    JOIN `{AIRAK}.PublicationAuthor` pa
      ON pa.PublicationId = focus.publication_id
    LEFT JOIN axels same_name
      ON same_name.author_id = pa.AuthorId
     AND same_name.name_key = focus_name.name_key
    WHERE pa.AuthorId IS NOT NULL
      AND pa.AuthorId != focus.author_id
      AND same_name.author_id IS NULL;

    CREATE TEMP TABLE orcids AS
    SELECT s.AuthorId AS author_id, STRING_AGG(DISTINCT s.SourceValue, ',') AS orcid
    FROM `{AIRAK}.AuthorSource` s
    JOIN axels a ON a.author_id = s.AuthorId
    WHERE s.SourceId = 10
    GROUP BY s.AuthorId;

    CREATE TEMP TABLE coauthor_counts AS
    SELECT axel_id AS author_id, COUNT(DISTINCT coauthor_id) AS n_coauthors
    FROM coauthors
    GROUP BY axel_id;

    CREATE TEMP TABLE shared_papers AS
    SELECT p1.author_id AS lo, p2.author_id AS hi, COUNT(DISTINCT p1.publication_id) AS n
    FROM papers p1
    JOIN papers p2
      ON p2.publication_id = p1.publication_id
     AND p1.author_id < p2.author_id
    JOIN axels a1 ON a1.author_id = p1.author_id
    JOIN axels a2 ON a2.author_id = p2.author_id AND a2.name_key = a1.name_key
    GROUP BY lo, hi;

    CREATE TEMP TABLE shared_coauthors AS
    SELECT c1.axel_id AS lo, c2.axel_id AS hi, COUNT(DISTINCT c1.coauthor_id) AS n
    FROM coauthors c1
    JOIN axels a1 ON a1.author_id = c1.axel_id
    JOIN coauthors c2
      ON c2.coauthor_id = c1.coauthor_id
     AND c2.axel_id > c1.axel_id
    JOIN axels a2 ON a2.author_id = c2.axel_id AND a2.name_key = a1.name_key
    GROUP BY lo, hi;

    CREATE TEMP TABLE citations AS
    SELECT
      citing.author_id AS citing_author,
      cited.author_id AS cited_author,
      COUNT(DISTINCT pc.PublicationId) AS n
    FROM `{AIRAK}.PublicationCitation` pc
    JOIN papers citing ON citing.publication_id = pc.PublicationId
    JOIN papers cited ON cited.publication_id = pc.CitedPublicationId
    JOIN axels a1 ON a1.author_id = citing.author_id
    JOIN axels a2
      ON a2.author_id = cited.author_id
     AND a2.name_key = a1.name_key
    WHERE pc.PublicationId != pc.CitedPublicationId
      AND citing.author_id != cited.author_id
    GROUP BY citing_author, cited_author;

    CREATE TEMP TABLE org_pairs AS
    WITH aff AS (
      SELECT DISTINCT ao.AuthorId AS author_id, ao.OrganizationId AS org_id, a.name_key
      FROM `{AIRAK}.AuthorOrganization` ao
      JOIN axels a ON a.author_id = ao.AuthorId
    ),
    org_counts AS (
      SELECT org_id, name_key, COUNT(*) AS n
      FROM aff
      GROUP BY org_id, name_key
      HAVING COUNT(*) BETWEEN 2 AND {SHARED_ORG_MAX_AUTHORS}
    )
    SELECT x.author_id AS lo, y.author_id AS hi, COUNT(DISTINCT x.org_id) AS n
    FROM aff x
    JOIN org_counts c ON c.org_id = x.org_id AND c.name_key = x.name_key
    JOIN aff y
      ON y.org_id = x.org_id
     AND y.name_key = x.name_key
     AND y.author_id > x.author_id
    GROUP BY lo, hi;

    CREATE TEMP TABLE linkw AS
    SELECT l.int_id1, l.int_id2, MAX(l.weight) AS weight
    FROM {links} l
    WHERE l.int_id1 IN (SELECT int_id FROM axels)
      AND l.int_id2 IN (SELECT int_id FROM axels)
    GROUP BY l.int_id1, l.int_id2;

    CREATE TEMP TABLE pair_rows AS
    SELECT
      lo.author_id AS lo_id,
      hi.author_id AS hi_id,
      lo.name_key AS name_key,
      IFNULL(sp.n, 0) AS sp,
      IFNULL(sc.n, 0) AS sc,
      IFNULL(l2h.n, 0) AS l2h,
      IFNULL(h2l.n, 0) AS h2l,
      IFNULL(op.n, 0) AS orgs,
      CASE
        WHEN clo.int_id IS NULL OR chi.int_id IS NULL THEN 'not in run'
        WHEN clo.micro = chi.micro THEN 'same micro'
        WHEN clo.meso = chi.meso THEN 'same meso'
        WHEN clo.macro = chi.macro THEN 'same macro'
        ELSE 'different macro'
      END AS community,
      IFNULL(lw.weight, 0) AS weight
    FROM axels lo
    JOIN axels hi
      ON hi.name_key = lo.name_key
     AND lo.author_id < hi.author_id
    LEFT JOIN shared_papers sp ON sp.lo = lo.author_id AND sp.hi = hi.author_id
    LEFT JOIN shared_coauthors sc ON sc.lo = lo.author_id AND sc.hi = hi.author_id
    LEFT JOIN citations l2h ON l2h.citing_author = lo.author_id AND l2h.cited_author = hi.author_id
    LEFT JOIN citations h2l ON h2l.citing_author = hi.author_id AND h2l.cited_author = lo.author_id
    LEFT JOIN orcids olo ON olo.author_id = lo.author_id
    LEFT JOIN orcids ohi ON ohi.author_id = hi.author_id
    LEFT JOIN {classif} clo ON clo.int_id = lo.int_id
    LEFT JOIN {classif} chi ON chi.int_id = hi.int_id
    LEFT JOIN linkw lw ON lw.int_id1 = lo.int_id AND lw.int_id2 = hi.int_id
    LEFT JOIN org_pairs op ON op.lo = lo.author_id AND op.hi = hi.author_id
    WHERE IFNULL(sp.n, 0) + IFNULL(sc.n, 0) + IFNULL(l2h.n, 0) + IFNULL(h2l.n, 0) > 0
       OR (olo.orcid IS NOT NULL AND ohi.orcid IS NOT NULL)
       OR clo.micro = chi.micro
       OR (op.n IS NOT NULL AND clo.meso = chi.meso);

    CREATE TEMP TABLE keep_keys AS
    SELECT DISTINCT name_key FROM pair_rows;

    SELECT kind, a, b, c, d, e, name_key FROM (
      SELECT
        'author' AS kind,
        CAST(axels.author_id AS STRING) AS a,
        axels.name AS b,
        CAST(COUNT(DISTINCT papers.publication_id) AS STRING) AS c,
        CONCAT(
          IFNULL(CAST(MIN(papers.year) AS STRING), ''), '|',
          IFNULL(CAST(MAX(papers.year) AS STRING), ''), '|',
          IFNULL(orcids.orcid, ''), '|',
          CAST(IFNULL(coauthor_counts.n_coauthors, 0) AS STRING)
        ) AS d,
        CAST(NULL AS STRING) AS e,
        axels.name_key
      FROM axels
      JOIN keep_keys k ON k.name_key = axels.name_key
      LEFT JOIN papers ON papers.author_id = axels.author_id
      LEFT JOIN orcids ON orcids.author_id = axels.author_id
      LEFT JOIN coauthor_counts ON coauthor_counts.author_id = axels.author_id
      GROUP BY axels.author_id, axels.name, axels.name_key, orcids.orcid, coauthor_counts.n_coauthors
      UNION ALL
      SELECT
        'pair',
        CAST(lo_id AS STRING),
        CAST(hi_id AS STRING),
        CONCAT(CAST(sp AS STRING), '|', CAST(sc AS STRING), '|', CAST(orgs AS STRING)),
        CONCAT(CAST(l2h AS STRING), '|', CAST(h2l AS STRING)),
        CONCAT(community, '|', CAST(weight AS STRING)),
        name_key
      FROM pair_rows
    )
    """
    client = bigquery.Client(project=BQ_READ_PROJECT, location="EU")
    job = client.query(sql)
    rows = _rows(job)
    people = _rows_to_people(rows)
    print(
        f"Batch ids {min_ids}-{max_ids or 'max'}, bucket {bucket}/{buckets}: "
        f"{len(people):,} names with evidence pairs, "
        f"scanned {(job.total_bytes_processed or 0) / 1e9:.1f} GB",
        flush=True,
    )
    return people


def merged_groups(
    people: dict[str, tuple[list[AuthorProfile], dict[tuple[int, int], PairEvidence]]],
) -> tuple[list[tuple[str, list[int], dict[int, AuthorProfile], list[str]]], list[tuple[str, int, int]], int]:
    """Groups the rules collapse into one person, sorted for stable output.

    Returns (merged_rows, conflict_rows, names_with_a_merge). Each merged row
    is (display name, member AuthorIds, profiles by id, pair reasons).
    """
    merged_rows = []
    conflict_rows = []
    names_with_a_merge = 0
    for _key, (profiles, evidence) in people.items():
        by_id = {profile.author_id: profile for profile in profiles}
        verdicts = {
            pair: decide_pair(by_id[pair[0]], by_id[pair[1]], pair_evidence)
            for pair, pair_evidence in evidence.items()
        }
        groups, conflicts = group_same_people(profiles, verdicts)
        kept = [members for members in groups if len(members) > 1]
        if not kept:
            continue
        names_with_a_merge += 1
        display = max(profiles, key=lambda profile: profile.n_papers).name
        for members in kept:
            reasons = []
            for left_i, left in enumerate(members):
                for right in members[left_i + 1 :]:
                    pair = tuple(sorted((left, right)))
                    verdict = verdicts.get(pair)
                    if verdict is None or verdict.label != "same_person":
                        continue
                    reasons.append(
                        f"{left} / {right}: {verdict.strength} — {verdict.reason}"
                        f"  [{_community_text(evidence[pair])}]"
                    )
            merged_rows.append((display, members, by_id, reasons))
        for left, right in conflicts:
            conflict_rows.append((display, left, right))

    merged_rows.sort(key=lambda item: (item[0].lower(), -len(item[1]), item[1][0]))
    return merged_rows, conflict_rows, names_with_a_merge


def report_merges(
    people: dict[str, tuple[list[AuthorProfile], dict[tuple[int, int], PairEvidence]]],
) -> list[tuple[str, list[int], dict[int, AuthorProfile], list[str]]]:
    """Print only the groups the rules collapse into one person."""
    merged_rows, conflict_rows, names_with_a_merge = merged_groups(people)
    author_ids = {author_id for _name, members, _by_id, _reasons in merged_rows for author_id in members}
    print(
        f"\n{len(people):,} repeated names, {names_with_a_merge:,} contain a merge, "
        f"{len(merged_rows):,} merged groups, {len(author_ids):,} AuthorIds"
    )
    for display, members, by_id, reasons in merged_rows:
        print(f"\n{display}")
        for author_id in members:
            profile = by_id[author_id]
            orcid = ", ".join(sorted(profile.orcids)) or "none"
            years = (
                f"{profile.year_min}–{profile.year_max}"
                if profile.year_min is not None
                else "no years"
            )
            print(
                f"  {author_id}  {profile.n_papers} papers  {years}  ORCID {orcid}"
            )
        for reason in reasons:
            print(f"  {reason}")
    if conflict_rows:
        print(f"\nConflicts: {len(conflict_rows)}")
        for display, left, right in conflict_rows:
            print(f"  {display}: {left} / {right}")
    return merged_rows


DISAMBIGUATION_FIELDS = [
    ("run_timestamp", "STRING", "REQUIRED"),
    ("group_id", "INT64", "REQUIRED"),
    ("name", "STRING", "NULLABLE"),
    ("author_id", "INT64", "REQUIRED"),
    ("n_papers", "INT64", "NULLABLE"),
    ("year_min", "INT64", "NULLABLE"),
    ("year_max", "INT64", "NULLABLE"),
    ("orcid", "STRING", "NULLABLE"),
    ("n_coauthors", "INT64", "NULLABLE"),
    ("group_size", "INT64", "NULLABLE"),
    ("merge_reasons", "STRING", "NULLABLE"),
]


def write_merged_groups(
    timestamp: str,
    merged_rows: list[tuple[str, list[int], dict[int, AuthorProfile], list[str]]],
    client=None,
) -> str:
    """Write merged groups to the raw person dataset, one row per AuthorId.

    Destination: raw_citation_network_data_person.author_disambiguation_person_{timestamp}.
    Only that run's table is written (WRITE_TRUNCATE on the load); no other
    table is touched. Returns the fully-qualified destination.
    """
    if not re.fullmatch(r"\d{8}_\d{6}", timestamp or ""):
        raise SystemExit(f"timestamp must look like YYYYMMDD_HHMMSS, got {timestamp!r}")
    dest = f"{PERSON_DATASET}.author_disambiguation_person_{timestamp}"
    rows = []
    for group_id, (display, members, by_id, reasons) in enumerate(
        merged_rows, start=1
    ):
        joined_reasons = "; ".join(reasons)
        for author_id in members:
            profile = by_id[author_id]
            rows.append(
                {
                    "run_timestamp": timestamp,
                    "group_id": group_id,
                    "name": display,
                    "author_id": int(author_id),
                    "n_papers": int(profile.n_papers),
                    "year_min": profile.year_min,
                    "year_max": profile.year_max,
                    "orcid": ", ".join(sorted(profile.orcids)),
                    "n_coauthors": int(profile.n_coauthors),
                    "group_size": len(members),
                    "merge_reasons": joined_reasons,
                }
            )
    bq = client or bigquery.Client(project=BQ_READ_PROJECT, location="EU")
    schema = [
        bigquery.SchemaField(name, typ, mode=mode)
        for name, typ, mode in DISAMBIGUATION_FIELDS
    ]
    job_config = bigquery.LoadJobConfig(
        schema=schema,
        write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
        source_format=bigquery.SourceFormat.NEWLINE_DELIMITED_JSON,
    )
    job = bq.load_table_from_json(rows, dest, job_config=job_config)
    job.result()
    print(
        f"\nWrote {len(rows):,} AuthorIds in {len(merged_rows):,} merged groups to {dest}",
        flush=True,
    )
    return dest


def main() -> None:
    parser = argparse.ArgumentParser(description="Group same-name AIRAK authors into people.")
    parser.add_argument("--name", default="", help="Exact author name, case insensitive.")
    parser.add_argument("--timestamp", default="", help="Person-network run YYYYMMDD_HHMMSS.")
    parser.add_argument("--self-check", action="store_true", help="Run the Cleeremans fixtures only.")
    parser.add_argument(
        "--all",
        action="store_true",
        help=(
            "Score every repeated name in the person-network run, print the "
            "merged groups, and write them to "
            "raw_citation_network_data_person.author_disambiguation_person_<timestamp>."
        ),
    )
    args = parser.parse_args()
    self_check()
    if args.self_check and not args.name and not args.all:
        return
    if args.all:
        if not args.timestamp:
            raise SystemExit("Pass --timestamp with --all.")
        groups = report_merges(_fetch_network(args.timestamp))
        write_merged_groups(args.timestamp, groups)
        return
    if not args.name or not args.timestamp:
        raise SystemExit("Pass --name and --timestamp, --all and --timestamp, or --self-check.")
    profiles, evidence = _fetch(args.name, args.timestamp)
    report(profiles, evidence)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.stderr.write("Author identity check failed\n")
        raise

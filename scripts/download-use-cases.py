"""
Search for, resolve and download what the ECS, TCR and TCRE analyses need

A one-off bulk download, separate from the daily job (`drive-daily.py`): nothing here
tracks changes or sends email. Everything is done by esmporium; this script only
states the requirements and calls each stage in turn.

```text
search      every leaf of every requirement, CMIP5/6/7, saved with its files
resolve     loop: solve -> find parents / find aux / enrich -> solve again,
            until nothing is left to look up (or --max-rounds)
plan        what the satisfied groups would download, and how big it is
download    fetch the plan, resumably
health      what the search indexes and data nodes have been like for us
```

Run them one at a time, or all in order:

    DB=/data/cmip/use-cases.sqlite
    uv run python scripts/download-use-cases.py all --db $DB --root /data/cmip/files
    uv run python scripts/download-use-cases.py resolve --db $DB  # after a crash
    uv run python scripts/download-use-cases.py plan --db $DB --root ...  # size only
    uv run python scripts/download-use-cases.py health --db ...

Every stage is safe to re-run. The search saves into the database (a repeat adds
nothing new), parents/aux/enrichment are only looked up for what the solve says is
missing, and the download skips files already on disk with the right size.

**Learning from the nodes.** Every search, header read and download attempt is
recorded in the database, and every stage builds its selector from those records just
before it runs: the search indexes are ordered by response time, header reads by
reliability then latency, and downloads by reliability then throughput, re-read every
few minutes for as long as the download runs. A node that answered badly in the search
or during enrichment is therefore already ranked down by the time the download starts.

Progress is logged to stdout and to `<db>.log` next to the database. Each resolve round
writes every requirement's full explanation to `<db>-reports/`.
"""

from __future__ import annotations

import argparse
import datetime
import logging
import sys
import threading
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

import httpx
from esmporium.datasets import TimeDelta, TimeStep
from esmporium.db import (
    DatabaseCatalogue,
    aggregate_data_node_health,
    aggregate_header_read_health,
    aggregate_host_health,
    build_header_facts_provider,
    build_header_read_health_selector,
    build_parent_searcher_with_file_access,
    build_refreshing_data_node_health_selector,
    build_result_processor_with_file_access,
    configure_sqlite_for_concurrency,
    download_planned_files,
    download_summary,
    enrich_by_id,
    find_aux_by_id,
    find_parents_by_id,
    plan_downloads_by_id,
    record_data_node_calls,
    record_search_api_calls,
)
from esmporium.db.migrate import upgrade_to_head
from esmporium.db.search_health import build_health_selector
from esmporium.headers.sources import ReadBudget
from esmporium.query import Query
from esmporium.requirements import (
    CLOSEST_FIRST,
    FIXED_FIRST,
    NEWEST_VERSION,
    Ancestors,
    Aux,
    Covers,
    Leaf,
    Requirement,
    SameModelGrid,
    SameTimeRange,
    Scope,
    SolveResult,
    SpansFromBranchPoint,
    all_of,
    leaf,
    optional,
    requirement,
    scope,
    solve,
)
from esmporium.search import search, search_single_project
from sqlmodel import Session, create_engine

logger = logging.getLogger("download-use-cases")

# ----------------------------------------------------------------------- requirements
#
# Adapted from esmporium's `tests/unit/requirements/use_cases.py` (ECS, TCR,
# TCRE_FLAT10, TCRE_1PCT). Differences, as agreed on 2026-12-18:
#
# - ECS and TCR: the control only has to hold the N years from the branch point
#   (`Covers` in overlap mode), not the whole forced run.
# - Every aux is optional: cell areas and land/sea fractions are wanted, never required.
# - Grouped by project as well, so a model name used in two CMIP eras is two groups.

PROJECTS = ("CMIP5", "CMIP6", "CMIP7")

MONTHLY = Query(project=PROJECTS, reporting_interval="mon")

CONTROL = ("piControl", "esm-piControl")

TO_CONTROL = Ancestors(until=Query(experiment=CONTROL), role="control")

GROUP_BY = ("project", "model", "variant_label")

NO_PAD = (TimeDelta(0, TimeStep.YEARS), TimeDelta(0, TimeStep.YEARS))
TWENTY_YEARS_EITHER_SIDE = (
    TimeDelta(20, TimeStep.YEARS),
    TimeDelta(20, TimeStep.YEARS),
)

CONTROL_COVERS_WHOLE_RUN = Covers(
    role="control",
    target="self",
    mode="containment",
    pad=NO_PAD,
    ideal_pad=TWENTY_YEARS_EITHER_SIDE,
)
"""The control covers every year of the run, ideally with 20 years either side"""


def years_from_branch(years: int) -> list[Covers | SpansFromBranchPoint]:
    """Get the checks that the run, and its control, hold `years` from the branch"""
    length = TimeDelta(years, TimeStep.YEARS)
    return [
        SpansFromBranchPoint(role="self", at_least=length),
        Covers(
            role="control",
            target="self",
            mode="overlap",
            min_overlap=length,
            pad=NO_PAD,
        ),
    ]


def atmos(variable: str) -> Leaf:
    """Get an atmosphere variable, with its cell areas and land fraction if published"""
    return leaf(Query(variable=variable), variable).with_aux(
        Aux(variable="areacella", required=False),
        Aux(variable="sftlf", required=False),
    )


def land(variable: str) -> Leaf:
    """Get a land variable, with its cell areas and land fraction if published"""
    return atmos(variable)


def ocean(variable: str) -> Leaf:
    """Get an ocean variable, with its cell areas and sea fraction if published"""
    return leaf(Query(variable=variable), variable).with_aux(
        Aux(variable="areacello", required=False),
        Aux(variable="sftof", required=False),
    )


GREGORY_VARIABLES = ("tas", "rsdt", "rlut", "rsut")


def abrupt(name: str, experiments: str | tuple[str, ...]) -> Scope:
    """One abrupt CO2 experiment's Gregory variables, 150 years from the branch"""
    return scope(
        name,
        all_of(*(atmos(variable) for variable in GREGORY_VARIABLES))
        .where(Query(experiment=experiments))
        .with_lineage(TO_CONTROL)
        .with_constraints(*years_from_branch(150)),
        constraints=[SameTimeRange(roles=GREGORY_VARIABLES)],
    )


def build_use_cases(model: str | None = None) -> dict[str, Requirement]:
    """
    Get the four requirements, keyed by the name used on the command line

    `model` narrows every one to a single model, for a smoke test. The requirement
    names change with it, so a narrowed run is stored apart from the full one.
    """
    where = (
        MONTHLY
        if model is None
        else Query(project=PROJECTS, reporting_interval="mon", model=model)
    )
    suffix = "" if model is None else f"{model}-"

    ECS = requirement(
        name=f"use-case-{suffix}ecs",
        tree=all_of(
            # CMIP5 spells it without the hyphen.
            abrupt("abrupt4x", ("abrupt-4xCO2", "abrupt4xCO2")),
            optional(abrupt("abrupt2x", "abrupt-2xCO2")),
            optional(abrupt("abrupt0p5x", "abrupt-0p5xCO2")),
        ),
        where=where,
        group_by=GROUP_BY,
    )

    TCR = requirement(
        name=f"use-case-{suffix}tcr",
        tree=(
            atmos("tas")
            .where(Query(experiment="1pctCO2"))
            .with_lineage(TO_CONTROL)
            .with_constraints(*years_from_branch(80))
        ),
        where=where,
        group_by=GROUP_BY,
    )

    TCRE_FLAT10 = requirement(
        name=f"use-case-{suffix}tcre-flat10",
        tree=(
            atmos("tas")
            .where(Query(experiment="esm-flat10"))
            .with_lineage(TO_CONTROL)
            .with_constraints(CONTROL_COVERS_WHOLE_RUN)
        ),
        where=where,
        group_by=GROUP_BY,
    )

    TCRE_1PCT = requirement(
        name=f"use-case-{suffix}tcre-1pct",
        tree=(
            all_of(atmos("tas"), ocean("fgco2"), land("nbp"))
            .where(Query(experiment="1pctCO2"))
            .with_lineage(TO_CONTROL)
            .with_constraints(CONTROL_COVERS_WHOLE_RUN)
        ),
        where=where,
        group_by=GROUP_BY,
    )

    return {
        "ecs": ECS,
        "tcr": TCR,
        "tcre-flat10": TCRE_FLAT10,
        "tcre-1pct": TCRE_1PCT,
    }


USE_CASES = build_use_cases()

# --------------------------------------------------------------------------- plumbing

TIMEOUT = 120.0
"""Seconds to wait for any one node, search or data"""


def open_engine(db: Path):
    """Open the database, creating and migrating it if new"""
    db.parent.mkdir(parents=True, exist_ok=True)
    engine = configure_sqlite_for_concurrency(create_engine(f"sqlite:///{db}"))
    upgrade_to_head(engine)
    return engine


def chosen(args: argparse.Namespace) -> dict[str, Requirement]:
    """Get the requirements this run is about"""
    every = build_use_cases(args.model)
    return {name: every[name] for name in args.use_case}


@contextmanager
def http_client() -> Iterator[httpx.Client]:
    """Open one HTTP client, with the same patience for every node"""
    with httpx.Client(follow_redirects=True, timeout=TIMEOUT) as client:
        yield client


def fmt_bytes(n: int) -> str:
    """Format a byte count for a person"""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":  # noqa: PLR2004
            return f"{n:,.1f} {unit}"
        n /= 1024
    raise AssertionError  # pragma: no cover


DEAD_AFTER_CALLS = 3
"""An index which has failed this many calls, and never answered, is skipped"""


def search_selector_for(engine):
    """
    Esmporium's health selector, minus the indexes that have never answered us

    `build_health_selector` orders indexes by response time but still asks every one,
    and asking every index is what `--every-index` does. Measured 2026-12-18: DKRZ's
    index timed out on every call (30 s, retried), which cost each of ECS's 36
    sub-searches minutes; CEDA's answered 404. An index that has failed at least
    `DEAD_AFTER_CALLS` calls and succeeded on none is left out. Built fresh at each
    stage, so one that recovers is asked again on the next run.
    """
    health = aggregate_host_health(engine)
    dead = {
        host
        for host, h in health.items()
        if h.n_success == 0 and h.n_calls >= DEAD_AFTER_CALLS
    }
    if dead:
        logger.info(
            "skipping search indexes that have never answered: %s", sorted(dead)
        )
    ranked = build_health_selector(engine)

    def select(canonical, attempt: int):
        alive = 0
        underlying = 0
        while (facade := ranked(canonical, underlying)) is not None:
            underlying += 1
            if facade.search_api.host in dead:
                continue
            if alive == attempt:
                return facade
            alive += 1
        return None

    return select


class DeferredSearchHealth:
    """
    Search API call records, held until no write transaction is open

    Works around an esmporium deadlock on SQLite (found 2026-12-18, worth an issue):
    `build_result_processor_with_file_access` asks for the files of a page *inside*
    the transaction that saved the page, and calls the observer for each file
    request. `record_search_api_calls` opens its own session to write the record, so
    it waits on the lock its own caller holds until SQLite's busy timeout gives up
    ("database is locked"). The parent and aux walks hold their session open in the
    same way. So calls are collected here and written with `flush` once the work
    which held the lock has committed. Nothing is lost; records just land later.
    """

    def __init__(self, engine) -> None:
        self._write = record_search_api_calls(engine)
        self._pending: list = []
        self._lock = threading.Lock()

    def __call__(self, call) -> None:
        """Hold one call record"""
        with self._lock:
            self._pending.append(call)

    def flush(self) -> None:
        """Write every held call record"""
        with self._lock:
            pending, self._pending = self._pending, []
        for call in pending:
            self._write(call)


# ----------------------------------------------------------------------------- stages


def stage_search(engine, requirements: dict[str, Requirement], args) -> None:
    """Search every leaf of every requirement, saving datasets and their files"""
    observer = DeferredSearchHealth(engine)
    with http_client() as client:

        @contextmanager
        def save_with_files():
            with Session(engine) as session:
                inner = build_result_processor_with_file_access(
                    session, client=client, api_call_observer=observer
                )

                def processor(facade, parsed_documents) -> None:
                    inner(facade, parsed_documents)  # commits
                    observer.flush()

                yield processor

        for name, req in requirements.items():
            # Rebuilt per requirement, so what the last one learnt about the indexes
            # orders the next.
            selector = search_selector_for(engine)
            logger.info("search: %s", name)
            started = datetime.datetime.now()
            outcomes = search(
                req,
                selector,
                stop_at_first_result=not args.every_index,
                client=client,
                api_call_observer=observer,
                processor_factory=save_with_files,
                max_workers=args.search_workers,
                warn_on_pagination=False,
            )
            for outcome in outcomes:
                logger.info(
                    "  %-40s %-6s answered=%s",
                    ",".join(outcome.roles),
                    outcome.project,
                    outcome.answered,
                )
            observer.flush()
            logger.info(
                "search: %s done in %s", name, datetime.datetime.now() - started
            )


def summarise(name: str, result: SolveResult) -> str:
    """Summarise one solve in a line"""
    waiting = Counter(group.status.value for group in result.couldnt_answer.values())
    return (
        f"{name}: satisfied={len(result.satisfied)} "
        f"unsatisfied={len(result.unsatisfied)} ambiguous={len(result.ambiguous)} "
        f"couldnt_answer={len(result.couldnt_answer)} {dict(waiting) or ''}"
    )


def write_reports(reports: Path, results: dict[str, SolveResult], label: str) -> None:
    """Write each requirement's full explanation"""
    reports.mkdir(parents=True, exist_ok=True)
    for name, result in results.items():
        (reports / f"{name}-{label}.txt").write_text(result.explain())


def solve_all(engine, requirements: dict[str, Requirement]) -> dict[str, SolveResult]:
    """Solve every requirement against the database"""
    catalogue = DatabaseCatalogue(engine)
    return {name: solve(req, catalogue) for name, req in requirements.items()}


def aux_searcher(selector, client, observer):
    """
    Search for aux datasets and save them *with their files*

    esmporium's default aux searcher saves the datasets only, so the cell areas it
    links would plan zero files to download. Injected through `find_aux_by_id`'s
    `searcher` seam until esmporium does this itself.
    """

    def searcher(session: Session, query) -> None:
        search_single_project(
            query,
            selector,
            client=client,
            api_call_observer=observer,
            processor=build_result_processor_with_file_access(
                session, client=client, api_call_observer=observer
            ),
            warn_on_pagination=False,
        )

    return searcher


HEADER_BUDGET = ReadBudget(max_requests=128, max_bytes=8 * 1024 * 1024)
"""
Up from esmporium's 8 requests / 1 MiB for a header alone

Measured 2026-12-18 on CMIP6 ACCESS-CM2 `tas`: a netCDF-4 file written a step at a
time spreads its metadata through the file. The 1pctCO2 file needed more than 8
requests; the 449 MB piControl file needed more than 64 and fewer than 128 (188
requests and 12 MB over the whole enrichment, 137 s from CEDA). Only a file which
needs them spends them.
"""

AUX_LINKER = SameModelGrid(rank=(*CLOSEST_FIRST, *FIXED_FIRST, *NEWEST_VERSION))
"""
Which cell areas / fractions go with which data

esmporium's default `SameModelGrid()` ranks nothing, so a model publishing `areacella`
for every experiment (ACCESS-CM2: 84) ties and links none. Closest run first (same
experiment and variant, then same experiment, ...), fixed fields before time-varying,
then the newest version -- the ranking esmporium's own live test uses.
"""

PARENT_CHUNK = 50
"""Versions per parent walk, so one failure costs at most this many retries"""


def walk_parents(  # noqa: PLR0913
    engine, ids, *, client, observer, search_selector, header_selector
):
    """
    Walk to the control from each of `ids`, setting aside those whose walk raises

    esmporium's walk is all or nothing: one version whose header no node serves
    raises `NoParentFactsProviderError` for the lot, and rolls back everything else
    the walk recorded. So walk in chunks, and walk a failed chunk one by one.

    Returns the ids which failed on their own, with why.
    """
    failed: dict[int, str] = {}

    def one_walk(chunk) -> None:
        with Session(engine) as session:
            walk = find_parents_by_id(
                session,
                chunk,
                until_experiment=CONTROL,
                selector=search_selector,
                client=client,
                api_call_observer=observer,
                searcher=build_parent_searcher_with_file_access(
                    selector=search_selector, client=client, api_call_observer=observer
                ),
                facts_provider=build_header_facts_provider(
                    client=client, selector=header_selector, budget=HEADER_BUDGET
                ),
            )
            session.commit()
        observer.flush()
        logger.info(
            "  %d version(s): linked=%d ambiguous=%d variable_gaps=%d",
            len(chunk),
            len(walk.linked),
            len(walk.ambiguous),
            len(walk.variable_gaps),
        )

    for start in range(0, len(ids), PARENT_CHUNK):
        chunk = ids[start : start + PARENT_CHUNK]
        try:
            one_walk(chunk)
            continue
        except Exception as error:
            observer.flush()
            if len(chunk) == 1:
                failed[chunk[0]] = f"{type(error).__name__}: {error}"
                continue
            logger.warning(
                "  a walk of %d version(s) failed (%s), walking them one by one",
                len(chunk),
                type(error).__name__,
            )
        for each in chunk:
            try:
                one_walk([each])
            except Exception as error:
                observer.flush()
                failed[each] = f"{type(error).__name__}: {error}"

    for version_id, why in failed.items():
        logger.warning("  parents of version %d not found: %s", version_id, why[:300])
    return failed


def stage_resolve(engine, requirements, args) -> dict[str, SolveResult]:
    """
    Solve, look up whatever the solve says is missing, and solve again

    Each input is tried once per run: one which could not be resolved (no node
    serves its header, no aux published) would otherwise be asked for every round.
    A later run tries it again, with whatever the nodes have learnt since.
    """
    observer = DeferredSearchHealth(engine)
    reports = args.db.parent / f"{args.db.stem}-reports"
    tried_parents: set = set()
    tried_aux: set = set()
    tried_enrich: set = set()
    unresolved: dict[int, str] = {}

    with http_client() as client:
        results = solve_all(engine, requirements)
        for round_ in range(1, args.max_rounds + 1):
            for name, result in results.items():
                logger.info("round %d: %s", round_, summarise(name, result))
            write_reports(reports, results, f"round{round_:02d}")

            def new(inputs, tried):
                fresh = [i for i in dict.fromkeys(inputs) if i not in tried]
                tried.update(fresh)
                return fresh

            parents = new(
                sorted(
                    i for r in results.values() for i in r.find_parents_by_id_inputs
                ),
                tried_parents,
            )
            aux = new(
                (i for r in results.values() for i in r.find_aux_by_id_inputs),
                tried_aux,
            )
            enrich = new(
                (i for r in results.values() for i in r.enrich_by_id_inputs),
                tried_enrich,
            )
            if not (parents or aux or enrich):
                logger.info("resolve: settled after %d round(s)", round_)
                break

            # Read fresh every round: what the last round learnt orders this one.
            search_selector = search_selector_for(engine)
            header_selector = build_header_read_health_selector(engine)

            if parents:
                logger.info(
                    "round %d: finding parents of %d version(s)", round_, len(parents)
                )
                unresolved |= walk_parents(
                    engine,
                    parents,
                    client=client,
                    observer=observer,
                    search_selector=search_selector,
                    header_selector=header_selector,
                )

            if aux:
                logger.info("round %d: finding aux for %d input(s)", round_, len(aux))
                with Session(engine) as session:
                    linked = find_aux_by_id(
                        session,
                        aux,
                        linker=AUX_LINKER,
                        selector=search_selector,
                        client=client,
                        api_call_observer=observer,
                        searcher=aux_searcher(search_selector, client, observer),
                    )
                    session.commit()
                observer.flush()
                logger.info(
                    "  found=%d none_found=%d ambiguous=%d",
                    len(linked.found),
                    len(linked.none_found),
                    len(linked.ambiguous),
                )

            if enrich:
                logger.info("round %d: enriching %d input(s)", round_, len(enrich))
                with Session(engine) as session:
                    report = enrich_by_id(
                        session,
                        enrich,
                        client=client,
                        selector=header_selector,
                        header_budget=HEADER_BUDGET,
                    )
                    session.commit()
                logger.info(
                    "  rows=%s cannot_enrich=%d",
                    dict(report.rows_written),
                    len(report.cannot_enrich),
                )
                for each in report.cannot_enrich[:20]:
                    logger.info("    cannot enrich: %s", str(each)[:300])

            results = solve_all(engine, requirements)
        else:
            logger.warning("resolve: still unsettled after %d rounds", args.max_rounds)

    write_reports(reports, results, "final")
    for name, result in results.items():
        logger.info("final: %s", summarise(name, result))
    if unresolved:
        logger.warning(
            "%d version(s) whose parents could not be found this run", len(unresolved)
        )
    logger.info("reports written to %s", reports)
    return results


def stage_plan(engine, requirements, args):
    """Plan what the satisfied groups would download, and log its size"""
    results = solve_all(engine, requirements)
    ids: dict[int, None] = {}
    for name, result in results.items():
        logger.info("plan: %s", summarise(name, result))
        ids.update(dict.fromkeys(result.download_by_id_inputs))

    with Session(engine) as session:
        plan = plan_downloads_by_id(session, ids, args.root)

    sizes = [item.request.expected_size for item in plan]
    unknown = sum(size is None for size in sizes)
    total = sum(size or 0 for size in sizes)
    versions = len({item.dataset_version_id for item in plan})
    logger.info(
        "plan: %d dataset version(s) asked for, %d with files still to fetch, "
        "%d file(s), %s%s",
        len(ids),
        versions,
        len(plan),
        fmt_bytes(total),
        f" (+{unknown} file(s) of unknown size)" if unknown else "",
    )
    if len(ids) > versions:
        logger.info(
            "plan: %d version(s) have nothing to fetch: already here, or no files "
            "recorded for them",
            len(ids) - versions,
        )
    return plan


def stage_download(engine, requirements, args) -> None:
    """Download the plan, ranking data nodes by their health as it goes"""
    plan = stage_plan(engine, requirements, args)
    if not plan:
        logger.info("download: nothing to fetch")
        return

    args.root.mkdir(parents=True, exist_ok=True)
    selector = build_refreshing_data_node_health_selector(engine)
    started = datetime.datetime.now()
    with http_client() as client:
        results = download_planned_files(
            engine,
            plan,
            selector=selector,
            client=client,
            observer=record_data_node_calls(engine),
            max_workers=args.download_workers,
        )
    ok = sum(r.succeeded for r in results)
    logger.info(
        "download: %d of %d file(s) fetched in %s",
        ok,
        len(results),
        datetime.datetime.now() - started,
    )
    with Session(engine) as session:
        summary = download_summary(session)
    logger.info("download: %s", summary)


def stage_health(engine, requirements, args) -> None:
    """
    Print how the indexes and data nodes have behaved, from the call records

    Every number is esmporium's own aggregate (`aggregate_host_health`,
    `aggregate_header_read_health`, `aggregate_data_node_health`), over all time unless
    --days is given. These are the same aggregates the selectors rank by.
    """
    since = None if args.days is None else datetime.timedelta(days=args.days)

    def pct(x) -> str:
        return "-" if x is None else f"{100 * x:5.1f}%"

    def num(x, fmt=".2f") -> str:
        return "-" if x is None else format(x, fmt)

    print("== search indexes (every call, all time) ==")
    print(f"{'host':32} {'calls':>7} {'ok':>7} {'median s':>9}")
    for host, h in sorted(
        aggregate_host_health(engine).items(), key=lambda kv: -kv[1].success_rate
    ):
        print(
            f"{host:32} {h.n_calls:7d} {pct(h.success_rate):>7} "
            f"{num(h.median_response_time_seconds):>9}"
        )

    print("\n== header reads (parents, enrichment) ==")
    print(f"{'data node':32} {'calls':>7} {'ok':>7} {'median s':>9} {'timeouts':>9}")
    for node, h in sorted(
        aggregate_header_read_health(engine, since=since).items(),
        key=lambda kv: -kv[1].n_calls,
    ):
        print(
            f"{node:32} {h.n_calls:7d} {pct(h.success_rate):>7} "
            f"{num(h.median_seconds):>9} {h.n_timeout:9d}"
        )

    print("\n== downloads ==")
    print(
        f"{'data node':32} {'calls':>7} {'failed':>7} {'MB/s':>7} {'fetched':>12} "
        f"{'timeouts':>9} {'bad sum':>8}"
    )
    for node, h in sorted(
        aggregate_data_node_health(engine, since=since).items(),
        key=lambda kv: -kv[1].total_bytes,
    ):
        print(
            f"{node:32} {h.n_calls:7d} {pct(h.failure_rate):>7} "
            f"{num(h.median_throughput_mb_per_s):>7} {fmt_bytes(h.total_bytes):>12} "
            f"{h.n_timeout:9d} {h.n_checksum_failed:8d}"
        )

    with Session(engine) as session:
        summary = download_summary(session)
    print("\n== download queue ==")
    for status, n in sorted(summary.n_by_status.items()):
        print(
            f"{status:12} {n:7d} files "
            f"{fmt_bytes(summary.bytes_by_status.get(status, 0)):>12}"
        )


STAGES = {
    "search": stage_search,
    "resolve": stage_resolve,
    "plan": stage_plan,
    "download": stage_download,
    "health": stage_health,
}

# ------------------------------------------------------------------------------- main


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    """Parse the command line"""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("stage", choices=[*STAGES, "all"])
    parser.add_argument("--db", type=Path, required=True, help="SQLite database file")
    parser.add_argument("--root", type=Path, help="Where downloaded files go")
    parser.add_argument(
        "--use-case",
        action="append",
        choices=list(USE_CASES),
        help="Only these (repeatable). Default: all four.",
    )
    parser.add_argument("--model", help="Narrow to one model, e.g. for a smoke test")
    parser.add_argument(
        "--every-index",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Ask every search index, not just the first to answer (default: on)",
    )
    parser.add_argument("--search-workers", type=int, default=4)
    parser.add_argument("--download-workers", type=int, default=8)
    parser.add_argument("--max-rounds", type=int, default=12)
    parser.add_argument("--days", type=float, help="health: only the last N days")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    args.use_case = args.use_case or list(USE_CASES)
    args.db = args.db.resolve()
    if args.stage in ("plan", "download", "all") and args.root is None:
        parser.error(f"{args.stage} needs --root")
    if args.root is not None:
        args.root = args.root.resolve()
    return args


def setup_logging(args: argparse.Namespace) -> None:
    """Log to stdout and to `<db>.log`"""
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    handlers: list[logging.Handler] = [
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(args.db.with_suffix(".log")),
    ]
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if args.verbose else logging.INFO)
    for handler in handlers:
        handler.setFormatter(fmt)
        root.addHandler(handler)
    # Per-request chatter.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def main(argv: Sequence[str] | None = None) -> None:
    """Run the stage(s) asked for"""
    args = parse_args(argv)
    args.db.parent.mkdir(parents=True, exist_ok=True)
    setup_logging(args)
    engine = open_engine(args.db)
    requirements = chosen(args)
    logger.info(
        "stage=%s use_cases=%s db=%s root=%s",
        args.stage,
        list(requirements),
        args.db,
        args.root,
    )

    stages = ["search", "resolve", "download"] if args.stage == "all" else [args.stage]
    for stage in stages:
        STAGES[stage](engine, requirements, args)


if __name__ == "__main__":
    main()

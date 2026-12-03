"""
Throwaway: fetch CMIP6 HighResMIP coupled `tos` (Omon) for hist-1950 + highres-future

Not part of the tracked job. It touches no database, sends no email, and is not
read by `drive-daily.py`. It asks one ESGF Solr index for the files, prints what it
found, and (with `--download`) hands them to esmporium's own downloader --
`esmporium.downloads.download_files`, used without a database -- so the fetching,
per-node limits, retries, resume and checksum checks are the same code the daily
job relies on.

Why the search is not esmporium's: its tracked search writes to the database, and
on CMIP6's Solr endpoints it does not yet record per-file URLs (see the README). The
search here is one paginated `type=File` request, and each document is read with
esmporium's own `solr_file_access`, so the routes are the same objects either way.

Safe to interrupt and re-run: a file already on disk at its published size is not
handed to the downloader, and a half-finished `.part` is resumed.

Examples (run from the repository root on the server):

    # what exists, per model -- no download
    uv run python scripts/adhoc/highresmip-tos.py

    # one model, dry run then for real
    uv run python scripts/adhoc/highresmip-tos.py --model MPI-ESM1-2-HR
    uv run python scripts/adhoc/highresmip-tos.py --model MPI-ESM1-2-HR --download

    # everything except the two very large ones (~134 GB)
    uv run python scripts/adhoc/highresmip-tos.py --all \
        --exclude EC-Earth3P-VHR --exclude HadGEM3-GC31-HH --download
"""

from __future__ import annotations

import argparse
import logging
import sys
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from esmporium.downloads import (
    DEFAULT_PER_DATA_NODE,
    DownloadRequest,
    DownloadResult,
    FileTarget,
    Route,
    download_files,
    local_path,
    prepare_routes,
    totals,
)
from esmporium.search.apis.esgf1 import solr_file_access

DEFAULT_INDEX = "https://esgf.nci.org.au/esg-search/search"
DEFAULT_ROOT = Path("/data/cmip6-highresmip")
EXPERIMENTS = ("hist-1950", "highres-future")
PAGE = 1000


def _one(value):
    return value[0] if isinstance(value, list) else value


@dataclass
class RemoteFile:
    """One file, with every route any replica publishes for it"""

    model: str
    experiment: str
    member: str
    dataset: str
    """e.g. `CMIP6.HighResMIP.MPI-M.MPI-ESM1-2-HR.hist-1950.r1i1p1f1.Omon.tos.gn`"""
    version: str
    filename: str
    size: int | None
    checksum: str | None
    checksum_type: str | None
    routes: list[Route] = field(default_factory=list)

    def dest(self, root: Path) -> Path:
        """Where it goes: esmporium's layout, the same as the daily downloads"""
        return local_path(root, FileTarget(self.dataset, self.version, self.filename))

    def present(self, root: Path) -> bool:
        """Already on disk at the published size"""
        path = self.dest(root)
        return path.exists() and (self.size is None or path.stat().st_size == self.size)


def search(index: str, models: list[str] | None) -> list[RemoteFile]:
    """Ask the index for every file, merging the replicas of each one"""
    params = {
        "type": "File",
        "project": "CMIP6",
        "activity_id": "HighResMIP",
        "experiment_id": ",".join(EXPERIMENTS),
        "table_id": "Omon",
        "variable_id": "tos",
        "latest": "true",
        "distrib": "true",
        "format": "application/solr+json",
        "limit": PAGE,
    }
    if models:
        params["source_id"] = ",".join(models)

    merged: dict[tuple[str, str, str], RemoteFile] = {}
    offset = 0
    with httpx.Client(timeout=300) as client:
        while True:
            response = client.get(index, params={**params, "offset": offset})
            response.raise_for_status()
            body = response.json()["response"]
            for doc in body["docs"]:
                # `dataset_id` is "<dataset>.v<version>|<data node>"
                dataset, version = _one(doc["dataset_id"]).split("|")[0].rsplit(".v", 1)
                payload = solr_file_access(doc)
                info = payload.files[0]
                key = (dataset, version, info.filename)
                rf = merged.get(key)
                if rf is None:
                    rf = merged[key] = RemoteFile(
                        model=_one(doc["source_id"]),
                        experiment=_one(doc["experiment_id"]),
                        member=_one(doc["member_id"]),
                        dataset=dataset,
                        version=version,
                        filename=info.filename,
                        size=info.size,
                        checksum=info.checksum,
                        checksum_type=info.checksum_type,
                    )
                known = {r.url for r in rf.routes}
                rf.routes.extend(
                    Route(
                        url=a.url,
                        data_node=a.data_node,
                        service=a.service,
                        container_format=a.container_format,
                    )
                    for a in payload.accesses
                    if a.url not in known
                )
            offset += len(body["docs"])
            print(
                f"  searched {offset}/{body['numFound']} file records", file=sys.stderr
            )
            if not body["docs"] or offset >= body["numFound"]:
                break
    return list(merged.values())


def summarise(files: list[RemoteFile], root: Path) -> None:
    """Print one line per model x experiment"""
    table: dict[tuple[str, str], list[RemoteFile]] = defaultdict(list)
    for f in files:
        table[(f.model, f.experiment)].append(f)
    print(
        f"\n{'model':20} {'experiment':15} {'variants':>8} {'files':>6} "
        f"{'size':>11}  {'here':>8}"
    )
    total = here = 0
    for (model, exp), group in sorted(table.items()):
        size = sum(f.size or 0 for f in group)
        got = sum(f.size or 0 for f in group if f.present(root))
        total += size
        here += got
        members = {f.member for f in group}
        print(
            f"{model:20} {exp:15} {len(members):>8} {len(group):>6} "
            f"{size / 1e9:8.2f} GB  {got / 1e9:5.2f} GB"
        )
    print(
        f"\n{len(files)} files, {total / 1e9:.1f} GB in total, "
        f"{here / 1e9:.1f} GB already in {root}"
    )


def main() -> int:
    """Search, summarise and optionally download"""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("--model", action="append", help="source_id; repeatable")
    parser.add_argument(
        "--all",
        action="store_true",
        help="every model (needed for --download without --model)",
    )
    parser.add_argument(
        "--exclude", action="append", default=[], help="source_id to skip; repeatable"
    )
    parser.add_argument(
        "--member",
        action="append",
        help="only these variants, e.g. r1i1p1f1; repeatable",
    )
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--index", default=DEFAULT_INDEX)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--per-data-node", type=int, default=DEFAULT_PER_DATA_NODE)
    parser.add_argument(
        "--download", action="store_true", help="actually fetch (default: list only)"
    )
    args = parser.parse_args()

    if args.download and not (args.model or args.all):
        parser.error(
            "--download needs --model or --all, so nobody pulls 690 GB by accident"
        )

    logging.basicConfig(
        level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )

    files = search(args.index, args.model)
    files = [f for f in files if f.model not in args.exclude]
    if args.member:
        files = [f for f in files if f.member in args.member]
    if not files:
        print("Nothing matched.")
        return 1
    summarise(files, args.root)
    if not args.download:
        print("\nDry run. Add --download to fetch.")
        return 0

    todo = [f for f in files if not f.present(args.root)]
    requests = [
        DownloadRequest(
            routes=prepare_routes(f.routes),
            dest=f.dest(args.root),
            expected_size=f.size,
            checksum=f.checksum,
            checksum_type=f.checksum_type,
        )
        for f in todo
    ]
    wanted = sum(f.size or 0 for f in todo) / 1e9
    print(
        f"\nFetching {len(requests)} files, {wanted:.1f} GB, "
        f"{args.workers} workers, at most {args.per_data_node} per data node"
    )

    start = time.monotonic()
    lock = threading.Lock()
    done = moved = 0

    def on_result(result: DownloadResult) -> None:
        nonlocal done, moved
        with lock:
            done += 1
            if result.fetch is not None:
                moved += result.fetch.bytes_written
                status = f"ok from {result.fetch.route.data_node}"
            else:
                status = f"FAILED {result.last_error}"
            rate = moved / max(time.monotonic() - start, 1) / 1e6
            print(
                f"[{done}/{len(requests)}] {rate:6.1f} MB/s  "
                f"{result.request.label}  {status}",
                flush=True,
            )

    results = download_files(
        requests,
        max_workers=args.workers,
        per_data_node=args.per_data_node,
        on_result=on_result,
    )

    hours = (time.monotonic() - start) / 3600
    failed = [r for r in results if not r.succeeded]
    print(f"\nDone in {hours:.2f} h: {totals(results)}")
    for r in failed:
        print(f"  {r.request.label}: {r.last_error}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

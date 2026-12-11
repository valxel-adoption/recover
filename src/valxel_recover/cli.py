"""valxel-recover: run a job locally, serve the jobs API, or serve the MCP tools.

valxel-recover run ../microservices-demo --store .recover      # offline, parser facts only
valxel-recover run https://github.com/org/repo --live          # through the LLM gateway
valxel-recover estate --store .recover                         # what the estate graph covers
valxel-recover estate --store .recover --forget org/old-repo   # take a retired repo out
valxel-recover catalog --store .recover --out drafts --prefix acme-   # draft domain maps and catalogs
valxel-recover ready acme-orders/api --store .recover --catalog catalog.yaml   # readiness check
valxel-recover serve --store /var/lib/recover                  # the jobs API
valxel-recover mcp --store /var/lib/recover                    # MCP tools over stdio
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from . import catalog, queries, readiness
from .extract import ExtractionClient, GatewayClient, StubClient
from .jobs import Runner, new_job
from .models import RepoScope, RuntimeFact
from .store import FileStore, InMemoryStore, Store


def _store(path: str | None) -> Store:
    return FileStore(Path(path)) if path else InMemoryStore()


def _client(live: bool, job_labels: dict[str, str] | None = None) -> ExtractionClient:
    return GatewayClient(labels=job_labels) if live else StubClient()


def _summary(store: Store, job_id: str) -> dict:
    job = store.get_job(job_id)
    graph = store.get_estate()
    assert job is not None
    out: dict = {
        "job_id": job.job_id,
        "stage": job.stage.value,
        "error": job.error,
        "repos": {k: v.value for k, v in job.repos.items()},
        "counts": job.counts.model_dump(),
    }
    if graph is not None:
        out["components"] = [f"{c.repo}/{c.component}" for c in graph.components]
        out["edges"] = [
            f"{e.source} -> {e.target} [{e.kind.value}] {e.detail} ({e.runtime.value})" for e in graph.edges
        ]
        out["unresolved"] = [f"{e.source} -> ? [{e.kind.value}] {e.detail}" for e in graph.unresolved_calls]
        out["shared_tables"] = graph.shared_tables
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="valxel-recover", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run a Recover job and print the system graph")
    run.add_argument("repos", nargs="+", help="local git repos or https URLs; append @rev to pin a commit")
    run.add_argument("--store", help="directory to keep extracts in, so re-runs skip unchanged units")
    run.add_argument("--live", action="store_true", help="map through the LLM gateway instead of parser facts alone")
    run.add_argument("--data-class", default="general")
    run.add_argument("--runtime", help="JSON file of runtime facts (edges seen at runtime) to reconcile against")
    run.add_argument("--workers", type=int, default=None, help="units mapped at once within a repo (default: the cap)")
    run.add_argument(
        "--path",
        action="append",
        default=[],
        help="recover only components under this path (repeatable; globs like services/payments/**)",
    )
    run.add_argument("--repo-workers", type=int, default=3, help="repos recovered at once")
    run.add_argument("--max-in-flight", type=int, default=16, help="model calls in flight at once, across repos")

    est = sub.add_parser("estate", help="print what the estate graph covers")
    est.add_argument("--store", required=True)
    est.add_argument("--forget", metavar="REPO", help="take a retired repo out of the estate graph")

    cat = sub.add_parser("catalog", help="draft each domain's map entry and catalog from the estate graph")
    cat.add_argument("--store", required=True)
    cat.add_argument("--out", required=True, help="writes domains/<id>.yaml and catalogs/<id>.yaml here")
    cat.add_argument("--prefix", default="", help="enterprise prefix to strip from organization names")
    cat.add_argument("--overrides", help="YAML mapping repo -> domain")
    cat.add_argument("--existing", help="a directory with catalogs/<id>.yaml to keep owners' work from")
    cat.add_argument(
        "--domains-from-owners", action="store_true", help="use each directory's CODEOWNERS team as its domain"
    )

    ready = sub.add_parser("ready", help="check whether a repo is ready for the tool to change it")
    ready.add_argument("repo")
    ready.add_argument("--store", required=True)
    ready.add_argument("--component", action="append", help="a touched component (repeatable; default: all)")
    ready.add_argument("--head", help="head commit of the default branch (read from the repo when omitted)")
    ready.add_argument("--catalog", help="the domain's catalog.yaml")
    ready.add_argument("--adapter", help="YAML describing the repo's deployment adapter")

    serve = sub.add_parser("serve", help="serve the jobs API")
    serve.add_argument("--store", required=True)
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8080)
    serve.add_argument("--live", action="store_true")

    mcp = sub.add_parser("mcp", help="serve the read-only MCP tools over stdio")
    mcp.add_argument("--store", required=True)

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING)

    if args.command == "run":
        scope = []
        for r in args.repos:
            repo, _, rev = r.rpartition("@") if "@" in r and not r.startswith("git@") else (r, "", "")
            scope.append(RepoScope(repo=repo or r, commit=rev or "HEAD", paths=args.path))
        store = _store(args.store)
        runtime = []
        if args.runtime:
            runtime = [RuntimeFact.model_validate(x) for x in json.loads(Path(args.runtime).read_text())]
        job = new_job(scope, args.data_class)
        runner = Runner(
            store,
            _client(args.live, {"job": job.job_id}),
            workers=args.workers,
            repo_workers=args.repo_workers,
            max_in_flight=args.max_in_flight,
        )
        runner.run(job, runtime)
        json.dump(_summary(store, job.job_id), sys.stdout, indent=1)
        print()
        return 0 if job.error is None else 1

    if args.command == "estate":
        store = _store(args.store)
        if args.forget and not Runner(store, StubClient()).forget(args.forget):
            print(f"{args.forget} is not in the estate", file=sys.stderr)
            return 1
        try:
            json.dump(queries.coverage(store), sys.stdout, indent=1)
        except queries.NotFound as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print()
        return 0

    if args.command == "catalog":
        import yaml

        existing = {}
        if args.existing:
            for f in sorted((Path(args.existing) / "catalogs").glob("*.yaml")):
                existing[f.stem] = yaml.safe_load(f.read_text()) or {}
        overrides = yaml.safe_load(Path(args.overrides).read_text()) if args.overrides else None
        try:
            result = catalog.draft(
                _store(args.store),
                prefix=args.prefix,
                overrides=overrides,
                existing=existing,
                owners_as_domains=args.domains_from_owners,
            )
        except queries.NotFound as exc:
            print(str(exc), file=sys.stderr)
            return 1
        out = Path(args.out)
        for kind in ("domains", "catalogs"):
            (out / kind).mkdir(parents=True, exist_ok=True)
            for d, doc in result[kind].items():
                (out / kind / f"{d}.yaml").write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True))
        json.dump({d: c["summary"] for d, c in result["catalogs"].items()}, sys.stdout, indent=1)
        print()
        return 0

    if args.command == "ready":
        import yaml

        cat_entries = None
        if args.catalog:
            doc = yaml.safe_load(Path(args.catalog).read_text()) or {}
            cat_entries = doc.get("components", []) if isinstance(doc, dict) else doc
        adapter = yaml.safe_load(Path(args.adapter).read_text()) if args.adapter else None
        try:
            report = readiness.readiness(
                _store(args.store),
                args.repo,
                components=args.component,
                head=args.head,
                catalog=cat_entries,
                adapter=adapter,
            )
        except queries.NotFound as exc:
            print(str(exc), file=sys.stderr)
            return 1
        json.dump(report, sys.stdout, indent=1)
        print()
        return 0 if report["ready"] else 3

    if args.command == "serve":
        import uvicorn

        from .api import create_app

        store = _store(args.store)
        app = create_app(store, Runner(store, _client(args.live)))
        uvicorn.run(app, host=args.host, port=args.port)
        return 0

    if args.command == "mcp":
        from .mcp_server import build_server

        build_server(_store(args.store)).run()
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

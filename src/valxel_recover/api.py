"""The jobs API the Valxel SDLC tool calls. Jobs run in the background; the tool waits on them the
way it waits on CI and deploys, by polling `GET /v1/jobs/{id}` until the stage is done or failed.

There is one graph per estate. Each job replaces the snapshots of the repos it recovers and rebuilds
the estate graph from every repo's latest snapshot, so batches of repos build up one graph.

Every route but /healthz needs `Authorization: Bearer <VALXEL_RECOVER_API_KEY>`. Local repositories
must sit under VALXEL_RECOVER_REPO_ROOT; anything else must be an https URL, cloned shallow."""

from __future__ import annotations

import hmac
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from pydantic import BaseModel, Field

from . import __version__, catalog, levels, queries, readiness
from .jobs import Runner, new_job
from .models import ExtractStatus, Job, RepoScope, RuntimeFact
from .store import Store


class JobRequest(BaseModel):
    scope: list[RepoScope] = Field(min_length=1, max_length=200)
    data_class: str = "general"
    runtime: list[RuntimeFact] = []


RuntimeFacts = Annotated[list[RuntimeFact], Field(max_length=10_000)]


class DraftRequest(BaseModel):
    prefix: str = ""  # enterprise prefix stripped from organization names ("acme-")
    overrides: dict[str, str] = {}  # repo -> domain, for repos outside the one-organization-per-domain layout
    existing: dict[str, dict[str, Any]] = {}  # domain -> its current catalog.yaml, so owners' work is kept
    owners_as_domains: bool = False  # a component's domain is the team CODEOWNERS gives its directory


class ReadinessRequest(BaseModel):
    repo: str
    components: list[str] | None = None  # default: every component in the repo
    head: str | None = None  # head of the default branch; read from the repo when omitted
    catalog: list[dict[str, Any]] | None = None  # the domain catalog's component entries
    adapter: dict[str, Any] | None = None  # {"name": ..., "capabilities": {"change_set_envs": bool, ...}}


def _check_repo(scope: RepoScope, root: Path | None) -> None:
    if scope.repo.startswith("https://"):
        return
    if root is None:
        raise HTTPException(400, "local repositories are disabled: set VALXEL_RECOVER_REPO_ROOT, or pass an https URL")
    path = Path(scope.repo).expanduser().resolve()
    if not path.is_relative_to(root):
        raise HTTPException(400, f"{scope.repo} is outside the allowed repository root")


def create_app(store: Store, runner: Runner, *, api_key: str | None = None, repo_root: Path | None = None) -> FastAPI:
    key = api_key if api_key is not None else os.environ.get("VALXEL_RECOVER_API_KEY", "")
    root_env = os.environ.get("VALXEL_RECOVER_REPO_ROOT")
    root = repo_root or (Path(root_env).resolve() if root_env else None)
    pool = ThreadPoolExecutor(max_workers=int(os.environ.get("VALXEL_RECOVER_JOB_WORKERS", "2")))
    app = FastAPI(title="Valxel Recover", version=__version__)

    def auth(authorization: str = Header(default="")) -> None:
        if not key:
            raise HTTPException(503, "VALXEL_RECOVER_API_KEY is not set")
        token = authorization.removeprefix("Bearer ").strip()
        if not hmac.compare_digest(token.encode(), key.encode()):
            raise HTTPException(401, "bad or missing token")

    def found(fn: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except queries.NotFound as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.post("/v1/jobs", status_code=202, dependencies=[Depends(auth)])
    def start(req: JobRequest) -> Job:
        for s in req.scope:
            _check_repo(s, root)
        job = new_job(req.scope, req.data_class)
        store.save_job(job)
        pool.submit(runner.run, job, req.runtime)
        return job

    @app.get("/v1/jobs", dependencies=[Depends(auth)])
    def jobs() -> list[Job]:
        return store.list_jobs()

    @app.get("/v1/jobs/{job_id}", dependencies=[Depends(auth)])
    def job(job_id: str) -> Job:
        j = store.get_job(job_id)
        if j is None:
            raise HTTPException(404, "no such job")
        return j

    @app.get("/v1/jobs/{job_id}/inventory", dependencies=[Depends(auth)])
    def inventory(job_id: str) -> list[dict[str, Any]]:
        return [i.model_dump(mode="json") for i in store.inventories(job_id)]

    @app.get("/v1/jobs/{job_id}/extracts", dependencies=[Depends(auth)])
    def extracts(job_id: str, status: ExtractStatus | None = None) -> list[dict[str, Any]]:
        return [r.model_dump(mode="json") for r in store.extracts_for(job_id) if status is None or r.status == status]

    @app.get("/v1/jobs/{job_id}/manifest", dependencies=[Depends(auth)])
    def manifest(job_id: str) -> dict[str, Any]:
        return found(queries.job_manifest, store, job_id)

    @app.get("/v1/estate/findings", dependencies=[Depends(auth)])
    def estate_findings() -> dict[str, Any]:
        return found(queries.findings, store)

    @app.get("/v1/estate/levels", dependencies=[Depends(auth)])
    def estate_levels(domain: str | None = None) -> dict[str, Any]:
        return found(levels.level_report, store, domain)

    @app.get("/v1/estate/graph", dependencies=[Depends(auth)])
    def estate_graph() -> dict[str, Any]:
        return found(queries.estate_graph, store).model_dump(mode="json")

    @app.get("/v1/estate/coverage", dependencies=[Depends(auth)])
    def estate_coverage() -> dict[str, Any]:
        return found(queries.coverage, store)

    @app.post("/v1/estate/runtime", dependencies=[Depends(auth)])
    def add_runtime(facts: RuntimeFacts) -> dict[str, Any]:
        graph = runner.rejoin(facts)
        return {"facts": len(facts), "edges": len(graph.edges)}

    @app.delete("/v1/estate/repos/{repo:path}", status_code=204, dependencies=[Depends(auth)])
    def forget_repo(repo: str) -> None:
        if not runner.forget(repo):
            raise HTTPException(404, f"{repo} is not in the estate")

    @app.post("/v1/estate/catalog/draft", dependencies=[Depends(auth)])
    def draft_catalog(req: DraftRequest) -> dict[str, Any]:
        return found(
            catalog.draft,
            store,
            prefix=req.prefix,
            overrides=req.overrides,
            existing=req.existing,
            owners_as_domains=req.owners_as_domains,
        )

    @app.post("/v1/readiness", dependencies=[Depends(auth)])
    def check_readiness(req: ReadinessRequest) -> dict[str, Any]:
        return found(
            readiness.readiness,
            store,
            req.repo,
            components=req.components,
            head=req.head,
            catalog=req.catalog,
            adapter=req.adapter,
        )

    @app.get("/v1/query/capabilities", dependencies=[Depends(auth)])
    def capabilities(q: str = Query(min_length=1, max_length=200)) -> list[dict[str, Any]]:
        return found(queries.find_capability, store, q)

    @app.get("/v1/query/consumers", dependencies=[Depends(auth)])
    def consumers(of: str = Query(min_length=1, max_length=300)) -> dict[str, Any]:
        return found(queries.consumers_of, store, of)

    @app.get("/v1/query/impact", dependencies=[Depends(auth)])
    def impact(of: str = Query(min_length=1, max_length=300), depth: int = Query(2, ge=1, le=5)) -> dict[str, Any]:
        return found(queries.impact_of_change, store, of, depth)

    @app.get("/v1/query/external", dependencies=[Depends(auth)])
    def external(of: str | None = Query(None, max_length=300)) -> dict[str, Any]:
        return found(queries.external_systems, store, of)

    @app.get("/v1/query/repos/{repo:path}/status", dependencies=[Depends(auth)])
    def repo_status(repo: str) -> dict[str, Any]:
        return queries.repo_status(store, repo)

    return app

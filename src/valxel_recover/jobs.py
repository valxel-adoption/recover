"""A Recover job: Discover, plan, map with validation and retries, reduce and join.

Each stage is recorded on the job, so the tool (or a person) can follow it through the jobs API.
Units whose cache key already has a valid extract are skipped, so a re-run after a merge only pays
for the code that changed. The map loop runs live calls on a small thread pool; batch submission
replaces it once the LLM gateway offers a batch API, with the same requests and validation."""

from __future__ import annotations

import logging
import tempfile
import uuid
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .extract import ExtractionClient, MapRequest
from .gitutil import blobs, clone, ls_tree, resolve_commit
from .inventory import inventory
from .models import (
    ExtractRecord,
    ExtractStatus,
    Job,
    JobStage,
    RepoInventory,
    RepoScope,
    RuntimeFact,
    Unit,
    UnitFacts,
    utcnow,
)
from .parsers import contract_facts, facts_for, is_contract_file
from .planner import DEFAULT_TOKEN_BUDGET, plan_units
from .reduce import join, summarize
from .store import Store
from .validate import validate

log = logging.getLogger(__name__)

DEFAULT_RETRIES = 2


def new_job(scope: list[RepoScope], data_class: str = "general") -> Job:
    return Job(job_id=uuid.uuid4().hex[:12], scope=scope, data_class=data_class)


def repo_name(scope: RepoScope) -> str:
    return scope.repo.rstrip("/").removesuffix(".git").rsplit("/", 1)[-1]


class Runner:
    def __init__(
        self,
        store: Store,
        client: ExtractionClient,
        *,
        retries: int = DEFAULT_RETRIES,
        token_budget: int = DEFAULT_TOKEN_BUDGET,
        workers: int = 4,
        workdir: Path | None = None,
    ):
        self.store = store
        self.client = client
        self.retries = retries
        self.token_budget = token_budget
        self.workers = workers
        self.workdir = workdir

    def _stage(self, job: Job, stage: JobStage) -> None:
        job.stage = stage
        job.updated_at = utcnow()
        self.store.save_job(job)

    def run(self, job: Job, runtime: Iterable[RuntimeFact] = ()) -> Job:
        self.store.save_job(job)
        try:
            with tempfile.TemporaryDirectory(dir=self.workdir) as tmp:
                summaries = []
                for scope in job.scope:
                    summaries += self._run_repo(job, scope, Path(tmp))
            self._stage(job, JobStage.REDUCE)
            self.store.save_graph(job.job_id, join(summaries, runtime))
            self._stage(job, JobStage.DONE)
        except Exception as exc:
            log.exception("recover job %s failed", job.job_id)
            job.error = f"{type(exc).__name__}: {exc}"[:500]
            self._stage(job, JobStage.FAILED)
        return job

    def _local(self, scope: RepoScope, tmp: Path) -> Path:
        if scope.repo.startswith("https://"):
            dest = tmp / uuid.uuid4().hex[:8]
            return clone(scope.repo, dest, None if scope.commit == "HEAD" else scope.commit)
        path = Path(scope.repo).expanduser().resolve()
        if not (path / ".git").exists():
            raise ValueError(f"{scope.repo} is not a git repository")
        return path

    def _run_repo(self, job: Job, scope: RepoScope, tmp: Path):
        name = repo_name(scope)
        self._stage(job, JobStage.DISCOVER)
        path = self._local(scope, tmp)
        commit = resolve_commit(path, scope.commit)
        entries = ls_tree(path, commit)
        with blobs(path) as reader:
            inv = inventory(path, name, commit, entries, reader)
            self.store.save_inventory(job.job_id, inv)

            self._stage(job, JobStage.PLAN)
            units = plan_units(name, entries, self.token_budget)
            contracts = UnitFacts()
            for e in entries:
                if is_contract_file(e.path) and e.size < 500_000:
                    contracts.extend(contract_facts(e.path, reader.read(e.blob_sha)))
            sources = {f.path: reader.read(f.blob_sha) for u in units for f in u.files}

        job.counts.units += len(units)
        self._stage(job, JobStage.MAP)
        glossary = sorted({c.name for c in inv.components})
        repo_facts = _repo_facts(inv, contracts)
        todo: list[Unit] = []
        for u in units:
            cached = self.store.get_extract(u.cache_key)
            if cached is not None and cached.status == ExtractStatus.VALID:
                job.counts.cached += 1
            else:
                todo.append(u)
        with ThreadPoolExecutor(max_workers=max(1, self.workers)) as pool:
            for rec, usage in pool.map(lambda u: self._map_unit(job, u, sources, glossary, repo_facts), todo):
                job.counts.model_calls += usage[0]
                job.counts.input_tokens += usage[1]
                job.counts.output_tokens += usage[2]
                self.store.put_extract(rec)
                job.counts.mapped += 1
                if rec.status == ExtractStatus.VALID:
                    job.counts.valid += 1
                else:
                    job.counts.needs_review += 1
                job.updated_at = utcnow()
                self.store.save_job(job)
        self.store.link_extracts(job.job_id, [u.cache_key for u in units])

        records = {u.cache_key: r for u in units if (r := self.store.get_extract(u.cache_key))}
        summaries = summarize(name, units, records, inv.components)
        # Contract-only services (from .proto) are not attached to a component: many components
        # carry copies of the same file. The join uses services implemented in code.
        return summaries

    def _map_unit(
        self, job: Job, unit: Unit, sources: dict[str, bytes], glossary: list[str], repo_facts: list[str]
    ) -> tuple[ExtractRecord, tuple[int, int, int]]:
        code = {f.path: sources[f.path].decode("utf-8", "replace") for f in unit.files}
        facts = UnitFacts()
        for f in unit.files:
            facts.extend(facts_for(f.path, f.language, sources[f.path]))
        req = MapRequest(unit=unit, code=code, glossary=glossary, repo_facts=repo_facts, facts=facts)
        errors: list[str] = []
        extract = None
        model = self.client.model
        attempts = 0
        calls = tokens_in = tokens_out = 0
        for attempt in range(self.retries + 1):
            attempts = attempt + 1
            req.errors = errors
            resp = self.client.extract(req)
            model = resp.model
            calls += 1 if resp.model != "stub" else 0
            tokens_in += resp.input_tokens
            tokens_out += resp.output_tokens
            if resp.error:
                errors = [resp.error]
                continue
            extract, errors = validate(resp.data, code, facts)
            if extract is not None:
                break
        record = ExtractRecord(
            cache_key=unit.cache_key,
            repo=unit.repo,
            unit_id=unit.unit_id,
            status=ExtractStatus.VALID if extract is not None else ExtractStatus.NEEDS_REVIEW,
            extract=extract,
            facts=facts,
            errors=errors,
            attempts=attempts,
            model=model,
            data_class=job.data_class,
        )
        return record, (calls, tokens_in, tokens_out)


def _repo_facts(inv: RepoInventory, contracts: UnitFacts) -> list[str]:
    lines = [f"components: {', '.join(c.name for c in inv.components) or 'none'}"]
    for g in {g.service: g for g in contracts.grpc_services}.values():
        lines.append(f"gRPC service {g.service}: {', '.join(g.methods)}")
    for r in contracts.routes[:200]:
        lines.append(f"OpenAPI {r.method} {r.path}")
    for e in {e.table: e for e in contracts.entities}.values():
        lines.append(f"table {e.table}")
    return lines

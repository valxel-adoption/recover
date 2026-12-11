"""A Recover job: Discover, plan, map with validation and retries, reduce, then rejoin the estate.

The repos in a job run in parallel, each through its own stages, which the job records so the tool
(or a person) can follow it through the jobs API. Every model call, from every repo and every job
on this runner, takes a slot from one shared cap, so the LLM gateway sees a steady load however the
estate is batched. Units whose cache key already has a valid extract are skipped, so a re-run after
a merge only pays for the code that changed. Batch submission replaces the live calls once the LLM
gateway offers a batch API, with the same requests and validation.

A job does not build a graph of its own. Each repo it recovers replaces that repo's snapshot, and
the estate graph is rebuilt from every repo's latest snapshot. Calls into a repo that a later batch
recovers stay unresolved until that batch finishes, and then resolve without any new model calls."""

from __future__ import annotations

import fnmatch
import logging
import tempfile
import threading
import uuid
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urlsplit

from .extract import ExtractionClient, MapRequest
from .gitutil import blobs, clone, ls_tree, resolve_commit, tree_shas
from .inventory import inventory
from .models import (
    DeclaredContracts,
    ExtractRecord,
    ExtractStatus,
    Job,
    JobStage,
    RepoInventory,
    RepoScope,
    RepoSnapshot,
    RuntimeFact,
    SystemGraph,
    Unit,
    UnitFacts,
    utcnow,
)
from .parsers import config_facts, contract_facts, facts_for, is_config_file, is_contract_file, wsdl_services
from .planner import DEFAULT_TOKEN_BUDGET, SOURCE_EXTENSIONS, coverage, is_skipped, is_test_path, plan_units
from .reduce import attach_repo_facts, component_for, component_for_path, join, resolve_runtime, summarize
from .store import Store
from .validate import validate

log = logging.getLogger(__name__)

DEFAULT_RETRIES = 2
DEFAULT_REPO_WORKERS = 3
DEFAULT_MAX_IN_FLIGHT = 16


def new_job(scope: list[RepoScope], data_class: str = "general") -> Job:
    return Job(job_id=uuid.uuid4().hex[:12], scope=scope, data_class=data_class)


def repo_name(scope: RepoScope) -> str:
    """The repo's name in the estate. For a clone URL it keeps the owner ("acme-payments/api"), since
    an estate with one organization per domain has many repos called api; for a local path it is the
    directory name."""
    repo = scope.repo.rstrip("/").removesuffix(".git")
    if repo.startswith("https://"):
        parts = [p for p in urlsplit(repo).path.split("/") if p]
        return "/".join(parts[-2:]) if parts else repo
    return repo.rsplit("/", 1)[-1]


def repo_source(scope: RepoScope) -> str:
    repo = scope.repo.rstrip("/").removesuffix(".git")
    return repo if repo.startswith("https://") else str(Path(repo).expanduser().resolve())


class Runner:
    def __init__(
        self,
        store: Store,
        client: ExtractionClient,
        *,
        retries: int = DEFAULT_RETRIES,
        token_budget: int = DEFAULT_TOKEN_BUDGET,
        workers: int | None = None,  # units mapped at once in one repo; default: the shared cap
        repo_workers: int = DEFAULT_REPO_WORKERS,
        max_in_flight: int = DEFAULT_MAX_IN_FLIGHT,
        workdir: Path | None = None,
    ):
        self.store = store
        self.client = client
        self.retries = retries
        self.token_budget = token_budget
        self.workers = workers or max(1, max_in_flight)
        self.repo_workers = repo_workers
        self.workdir = workdir
        self._calls = threading.BoundedSemaphore(max(1, max_in_flight))
        self._estate = threading.Lock()
        self._repos: dict[str, threading.Lock] = {}  # one per repo: its snapshot is read, merged and written under it
        self._repos_guard = threading.Lock()

    def _repo_lock(self, name: str) -> threading.Lock:
        with self._repos_guard:
            return self._repos.setdefault(name, threading.Lock())

    def _update(self, job: Job, lock: threading.Lock, stage: JobStage | None = None, repo: str | None = None) -> None:
        with lock:
            if repo is not None and stage is not None:
                job.repos[repo] = stage
            elif stage is not None:
                job.stage = stage
            job.updated_at = utcnow()
            self.store.save_job(job)

    def run(self, job: Job, runtime: Iterable[RuntimeFact] = ()) -> Job:
        lock = threading.Lock()
        job.repos = {repo_name(s): JobStage.QUEUED for s in job.scope}
        self._update(job, lock, JobStage.DISCOVER)
        failures: dict[str, str] = {}
        parallel = max(1, min(self.repo_workers, len(job.scope)))
        with tempfile.TemporaryDirectory(dir=self.workdir) as tmp, ThreadPoolExecutor(max_workers=parallel) as pool:
            running = {pool.submit(self._run_repo, job, scope, Path(tmp), lock): scope for scope in job.scope}
            for done in as_completed(running):
                name = repo_name(running[done])
                try:
                    done.result()
                except Exception as exc:
                    log.exception("recover job %s: repo %s failed", job.job_id, name)
                    failures[name] = f"{type(exc).__name__}: {exc}"[:300]
                    self._update(job, lock, JobStage.FAILED, repo=name)
        self._update(job, lock, JobStage.REDUCE)
        try:
            self.rejoin(runtime)
        except Exception as exc:
            log.exception("recover job %s: estate join failed", job.job_id)
            failures["estate"] = f"{type(exc).__name__}: {exc}"[:300]
        if failures:
            job.error = "; ".join(f"{k}: {v}" for k, v in sorted(failures.items()))[:1000]
        self._update(job, lock, JobStage.FAILED if failures else JobStage.DONE)
        return job

    def rejoin(self, runtime: Iterable[RuntimeFact] = ()) -> SystemGraph:
        """Rebuild the estate graph from every repo's latest snapshot. Cheap: no model calls."""
        with self._estate:
            facts = list(runtime)
            if facts:
                self.store.add_runtime(facts)
            summaries = [s for snap in self.store.snapshots() for s in snap.summaries]
            # Runtime facts about components not in the estate yet are kept, and apply once both
            # ends have been recovered.
            graph = join(summaries, resolve_runtime(summaries, self.store.runtime()))
            graph.built_at = utcnow()
            self.store.save_estate(graph)
            return graph

    def forget(self, repo: str) -> bool:
        """Take a retired repo out of the estate. Its extracts stay cached."""
        removed = self.store.delete_snapshot(repo)
        if removed:
            self.rejoin()
        return removed

    def _local(self, scope: RepoScope, tmp: Path) -> Path:
        if scope.repo.startswith("https://"):
            dest = tmp / uuid.uuid4().hex[:8]
            return clone(scope.repo, dest, None if scope.commit == "HEAD" else scope.commit)
        path = Path(scope.repo).expanduser().resolve()
        if not (path / ".git").exists():
            raise ValueError(f"{scope.repo} is not a git repository")
        return path

    def _run_repo(self, job: Job, scope: RepoScope, tmp: Path, lock: threading.Lock) -> None:
        name, source = repo_name(scope), repo_source(scope)
        known = self.store.get_snapshot(name)
        if known is not None and known.source != source:
            raise ValueError(
                f"the estate already has a repo named {name}, recovered from {known.source}; "
                "forget it first if this one replaces it"
            )
        self._update(job, lock, JobStage.DISCOVER, repo=name)
        path = self._local(scope, tmp)
        commit = resolve_commit(path, scope.commit)
        entries = ls_tree(path, commit)
        with blobs(path) as reader:
            inv = inventory(path, name, commit, entries, reader)
            self.store.save_inventory(job.job_id, inv)
            in_scope = _scoped(inv.components, scope.paths)
            trees = tree_shas(path, commit, [c.root for c in inv.components])

            self._update(job, lock, JobStage.PLAN, repo=name)
            units = [
                u
                for u in plan_units(name, entries, self.token_budget)
                if in_scope is None or ((c := component_for(u, inv.components)) is not None and c.name in in_scope)
            ]
            contracts = UnitFacts()
            repo_config = UnitFacts()  # config files and deployment descriptors
            declared_soap: set[str] = set()
            for e in entries:
                if e.size >= 500_000 or is_skipped(e.path):
                    continue
                if is_contract_file(e.path):
                    contracts.extend(contract_facts(e.path, reader.read(e.blob_sha)))
                if is_config_file(e.path):
                    raw = reader.read(e.blob_sha)
                    repo_config.extend(config_facts(e.path, raw))
                    declared_soap.update(wsdl_services(e.path, raw))
            todo: list[Unit] = []
            cached = 0
            for u in units:
                rec = self.store.get_extract(u.cache_key)
                if rec is not None and rec.status == ExtractStatus.VALID:
                    cached += 1
                else:
                    todo.append(u)
            # Only the files that need mapping are read: a re-run of a large monorepo after a small
            # change reads a handful of files, not the repo.
            sources = {f.path: reader.read(f.blob_sha) for u in todo for f in u.files}

        roots = [c.root for c in inv.components if in_scope is None or c.name in in_scope]
        files = coverage(e for e in entries if in_scope is None or any(_under(e.path, r) for r in roots))
        with lock:
            for reason, n in files.items():
                job.counts.files[reason] = job.counts.files.get(reason, 0) + n
            job.counts.units += len(units)
            job.counts.cached += cached
        self._update(job, lock, JobStage.MAP, repo=name)
        glossary = sorted({c.name for c in inv.components})
        repo_facts = _repo_facts(inv, contracts)
        with ThreadPoolExecutor(max_workers=max(1, min(self.workers, len(todo) or 1))) as pool:
            for rec, usage in pool.map(lambda u: self._map_unit(job, u, sources, glossary, repo_facts), todo):
                self.store.put_extract(rec)
                with lock:
                    job.counts.model_calls += usage[0]
                    job.counts.input_tokens += usage[1]
                    job.counts.output_tokens += usage[2]
                    job.counts.mapped += 1
                    if rec.status == ExtractStatus.VALID:
                        job.counts.valid += 1
                    else:
                        job.counts.needs_review += 1
                self._update(job, lock)
        self.store.link_extracts(job.job_id, [u.cache_key for u in units])

        self._update(job, lock, JobStage.REDUCE, repo=name)
        records = {u.cache_key: r for u in units if (r := self.store.get_extract(u.cache_key))}
        # Contract-only services (from .proto) are not attached to a component: many components
        # carry copies of the same file. The join uses services implemented in code.
        summaries = attach_repo_facts(
            name, summarize(name, units, records, inv.components), repo_config, inv.components, in_scope
        )
        commits = {s.component: commit for s in summaries}
        roots = {c.name: c.root for c in inv.components}
        fingerprints = {s.component: trees[roots[s.component]] for s in summaries if roots.get(s.component) in trees}
        # Read, merge and write the snapshot under the repo's lock, merging into the snapshot as it
        # stands now: another run of this repo (a different path scope) may have written since this
        # one started, and its components must survive this write.
        with self._repo_lock(name):
            current = self.store.get_snapshot(name)
            if current is not None and current.source != source:
                raise ValueError(f"the estate now has a repo named {name} from {current.source}; not overwriting it")
            if in_scope is not None and current is not None:
                # A run over part of the repo: the rest keeps what other runs found, if it still exists.
                still = set(roots) - in_scope
                kept = [k for k in current.summaries if k.component in still]
                summaries = sorted(summaries + kept, key=lambda x: x.component)
                commits |= {k.component: current.component_commits.get(k.component, current.commit) for k in kept}
                fingerprints |= {
                    k.component: current.component_trees[k.component]
                    for k in kept
                    if k.component in current.component_trees
                }
            self.store.put_snapshot(
                RepoSnapshot(
                    repo=name,
                    source=source,
                    commit=commit,
                    job_id=job.job_id,
                    data_class=job.data_class,
                    units=len(units),
                    needs_review=sum(1 for r in records.values() if r.status == ExtractStatus.NEEDS_REVIEW),
                    owners=inv.owners,
                    components_discovered=sorted(roots),
                    component_commits=commits,
                    component_trees=fingerprints,
                    test_files=_test_files(entries, inv),
                    declared=DeclaredContracts(
                        routes=sorted({f"{r.method} {r.path}" for r in contracts.routes}),
                        grpc=sorted({g.service for g in contracts.grpc_services}),
                        soap=sorted(declared_soap),
                    ),
                    summaries=summaries,
                )
            )
        self._update(job, lock, JobStage.DONE, repo=name)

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
            with self._calls:  # one cap across every repo and job on this runner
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


def _under(path: str, root: str) -> bool:
    return root in ("", ".") or path == root or path.startswith(root + "/")


def _scoped(components, paths: list[str]) -> set[str] | None:
    """The components a path-scoped run covers: those whose directory a glob names, or that sit under
    a directory one names ("services/payments/**", "services/payments", "apps/*")."""
    if not paths:
        return None
    found = set()
    for c in components:
        root = "" if c.root == "." else c.root
        for p in paths:
            base = p.strip("/").removesuffix("/**").removesuffix("/*").removesuffix("**")
            if fnmatch.fnmatch(root, p.strip("/")) or root == base or (base and root.startswith(base + "/")):
                found.add(c.name)
    if not found:
        raise ValueError(f"no component under {', '.join(paths)}")
    return found


def _test_files(entries, inv: RepoInventory) -> dict[str, int]:
    counts: dict[str, int] = {}
    for e in entries:
        if is_test_path(e.path) and Path(e.path).suffix in SOURCE_EXTENSIONS:
            comp = component_for_path(e.path, inv.components)
            name = comp.name if comp else inv.repo
            counts[name] = counts.get(name, 0) + 1
    return counts


def _repo_facts(inv: RepoInventory, contracts: UnitFacts) -> list[str]:
    lines = [f"components: {', '.join(c.name for c in inv.components) or 'none'}"]
    for g in {g.service: g for g in contracts.grpc_services}.values():
        lines.append(f"gRPC service {g.service}: {', '.join(g.methods)}")
    for r in contracts.routes[:200]:
        lines.append(f"OpenAPI {r.method} {r.path}")
    for e in {e.table: e for e in contracts.entities}.values():
        lines.append(f"table {e.table}")
    return lines

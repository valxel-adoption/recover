"""Where Recover keeps jobs, extracts and graphs.

`InMemoryStore` serves tests and one-off runs; `FileStore` keeps the same records as JSON files in a
directory, so a local re-run reuses every extract whose code hasn't changed. A Postgres store with
the Phase 1 tables (jobs, extracts, system edges, runtime facts) follows when the service deploys.
Extracts are derived from the customer's code, so every store lives inside the customer's own
installation; Valxel holds none of it."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Protocol

from .models import ExtractRecord, ExtractStatus, Job, RepoInventory, SystemGraph


class Store(Protocol):
    def save_job(self, job: Job) -> None: ...
    def get_job(self, job_id: str) -> Job | None: ...
    def list_jobs(self) -> list[Job]: ...
    def get_extract(self, cache_key: str) -> ExtractRecord | None: ...
    def put_extract(self, record: ExtractRecord) -> None: ...
    def extracts_for(self, job_id: str) -> list[ExtractRecord]: ...
    def link_extracts(self, job_id: str, cache_keys: list[str]) -> None: ...
    def save_inventory(self, job_id: str, inv: RepoInventory) -> None: ...
    def inventories(self, job_id: str) -> list[RepoInventory]: ...
    def save_graph(self, job_id: str, graph: SystemGraph) -> None: ...
    def get_graph(self, job_id: str) -> SystemGraph | None: ...


class InMemoryStore:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.jobs: dict[str, Job] = {}
        self.extracts: dict[str, ExtractRecord] = {}
        self.job_extracts: dict[str, list[str]] = {}
        self.invs: dict[str, list[RepoInventory]] = {}
        self.graphs: dict[str, SystemGraph] = {}

    def save_job(self, job: Job) -> None:
        with self._lock:
            self.jobs[job.job_id] = job.model_copy(deep=True)

    def get_job(self, job_id: str) -> Job | None:
        with self._lock:
            job = self.jobs.get(job_id)
            return job.model_copy(deep=True) if job else None

    def list_jobs(self) -> list[Job]:
        with self._lock:
            return sorted(
                (j.model_copy(deep=True) for j in self.jobs.values()), key=lambda j: j.created_at, reverse=True
            )

    def get_extract(self, cache_key: str) -> ExtractRecord | None:
        with self._lock:
            rec = self.extracts.get(cache_key)
            if rec is None or rec.status == ExtractStatus.SUPERSEDED:
                return None
            return rec

    def put_extract(self, record: ExtractRecord) -> None:
        with self._lock:
            for key, old in self.extracts.items():
                if old.repo == record.repo and old.unit_id == record.unit_id and key != record.cache_key:
                    old.status = ExtractStatus.SUPERSEDED
            self.extracts[record.cache_key] = record

    def extracts_for(self, job_id: str) -> list[ExtractRecord]:
        with self._lock:
            return [self.extracts[k] for k in self.job_extracts.get(job_id, []) if k in self.extracts]

    def link_extracts(self, job_id: str, cache_keys: list[str]) -> None:
        with self._lock:
            self.job_extracts[job_id] = list(dict.fromkeys(self.job_extracts.get(job_id, []) + cache_keys))

    def save_inventory(self, job_id: str, inv: RepoInventory) -> None:
        with self._lock:
            self.invs.setdefault(job_id, [])
            self.invs[job_id] = [i for i in self.invs[job_id] if i.repo != inv.repo] + [inv]

    def inventories(self, job_id: str) -> list[RepoInventory]:
        with self._lock:
            return list(self.invs.get(job_id, []))

    def save_graph(self, job_id: str, graph: SystemGraph) -> None:
        with self._lock:
            self.graphs[job_id] = graph

    def get_graph(self, job_id: str) -> SystemGraph | None:
        with self._lock:
            return self.graphs.get(job_id)


class FileStore(InMemoryStore):
    """The in-memory store, written through to JSON files under one directory."""

    def __init__(self, root: Path) -> None:
        super().__init__()
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self._load()

    def _path(self, name: str) -> Path:
        return self.root / f"{name}.json"

    def _load(self) -> None:
        def read(name: str) -> object:
            p = self._path(name)
            return json.loads(p.read_text()) if p.exists() else None

        for j in read("jobs") or []:
            job = Job.model_validate(j)
            self.jobs[job.job_id] = job
        for r in read("extracts") or []:
            rec = ExtractRecord.model_validate(r)
            self.extracts[rec.cache_key] = rec
        self.job_extracts = read("job_extracts") or {}
        for job_id, invs in (read("inventories") or {}).items():
            self.invs[job_id] = [RepoInventory.model_validate(i) for i in invs]
        for job_id, g in (read("graphs") or {}).items():
            self.graphs[job_id] = SystemGraph.model_validate(g)

    def _flush(self) -> None:
        def write(name: str, data: object) -> None:
            tmp = self._path(name).with_suffix(".tmp")
            tmp.write_text(json.dumps(data, default=str))
            tmp.replace(self._path(name))

        write("jobs", [j.model_dump(mode="json") for j in self.jobs.values()])
        write("extracts", [r.model_dump(mode="json") for r in self.extracts.values()])
        write("job_extracts", self.job_extracts)
        write("inventories", {k: [i.model_dump(mode="json") for i in v] for k, v in self.invs.items()})
        write("graphs", {k: g.model_dump(mode="json") for k, g in self.graphs.items()})

    def save_job(self, job: Job) -> None:
        with self._lock:
            super().save_job(job)
            self._flush()

    def put_extract(self, record: ExtractRecord) -> None:
        with self._lock:
            super().put_extract(record)
            self._flush()

    def link_extracts(self, job_id: str, cache_keys: list[str]) -> None:
        with self._lock:
            super().link_extracts(job_id, cache_keys)
            self._flush()

    def save_inventory(self, job_id: str, inv: RepoInventory) -> None:
        with self._lock:
            super().save_inventory(job_id, inv)
            self._flush()

    def save_graph(self, job_id: str, graph: SystemGraph) -> None:
        with self._lock:
            super().save_graph(job_id, graph)
            self._flush()

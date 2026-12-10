"""Questions agents and people ask of a recovered estate. The jobs API and the MCP tools both answer
through these functions, so a console view and an agent's tool call never disagree.

Answers come from the latest finished job unless a job id is given, and every answer carries the
evidence it rests on."""

from __future__ import annotations

from typing import Any

from .models import ComponentSummary, ExtractStatus, Job, JobStage, SystemGraph
from .store import Store


class NotFound(LookupError):
    pass


def latest_graph(store: Store, job_id: str | None = None) -> tuple[Job, SystemGraph]:
    if job_id:
        job = store.get_job(job_id)
        graph = store.get_graph(job_id) if job else None
        if job is None or graph is None:
            raise NotFound(f"no finished job {job_id}")
        return job, graph
    for job in store.list_jobs():
        if job.stage == JobStage.DONE and (graph := store.get_graph(job.job_id)) is not None:
            return job, graph
    raise NotFound("no finished Recover job yet")


def _ident(s: ComponentSummary) -> str:
    return f"{s.repo}/{s.component}"


def _ev(ev: Any) -> dict[str, Any]:
    return {"path": ev.path, "line": ev.line, "quote": ev.quote}


def find_capability(store: Store, query: str, job_id: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
    """Components whose routes, gRPC services, topics, tables, domain terms or recorded
    responsibilities mention the query (all words must match)."""
    words = [w for w in query.lower().split() if w]
    if not words:
        return []
    _, graph = latest_graph(store, job_id)
    hits = []
    for s in graph.components:
        found: list[dict[str, Any]] = []
        candidates = (
            [(f"{r.method} {r.path}", r.evidence) for r in s.provides_routes]
            + [(f"gRPC {g.service} {' '.join(g.methods)}", g.evidence) for g in s.provides_grpc]
            + [(f"topic {t.name} ({t.direction})", t.evidence) for t in s.produces + s.consumes]
            + [(f"table {e.table}", e.evidence) for e in s.tables]
            + [(c.text, c.evidence[0]) for c in s.responsibilities]
        )
        haystack_name = f"{s.component} {' '.join(s.domain_terms)}".lower()
        for label, ev in candidates:
            if all(w in f"{label} {haystack_name}".lower() for w in words):
                found.append({"match": label, "evidence": _ev(ev)})
        if found:
            hits.append({"component": _ident(s), "matches": found[:10], "score": len(found)})
    hits.sort(key=lambda h: -h["score"])
    return hits[:limit]


def _resolve(graph: SystemGraph, target: str) -> set[str]:
    """Components a name refers to: a component, a gRPC service, a route or a topic."""
    t = target.strip()
    idents = {_ident(s) for s in graph.components}
    if t in idents:
        return {t}
    by_name = {s.component.lower(): _ident(s) for s in graph.components}
    if t.lower() in by_name:
        return {by_name[t.lower()]}
    found = set()
    for s in graph.components:
        if any(g.service == t for g in s.provides_grpc) or any(p.name == t for p in s.produces):
            found.add(_ident(s))
        if any(f"{r.method} {r.path}" == t or r.path == t for r in s.provides_routes):
            found.add(_ident(s))
    return found


def consumers_of(store: Store, target: str, job_id: str | None = None) -> dict[str, Any]:
    _, graph = latest_graph(store, job_id)
    providers = _resolve(graph, target)
    if not providers:
        raise NotFound(f"nothing in the estate matches {target!r}")
    edges = [e for e in graph.edges if e.target in providers]
    return {
        "providers": sorted(providers),
        "consumers": [
            {
                "consumer": e.source,
                "provider": e.target,
                "kind": e.kind.value,
                "detail": e.detail,
                "runtime": e.runtime.value,
                "evidence": [_ev(v) for v in e.evidence],
            }
            for e in sorted(edges, key=lambda e: (e.source, e.detail))
        ],
    }


def impact_of_change(store: Store, target: str, depth: int = 2, job_id: str | None = None) -> dict[str, Any]:
    """Who is affected if a component (or the service, route or topic it provides) changes:
    direct consumers, their consumers up to `depth`, and components sharing its tables."""
    _, graph = latest_graph(store, job_id)
    start = _resolve(graph, target)
    if not start:
        raise NotFound(f"nothing in the estate matches {target!r}")
    levels: list[list[str]] = []
    seen = set(start)
    frontier = set(start)
    for _ in range(max(1, depth)):
        nxt = {e.source for e in graph.edges if e.target in frontier} - seen
        if not nxt:
            break
        levels.append(sorted(nxt))
        seen |= nxt
        frontier = nxt
    shared = {t: owners for t, owners in graph.shared_tables.items() if start & set(owners)}
    return {"changed": sorted(start), "affected_by_level": levels, "shared_tables": shared}


def repo_status(store: Store, repo: str) -> dict[str, Any]:
    """Whether a repo has been recovered: the base of conformance level L0."""
    for job in store.list_jobs():
        invs = {i.repo: i for i in store.inventories(job.job_id)}
        if repo not in invs:
            continue
        records = [r for r in store.extracts_for(job.job_id) if r.repo == repo]
        needs_review = sum(1 for r in records if r.status == ExtractStatus.NEEDS_REVIEW)
        return {
            "repo": repo,
            "recovered": job.stage == JobStage.DONE,
            "job_id": job.job_id,
            "stage": job.stage.value,
            "commit": invs[repo].commit,
            "units": len(records),
            "needs_review": needs_review,
        }
    return {"repo": repo, "recovered": False}

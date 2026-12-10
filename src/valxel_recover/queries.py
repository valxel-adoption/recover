"""Questions agents and people ask of a recovered estate. The jobs API and the MCP tools both answer
through these functions, so a console view and an agent's tool call never disagree.

Answers come from the estate graph, the join of every repo's latest recovery, and every answer
carries the evidence it rests on."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from .models import ComponentSummary, Edge, EdgeKind, SystemGraph
from .store import Store


class NotFound(LookupError):
    pass


def estate_graph(store: Store) -> SystemGraph:
    graph = store.get_estate()
    if graph is None:
        raise NotFound("nothing in the estate has been recovered yet")
    return graph


def _ident(s: ComponentSummary) -> str:
    return f"{s.repo}/{s.component}"


def _ev(ev: Any) -> dict[str, Any]:
    return {"path": ev.path, "line": ev.line, "quote": ev.quote}


def find_capability(store: Store, query: str, limit: int = 20) -> list[dict[str, Any]]:
    """Components whose routes, gRPC services, topics, tables, domain terms or recorded
    responsibilities mention the query (all words must match)."""
    words = [w for w in query.lower().split() if w]
    if not words:
        return []
    graph = estate_graph(store)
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


def consumers_of(store: Store, target: str) -> dict[str, Any]:
    graph = estate_graph(store)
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


def impact_of_change(store: Store, target: str, depth: int = 2) -> dict[str, Any]:
    """Who is affected if a component (or the service, route or topic it provides) changes:
    direct consumers, their consumers up to `depth`, and components sharing its tables."""
    graph = estate_graph(store)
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
    snap = store.get_snapshot(repo)
    if snap is None:
        return {"repo": repo, "recovered": False}
    return {
        "repo": repo,
        "recovered": True,
        "job_id": snap.job_id,
        "commit": snap.commit,
        "recovered_at": snap.recovered_at.isoformat(),
        "components": [c.component for c in snap.summaries],
        "units": snap.units,
        "needs_review": snap.needs_review,
    }


# Hosts with these endings are inside the cluster or the company, not a third party.
_INTERNAL_SUFFIXES = (".svc", ".svc.cluster.local", ".cluster.local", ".local", ".internal", ".localhost")


def external_host(call: Edge) -> str | None:
    """The third-party host an unresolved HTTP call goes to, if it names one ("api.stripe.com").
    Calls without one (a bare service name, a gRPC service, a relative route, a Feign client) point
    inside the estate: either at a repo not recovered yet or at something Recover cannot see."""
    if call.kind != EdgeKind.HTTP or "://" not in call.detail:
        return None
    host = urlsplit(call.detail.split(" ", 1)[-1]).hostname or ""
    if "." not in host or host.endswith(_INTERNAL_SUFFIXES) or host.replace(".", "").isdigit():
        return None
    return host


def coverage(store: Store) -> dict[str, Any]:
    """What the estate graph covers so far: the repos recovered, and the calls it cannot place yet.
    Internal unresolved calls are the ones a later batch may resolve; external hosts are third
    parties and stay outside the graph."""
    graph = estate_graph(store)
    internal: list[dict[str, Any]] = []
    external: dict[str, list[str]] = {}
    for call in graph.unresolved_calls:
        host = external_host(call)
        if host:
            external.setdefault(host, [])
            if call.source not in external[host]:
                external[host].append(call.source)
        else:
            internal.append(
                {
                    "caller": call.source,
                    "kind": call.kind.value,
                    "detail": call.detail,
                    "evidence": _ev(call.evidence[0]) if call.evidence else None,
                }
            )
    return {
        "built_at": graph.built_at.isoformat() if graph.built_at else None,
        "repos": [
            {
                "repo": s.repo,
                "commit": s.commit,
                "job_id": s.job_id,
                "recovered_at": s.recovered_at.isoformat(),
                "components": len(s.summaries),
                "needs_review": s.needs_review,
            }
            for s in store.snapshots()
        ],
        "components": len(graph.components),
        "edges": len(graph.edges),
        "unresolved_internal": internal,
        "external_hosts": {h: sorted(v) for h, v in sorted(external.items())},
    }

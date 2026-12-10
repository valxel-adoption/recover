"""C4: reduce and join. Units roll up into components (what deploys on its own), then a join in code
matches each outbound call to the component that serves it:
- gRPC: a client of service X to the component whose code implements X (not one that only carries a
  copy of the .proto, which many do);
- HTTP: by host when the URL names a component, else by route template;
- topics: producers to consumers of the same topic;
- tables: components that touch the same table are flagged as sharing it.
Runtime facts from Discover then mark each edge confirmed, code-only or runtime-only."""

from __future__ import annotations

import posixpath
import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from urllib.parse import urlsplit

from .models import (
    Component,
    ComponentSummary,
    Edge,
    EdgeKind,
    Evidence,
    ExtractRecord,
    RuntimeFact,
    RuntimeStatus,
    SystemGraph,
    Unit,
)
from .validate import normalize_route

_NAME = re.compile(r"[^a-z0-9]")


def _key(name: str) -> str:
    return _NAME.sub("", name.lower())


def component_for(unit: Unit, components: list[Component]) -> Component | None:
    """The component whose root is the longest prefix of the unit's directory."""
    return _component_for_dir(unit.unit_id.split("#", 1)[0], components)


def component_for_path(path: str, components: list[Component]) -> Component | None:
    """The component a file belongs to."""
    return _component_for_dir(posixpath.dirname(path) or ".", components)


def _component_for_dir(directory: str, components: list[Component]) -> Component | None:
    best: Component | None = None
    for c in components:
        root = "" if c.root in (".", "") else c.root.rstrip("/") + "/"
        if (directory + "/").startswith(root) and (best is None or len(c.root) > len(best.root)):
            best = c
    return best


def summarize(
    repo: str,
    units: list[Unit],
    records: dict[str, ExtractRecord],
    components: list[Component],
) -> list[ComponentSummary]:
    groups: dict[str, list[Unit]] = defaultdict(list)
    for u in units:
        comp = component_for(u, components)
        groups[comp.name if comp else repo].append(u)

    summaries = []
    for name, members in sorted(groups.items()):
        s = ComponentSummary(repo=repo, component=name, units=[u.unit_id for u in members])
        terms: Counter[str] = Counter()
        for u in members:
            rec = records.get(u.cache_key)
            if rec is None:
                continue
            f = rec.facts
            s.provides_routes += f.routes
            s.provides_grpc += f.grpc_services
            s.calls += f.clients
            s.produces += [t for t in f.topics if t.direction == "produce"]
            s.consumes += [t for t in f.topics if t.direction == "consume"]
            s.tables += f.entities
            if rec.extract is not None:
                s.responsibilities += rec.extract.responsibilities
                terms.update(t.lower() for t in rec.extract.domain_terms)
        s.domain_terms = [t for t, _ in terms.most_common(20)]
        summaries.append(s)
    return summaries


def _route_matches(template: str, concrete: str) -> bool:
    a = normalize_route(template).split("/")
    b = normalize_route(concrete).split("/")
    return len(a) == len(b) and all(x == y or "{param}" in (x, y) for x, y in zip(a, b, strict=True))


def _host_component(target: str, by_key: dict[str, str]) -> str | None:
    """The component a URL's host names: exactly, or as the end of a longer module name
    (customers-service -> spring-petclinic-customers-service). None when no single one matches."""
    try:
        host = urlsplit(target).hostname if "://" in target else None
    except ValueError:
        return None
    if not host:
        return None
    return component_named(host.split(".", 1)[0], by_key)


def component_named(name: str, by_key: dict[str, str]) -> str | None:
    """The component a service name refers to: exactly, or as the end of a longer module name.
    None when no single one matches."""
    hk = _key(name)
    if not hk:
        return None
    if hk in by_key:
        return by_key[hk]
    matches = {v for k, v in by_key.items() if k.endswith(hk) or (len(k) >= 4 and hk.endswith(k))}
    return matches.pop() if len(matches) == 1 else None


def resolve_runtime(summaries: list[ComponentSummary], facts: Iterable[RuntimeFact]) -> list[RuntimeFact]:
    """Runtime facts name components the way observability does (a service.name such as
    "cartservice"); map each end to a recovered component. Facts with an end that matches none, or
    more than one, are left out until a later recovery makes them unambiguous."""
    idents = {f"{s.repo}/{s.component}" for s in summaries}
    by_key = {_key(s.component): f"{s.repo}/{s.component}" for s in summaries}
    out = []
    for f in facts:
        src = f.source if f.source in idents else component_named(f.source, by_key)
        dst = f.target if f.target in idents else component_named(f.target, by_key)
        if src and dst and src != dst:
            out.append(f.model_copy(update={"source": src, "target": dst}))
    return out


def join(summaries: list[ComponentSummary], runtime: Iterable[RuntimeFact] = ()) -> SystemGraph:
    ident = {id(s): f"{s.repo}/{s.component}" for s in summaries}
    by_key = {_key(s.component): ident[id(s)] for s in summaries}

    grpc_providers: dict[str, set[str]] = defaultdict(set)
    for s in summaries:
        for g in s.provides_grpc:
            grpc_providers[g.service].add(ident[id(s)])

    edges: list[Edge] = []
    unresolved: list[Edge] = []
    for s in summaries:
        me = ident[id(s)]
        for c in s.calls:
            ev = [c.evidence]
            if c.kind == "grpc":
                providers = grpc_providers.get(c.target, set())
                if me in providers:
                    continue  # a client of its own service (a shipped stub, a health check)
                targets = providers
                kind, detail = EdgeKind.GRPC, c.target
            elif c.kind == "feign":
                found = by_key.get(_key(c.target))
                targets = {found} if found else set()
                kind, detail = EdgeKind.HTTP, c.target
            else:
                kind, detail = EdgeKind.HTTP, f"{c.method or 'ANY'} {c.target}"
                host = _host_component(c.target, by_key)
                if host:
                    targets = {host} - {me}
                elif "://" in c.target:
                    targets = set()  # an external host
                else:
                    path = c.target if c.target.startswith("/") else "/" + c.target.split("/", 1)[-1]
                    targets = {
                        ident[id(p)]
                        for p in summaries
                        if ident[id(p)] != me
                        and any(
                            _route_matches(r.path, path) and (c.method in (None, r.method) or r.method == "ANY")
                            for r in p.provides_routes
                        )
                    }
            if targets:
                edges += [Edge(source=me, target=t, kind=kind, detail=detail, evidence=ev) for t in sorted(targets)]
            else:
                unresolved.append(Edge(source=me, target=None, kind=kind, detail=detail, evidence=ev))

    consumers: dict[str, list[tuple[str, Evidence]]] = defaultdict(list)
    for s in summaries:
        for t in s.consumes:
            consumers[t.name].append((ident[id(s)], t.evidence))
    for s in summaries:
        for t in s.produces:
            for target, ev in consumers.get(t.name, []):
                if target != ident[id(s)]:
                    edges.append(
                        Edge(
                            source=ident[id(s)],
                            target=target,
                            kind=EdgeKind.TOPIC,
                            detail=t.name,
                            evidence=[t.evidence, ev],
                        )
                    )

    tables: dict[str, set[str]] = defaultdict(set)
    for s in summaries:
        for e in s.tables:
            tables[e.table].add(ident[id(s)])
    shared = {t: sorted(owners) for t, owners in sorted(tables.items()) if len(owners) > 1}

    edges = _dedupe(edges)
    _reconcile(edges, list(runtime))
    return SystemGraph(components=summaries, edges=edges, shared_tables=shared, unresolved_calls=_dedupe(unresolved))


def _dedupe(edges: list[Edge]) -> list[Edge]:
    merged: dict[tuple[str, str | None, EdgeKind, str], Edge] = {}
    for e in edges:
        k = (e.source, e.target, e.kind, e.detail)
        if k in merged:
            merged[k].evidence += [ev for ev in e.evidence if ev not in merged[k].evidence]
        else:
            merged[k] = e.model_copy(deep=True)
    return list(merged.values())


def _reconcile(edges: list[Edge], runtime: list[RuntimeFact]) -> None:
    """Mark each code edge against what was seen at runtime, and add edges seen only at runtime."""
    if not runtime:
        return
    observed_kinds = {r.kind for r in runtime}
    seen: dict[tuple[str, str, EdgeKind], RuntimeFact] = {(r.source, r.target, r.kind): r for r in runtime}
    matched: set[tuple[str, str, EdgeKind]] = set()
    for e in edges:
        if e.target is None:
            continue
        k = (e.source, e.target, e.kind)
        if k in seen:
            e.runtime = RuntimeStatus.CONFIRMED
            e.calls_per_min = seen[k].calls_per_min
            matched.add(k)
        elif e.kind in observed_kinds:
            e.runtime = RuntimeStatus.CODE_ONLY
    for k, r in seen.items():
        if k not in matched:
            edges.append(
                Edge(
                    source=r.source,
                    target=r.target,
                    kind=r.kind,
                    detail=r.detail,
                    runtime=RuntimeStatus.RUNTIME_ONLY,
                    calls_per_min=r.calls_per_min,
                )
            )


def unit_directory(unit_id: str) -> str:
    return posixpath.normpath(unit_id.split("#", 1)[0])

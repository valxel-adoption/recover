"""Read-only MCP tools, so agents in the Valxel SDLC tool can ask what an estate already does before
they design a change. The tools only read: starting jobs goes through the jobs API, which the tool
calls on a person's or a pipeline's behalf."""

from __future__ import annotations

import json
from typing import Any

from . import queries, readiness
from .store import Store


def build_server(store: Store) -> Any:
    from mcp.server.mcpserver import MCPServer  # optional dependency: pip install valxel-recover[service]
    from mcp.types import ToolAnnotations

    mcp = MCPServer(
        "valxel-recover",
        instructions="Read-only questions about a recovered estate. Answers come from one graph across every "
        "recovered repo; estate_coverage says which repos are in it and which calls it cannot place yet.",
    )
    read_only = ToolAnnotations(read_only_hint=True, open_world_hint=False)

    def answer(fn: Any, *args: Any) -> str:
        try:
            return json.dumps(fn(store, *args), indent=1)
        except queries.NotFound as exc:
            return json.dumps({"error": str(exc)})

    @mcp.tool(annotations=read_only)
    def find_capability(query: str) -> str:
        """Find components that already do something: matches routes, gRPC services, topics, tables,
        domain terms and recorded responsibilities. Every match carries file and line evidence."""
        return answer(queries.find_capability, query)

    @mcp.tool(annotations=read_only)
    def consumers_of(target: str) -> str:
        """Who calls a component, gRPC service, route ("GET /cart") or topic, with evidence and
        whether each call was seen at runtime."""
        return answer(queries.consumers_of, target)

    @mcp.tool(annotations=read_only)
    def impact_of_change(target: str, depth: int = 2) -> str:
        """Who is affected if a component or the contract it provides changes: consumers by level,
        up to `depth`, and components sharing its tables."""
        return answer(queries.impact_of_change, target, max(1, min(depth, 5)))

    @mcp.tool(annotations=read_only)
    def estate_coverage() -> str:
        """Which repos the estate graph covers, at which commits, and the calls it cannot place yet:
        internal ones (a repo not recovered yet, or code Recover cannot read) and third-party hosts.
        Check it before trusting that a capability or a consumer does not exist."""
        return answer(queries.coverage)

    @mcp.tool(annotations=read_only)
    def external_systems(target: str = "") -> str:
        """Systems outside the estate (third-party APIs, databases, queue managers, mail, file and
        directory servers, app servers, vendor SDKs) and who uses them, with evidence. With a
        component, its external dependencies; with a system ("api.stripe.com"), its users."""
        return answer(queries.external_systems, target or None)

    @mcp.tool(annotations=read_only)
    def readiness_check(repo: str, components: list[str] | None = None) -> str:
        """Whether a legacy repo is ready for the tool to change it: recovered at its head, edges seen
        at runtime, tests and declared contracts in place. The catalog and deployment-adapter checks
        need inputs the jobs API takes, so here they report needs_input. Failed checks come with
        the task that fixes them."""
        return answer(lambda st, r: readiness.readiness(st, r, components=components), repo)

    @mcp.tool(annotations=read_only)
    def repo_status(repo: str) -> str:
        """Whether a repo has been recovered (conformance level L0), at which commit, and how many
        units still need a person's review."""
        return answer(queries.repo_status, repo)

    return mcp

"""TypeScript and JavaScript: Express, Fastify and Koa routers, NestJS controllers, axios, fetch and
Angular HttpClient, gRPC services and clients from @grpc/grpc-js, kafkajs, and process.env keys."""

from __future__ import annotations

import re

import tree_sitter as ts

from ..models import Client, ConfigKey, GrpcService, Route, Topic, UnitFacts
from .base import HTTP_METHODS, evidence, looks_like_route, looks_like_url, parse, text, unquote, walk

STRING_TYPES = ("string", "template_string")
ROUTER_OBJECTS = re.compile(r"^(app|router|api|server|fastify|routes?|r|v\d+|\w*[Rr]outer|\w*[Aa]pp)$")
NEST_VERBS = {"Get": "GET", "Post": "POST", "Put": "PUT", "Delete": "DELETE", "Patch": "PATCH", "All": "ANY"}
HTTP_CLIENT_OBJECTS = re.compile(r"(axios|http|client|api|got|superagent|request|ky)", re.I)


def _string(node: ts.Node | None) -> str | None:
    if node is None or node.type not in STRING_TYPES:
        return None
    return unquote(text(node))


def _args(call: ts.Node) -> list[ts.Node]:
    args = call.child_by_field_name("arguments")
    return [] if args is None else [c for c in args.named_children if c.type != "comment"]


def _decorator_call(dec: ts.Node) -> tuple[str, list[ts.Node]]:
    expr = dec.named_children[0] if dec.named_children else None
    if expr is None:
        return "", []
    if expr.type == "call_expression":
        return text(expr.child_by_field_name("function")).rsplit(".", 1)[-1], _args(expr)
    return text(expr).rsplit(".", 1)[-1], []


def _class_decorators(cls: ts.Node) -> list[ts.Node]:
    decs = [c for c in cls.children if c.type == "decorator"]
    parent = cls.parent
    if parent is not None and parent.type == "export_statement":
        decs += [c for c in parent.children if c.type == "decorator"]
    return decs


def _join(base: str, sub: str) -> str:
    parts = [p.strip("/") for p in (base, sub) if p and p.strip("/")]
    return "/" + "/".join(parts)


def _nest(path: str, cls: ts.Node, facts: UnitFacts) -> None:
    base = None
    for dec in _class_decorators(cls):
        name, args = _decorator_call(dec)
        if name == "Controller":
            base = (_string(args[0]) if args else "") or ""
    if base is None:
        return
    body = cls.child_by_field_name("body")
    if body is None:
        return
    pending: list[ts.Node] = []
    for member in body.children:
        if member.type == "decorator":
            pending.append(member)
            continue
        if member.type == "method_definition":
            for dec in pending:
                name, args = _decorator_call(dec)
                if name in NEST_VERBS:
                    sub = (_string(args[0]) if args else "") or ""
                    facts.routes.append(
                        Route(
                            method=NEST_VERBS[name],
                            path=_join(base, sub),
                            framework="nestjs",
                            handler=f"{text(cls.child_by_field_name('name'))}.{text(member.child_by_field_name('name'))}",
                            evidence=evidence(path, dec),
                        )
                    )
        pending = []


def _call(path: str, call: ts.Node, facts: UnitFacts) -> None:
    fn = call.child_by_field_name("function")
    args = _args(call)
    first = _string(args[0]) if args else None

    if fn is not None and fn.type == "identifier":
        if text(fn) == "fetch" and first and looks_like_url(first):
            facts.clients.append(Client(kind="http", target=first, evidence=evidence(path, call)))
        return
    if fn is None or fn.type != "member_expression":
        return
    obj = text(fn.child_by_field_name("object"))
    prop = text(fn.child_by_field_name("property"))
    obj_tail = obj.rsplit(".", 1)[-1]

    if prop in HTTP_METHODS | {"all", "route"} and first and looks_like_route(first) and ROUTER_OBJECTS.match(obj_tail):
        facts.routes.append(
            Route(
                method="ANY" if prop in ("all", "route") else prop.upper(),
                path=first,
                framework="express",
                evidence=evidence(path, call),
            )
        )
    elif prop in HTTP_METHODS and first and looks_like_url(first) and HTTP_CLIENT_OBJECTS.search(obj_tail):
        facts.clients.append(Client(kind="http", target=first, method=prop.upper(), evidence=evidence(path, call)))
    elif prop == "addService" and args:
        m = re.search(r"(\w+)\.service$", text(args[0]))
        if m:
            facts.grpc_services.append(GrpcService(service=m.group(1), evidence=evidence(path, call)))
    elif prop in ("send", "subscribe") and args and args[0].type == "object":
        for pair in args[0].named_children:
            if pair.type != "pair":
                continue
            key = text(pair.child_by_field_name("key"))
            value = pair.child_by_field_name("value")
            names: list[str] = []
            if key == "topic":
                names = [n for n in [_string(value)] if n]
            elif key == "topics" and value is not None and value.type == "array":
                names = [n for c in value.named_children if (n := _string(c))]
            for name in names:
                facts.topics.append(
                    Topic(
                        name=name,
                        direction="produce" if prop == "send" else "consume",
                        evidence=evidence(path, call),
                    )
                )


def _new(path: str, node: ts.Node, facts: UnitFacts) -> None:
    ctor = node.child_by_field_name("constructor")
    name = text(ctor).rsplit(".", 1)[-1]
    if ctor is not None and ctor.type == "member_expression" and name.endswith(("Service", "Client")):
        facts.clients.append(Client(kind="grpc", target=name, evidence=evidence(path, node)))


def _env(path: str, node: ts.Node, facts: UnitFacts) -> None:
    obj = node.child_by_field_name("object")
    if text(obj) == "process.env":
        facts.config_keys.append(
            ConfigKey(key=text(node.child_by_field_name("property")), evidence=evidence(path, node))
        )


class TypeScriptPack:
    languages = ("typescript", "javascript")

    def facts(self, path: str, source: bytes) -> UnitFacts:
        facts = UnitFacts()
        grammar = "typescript" if path.endswith(".ts") else "tsx"
        for node in walk(parse(grammar, source)):
            if node.type == "class_declaration":
                _nest(path, node, facts)
            elif node.type == "call_expression":
                _call(path, node, facts)
            elif node.type == "new_expression":
                _new(path, node, facts)
            elif node.type == "member_expression":
                _env(path, node, facts)
        return facts

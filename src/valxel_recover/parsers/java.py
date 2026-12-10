"""Java: Spring MVC and WebFlux, JAX-RS, Spring Data and JPA, Kafka and JMS listeners, Feign,
RestTemplate and WebClient, gRPC servers and stubs, and @Value config keys."""

from __future__ import annotations

import re

import tree_sitter as ts

from ..models import Client, ConfigKey, Entity, GrpcService, Route, Topic, UnitFacts
from .base import evidence, looks_like_url, parse, text, unquote, walk

SPRING_MAPPINGS = {
    "GetMapping": "GET",
    "PostMapping": "POST",
    "PutMapping": "PUT",
    "DeleteMapping": "DELETE",
    "PatchMapping": "PATCH",
    "RequestMapping": "ANY",
}
JAXRS_METHODS = {"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"}
REST_TEMPLATE_CALLS = {
    "getForObject": "GET",
    "getForEntity": "GET",
    "postForObject": "POST",
    "postForEntity": "POST",
    "postForLocation": "POST",
    "put": "PUT",
    "delete": "DELETE",
    "patchForObject": "PATCH",
    "exchange": None,
}
_PLACEHOLDER = re.compile(r"\$\{([^}:]+)(:[^}]*)?\}")


def _join(base: str, sub: str) -> str:
    """A class mapping and a method mapping as one route, always starting with a slash."""
    parts = [p.strip("/") for p in (base, sub) if p and p.strip("/")]
    return "/" + "/".join(parts)


def _values(node: ts.Node, normalize: bool = True) -> list[str]:
    """String values of an annotation element: a literal, an array of literals, or a constant name."""
    if node.type == "string_literal":
        v = unquote(text(node), normalize)
        return [v] if v is not None else []
    if node.type == "element_value_array_initializer":
        out: list[str] = []
        for child in node.named_children:
            out.extend(_values(child, normalize))
        return out
    if node.type in ("field_access", "identifier"):
        return [text(node).rsplit(".", 1)[-1]]
    return []


def annotation_args(annotation: ts.Node, normalize: bool = True) -> dict[str, list[str]]:
    args: dict[str, list[str]] = {}
    arg_list = annotation.child_by_field_name("arguments")
    if arg_list is None:
        return args
    for child in arg_list.named_children:
        if child.type == "element_value_pair":
            key = text(child.child_by_field_name("key"))
            value = child.child_by_field_name("value")
            if value is not None:
                args.setdefault(key, []).extend(_values(value, normalize))
        else:
            args.setdefault("value", []).extend(_values(child, normalize))
    return args


def annotations(decl: ts.Node) -> dict[str, ts.Node]:
    mods = next((c for c in decl.children if c.type == "modifiers"), None)
    found: dict[str, ts.Node] = {}
    if mods is None:
        return found
    for a in mods.named_children:
        if a.type in ("annotation", "marker_annotation"):
            name = text(a.child_by_field_name("name")).rsplit(".", 1)[-1]
            found[name] = a
    return found


def _paths(args: dict[str, list[str]]) -> list[str]:
    return args.get("value") or args.get("path") or [""]


def _class_routes(path: str, cls: ts.Node, facts: UnitFacts) -> None:
    anns = annotations(cls)
    body = cls.child_by_field_name("body")
    if body is None:
        return
    feign = anns.get("FeignClient")
    if feign is not None:
        args = annotation_args(feign)
        name = (args.get("name") or args.get("value") or args.get("url") or ["unknown"])[0]
        facts.clients.append(Client(kind="feign", target=name, evidence=evidence(path, feign)))
    bases = [""]
    if "RequestMapping" in anns:
        bases = _paths(annotation_args(anns["RequestMapping"]))
    elif "Path" in anns:
        bases = _paths(annotation_args(anns["Path"]))
    for member in body.named_children:
        if member.type != "method_declaration":
            continue
        manns = annotations(member)
        handler = f"{text(cls.child_by_field_name('name'))}.{text(member.child_by_field_name('name'))}"
        for name, verb in SPRING_MAPPINGS.items():
            if name not in manns:
                continue
            args = annotation_args(manns[name])
            methods = [m.upper() for m in args.get("method", [])] or [verb]
            for base in bases:
                for sub in _paths(args):
                    for m in methods:
                        route_path = _join(base, sub)
                        if feign is not None:
                            facts.clients.append(
                                Client(kind="http", target=route_path, method=m, evidence=evidence(path, manns[name]))
                            )
                        else:
                            facts.routes.append(
                                Route(
                                    method=m,
                                    path=route_path,
                                    framework="spring",
                                    handler=handler,
                                    evidence=evidence(path, manns[name]),
                                )
                            )
        jax_verbs = [v for v in JAXRS_METHODS if v in manns]
        if jax_verbs and ("Path" in manns or "Path" in anns):
            subs = _paths(annotation_args(manns["Path"])) if "Path" in manns else [""]
            for base in bases:
                for sub in subs:
                    for v in jax_verbs:
                        facts.routes.append(
                            Route(
                                method=v,
                                path=_join(base, sub),
                                framework="jax-rs",
                                handler=handler,
                                evidence=evidence(path, manns[v]),
                            )
                        )


def _entity(path: str, cls: ts.Node, facts: UnitFacts) -> None:
    anns = annotations(cls)
    if "Entity" not in anns and "Document" not in anns:
        return
    name = text(cls.child_by_field_name("name"))
    table = name.lower()
    if "Table" in anns:
        table = (annotation_args(anns["Table"]).get("name") or [table])[0]
    facts.entities.append(Entity(name=name, table=table, evidence=evidence(path, anns.get("Entity") or cls)))


def _grpc_server(path: str, cls: ts.Node, facts: UnitFacts) -> None:
    sup = cls.child_by_field_name("superclass")
    if sup is None:
        return
    m = re.search(r"(\w+)Grpc\.(\w+)ImplBase", text(sup))
    if m:
        body = cls.child_by_field_name("body")
        methods = []
        if body is not None:
            methods = [
                text(c.child_by_field_name("name")) for c in body.named_children if c.type == "method_declaration"
            ]
        facts.grpc_services.append(GrpcService(service=m.group(1), methods=methods, evidence=evidence(path, cls)))


def _listeners(path: str, method: ts.Node, facts: UnitFacts) -> None:
    anns = annotations(method)
    for name, system, key in (("KafkaListener", "kafka", "topics"), ("JmsListener", "jms", "destination")):
        if name in anns:
            args = annotation_args(anns[name])
            for topic in args.get(key, []) + (args.get("value", []) if name == "KafkaListener" else []):
                facts.topics.append(
                    Topic(name=topic, direction="consume", system=system, evidence=evidence(path, anns[name]))
                )
    if "Value" in anns:
        for raw in annotation_args(anns["Value"], normalize=False).get("value", []):
            for m in _PLACEHOLDER.finditer(raw):
                facts.config_keys.append(ConfigKey(key=m.group(1), evidence=evidence(path, anns["Value"])))


def _concat_parts(node: ts.Node) -> list[ts.Node]:
    if node.type == "binary_expression" and text(node.child_by_field_name("operator")) == "+":
        return _concat_parts(node.child_by_field_name("left")) + _concat_parts(node.child_by_field_name("right"))
    if node.type == "parenthesized_expression" and node.named_children:
        return _concat_parts(node.named_children[0])
    return [node]


def _url_arg(node: ts.Node | None) -> str | None:
    """A URL argument: a literal, or a concatenation like `host + "/owners/" + id + "/pets"`.
    A leading non-literal is the base URL (dropped); later ones are path parameters."""
    if node is None:
        return None
    if node.type == "string_literal":
        return unquote(text(node))
    if node.type != "binary_expression":
        return None
    parts = _concat_parts(node)
    out: list[str] = []
    for i, part in enumerate(parts):
        if part.type == "string_literal":
            out.append(unquote(text(part)) or "")
        elif i > 0:
            out.append("{param}")
    if not any(p.type == "string_literal" for p in parts):
        return None
    joined = "".join(out).split("?", 1)[0]
    if parts[0].type != "string_literal" and not joined.startswith("/"):
        joined = "/" + joined
    return joined


def _invocation(path: str, call: ts.Node, facts: UnitFacts) -> None:
    name = text(call.child_by_field_name("name"))
    obj = text(call.child_by_field_name("object")).lower()
    args = call.child_by_field_name("arguments")
    first = args.named_children[0] if args is not None and args.named_children else None
    first_str = unquote(text(first)) if first is not None and first.type == "string_literal" else None
    first_url = _url_arg(first)

    if name in REST_TEMPLATE_CALLS and ("rest" in obj or "template" in obj) and first_url and looks_like_url(first_url):
        first_str = first_url
        method = REST_TEMPLATE_CALLS[name]
        if method is None and args is not None and len(args.named_children) > 1:
            method = text(args.named_children[1]).rsplit(".", 1)[-1].upper() or None
        facts.clients.append(Client(kind="http", target=first_str, method=method, evidence=evidence(path, call)))
    elif name == "uri" and first_url and looks_like_url(first_url):
        first_str = first_url
        verb = None
        inner = call.child_by_field_name("object")
        if inner is not None and inner.type == "method_invocation":
            verb = text(inner.child_by_field_name("name")).upper() or None
        facts.clients.append(Client(kind="http", target=first_str, method=verb, evidence=evidence(path, call)))
    elif name == "send" and ("kafka" in obj or "template" in obj) and first_str:
        facts.topics.append(Topic(name=first_str, direction="produce", evidence=evidence(path, call)))
    elif name in ("newBlockingStub", "newStub", "newFutureStub"):
        m = re.search(r"(\w+)Grpc$", text(call.child_by_field_name("object")))
        if m:
            facts.clients.append(Client(kind="grpc", target=m.group(1), evidence=evidence(path, call)))
    elif name in ("getProperty", "getRequiredProperty") and "env" in obj and first_str:
        facts.config_keys.append(ConfigKey(key=first_str, evidence=evidence(path, call)))


class JavaPack:
    languages = ("java",)

    def facts(self, path: str, source: bytes) -> UnitFacts:
        facts = UnitFacts()
        root = parse("java", source)
        for node in walk(root):
            if node.type in ("class_declaration", "interface_declaration"):
                _class_routes(path, node, facts)
                _entity(path, node, facts)
                _grpc_server(path, node, facts)
            elif node.type in ("method_declaration", "field_declaration"):
                _listeners(path, node, facts)
            elif node.type == "method_invocation":
                _invocation(path, node, facts)
        return facts

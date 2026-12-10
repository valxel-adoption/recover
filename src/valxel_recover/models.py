"""The records Recover produces. Every fact carries evidence that someone can check against the code."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field


def utcnow() -> datetime:
    return datetime.now(UTC)


class Evidence(BaseModel):
    """Where a fact comes from: a file and line at a commit, and optionally the words it rests on."""

    path: str
    line: int = Field(ge=1)
    quote: str | None = None


# --- Parser facts (C1): found deterministically, used to check what the model says ---------------


class Route(BaseModel):
    method: str  # GET, POST, ... or ANY
    path: str
    framework: str
    handler: str | None = None
    evidence: Evidence


class GrpcService(BaseModel):
    service: str
    methods: list[str] = []
    evidence: Evidence


class Client(BaseModel):
    """An outbound call this code makes."""

    kind: Literal["http", "grpc", "feign"]
    target: str  # URL template, host, gRPC service or Feign client name
    method: str | None = None
    evidence: Evidence


class Topic(BaseModel):
    name: str
    direction: Literal["produce", "consume"]
    system: str = "kafka"  # kafka, jms, celery, ...
    evidence: Evidence


class Entity(BaseModel):
    """A table the code owns or reads through an ORM, or one a migration creates."""

    name: str
    table: str
    evidence: Evidence


class ConfigKey(BaseModel):
    key: str
    evidence: Evidence


class UnitFacts(BaseModel):
    routes: list[Route] = []
    grpc_services: list[GrpcService] = []
    clients: list[Client] = []
    topics: list[Topic] = []
    entities: list[Entity] = []
    config_keys: list[ConfigKey] = []

    def extend(self, other: UnitFacts) -> None:
        for name in UnitFacts.model_fields:
            getattr(self, name).extend(getattr(other, name))

    def is_empty(self) -> bool:
        return not any(getattr(self, name) for name in UnitFacts.model_fields)


# --- Planning (C1) ---------------------------------------------------------------------------------


class FileRef(BaseModel):
    path: str
    blob_sha: str
    size: int
    language: str


class Unit(BaseModel):
    """A group of files read together: one package or directory, within a token budget."""

    repo: str
    unit_id: str  # stable within a repo, e.g. "src/main/java/com/acme/orders#1"
    language: str
    files: list[FileRef]
    est_tokens: int
    cache_key: str


class RepoInventory(BaseModel):
    """What Discover finds in one repo without any model call."""

    repo: str
    commit: str
    languages: dict[str, int]  # language -> files
    build_tools: list[str]
    ci: list[str]
    deploy: list[str]
    owners: list[str]  # from CODEOWNERS, else most frequent committers
    components: list[Component] = []


class Component(BaseModel):
    """Something that deploys on its own: a Dockerfile, a chart or a build target."""

    repo: str
    name: str
    root: str  # directory the component builds from
    kind: Literal["dockerfile", "chart", "build"]
    evidence: Evidence


RepoInventory.model_rebuild()


# --- Map and validate (C2, C3) -------------------------------------------------------------------


class Claim(BaseModel):
    text: str
    evidence: list[Evidence] = Field(min_length=1)


class ExtractEndpoint(BaseModel):
    method: str
    path: str
    purpose: str
    evidence: Evidence


class ExtractCall(BaseModel):
    target: str
    kind: Literal["http", "grpc", "topic", "table", "other"]
    purpose: str
    evidence: Evidence


class UnitExtract(BaseModel):
    """What the model says one unit does. Every item points at code."""

    responsibilities: list[Claim] = []
    endpoints: list[ExtractEndpoint] = []
    outbound_calls: list[ExtractCall] = []
    domain_terms: list[str] = []
    config_keys: list[str] = []
    decisions: list[Claim] = []
    risks: list[Claim] = []


class ExtractStatus(StrEnum):
    VALID = "valid"
    NEEDS_REVIEW = "needs_review"
    SUPERSEDED = "superseded"


class ExtractRecord(BaseModel):
    cache_key: str
    repo: str
    unit_id: str
    status: ExtractStatus
    extract: UnitExtract | None
    facts: UnitFacts
    errors: list[str] = []
    attempts: int = 1
    model: str
    data_class: str
    created_at: datetime = Field(default_factory=utcnow)


# --- Reduce and join (C4) ------------------------------------------------------------------------


class ComponentSummary(BaseModel):
    repo: str
    component: str
    units: list[str]
    responsibilities: list[Claim] = []
    provides_routes: list[Route] = []
    provides_grpc: list[GrpcService] = []
    produces: list[Topic] = []
    consumes: list[Topic] = []
    calls: list[Client] = []
    tables: list[Entity] = []
    domain_terms: list[str] = []


class EdgeKind(StrEnum):
    HTTP = "http"
    GRPC = "grpc"
    TOPIC = "topic"
    TABLE = "table"


class RuntimeStatus(StrEnum):
    CONFIRMED = "confirmed"  # in the code and seen at runtime
    CODE_ONLY = "code_only"  # in the code, not seen in the window
    RUNTIME_ONLY = "runtime_only"  # seen at runtime, not found in the code
    UNKNOWN = "unknown"  # no runtime evidence for this kind of edge


class Edge(BaseModel):
    source: str  # "repo/component"
    target: str | None  # "repo/component", or None when no provider was found in scope
    kind: EdgeKind
    detail: str  # route, gRPC method, topic or table
    evidence: list[Evidence] = []
    runtime: RuntimeStatus = RuntimeStatus.UNKNOWN
    calls_per_min: float | None = None


class RuntimeFact(BaseModel):
    """An edge seen at runtime by Discover: traffic, never payloads."""

    source: str
    target: str
    kind: EdgeKind
    detail: str
    calls_per_min: float | None = None
    window: str


class SystemGraph(BaseModel):
    components: list[ComponentSummary]
    edges: list[Edge]
    shared_tables: dict[str, list[str]] = {}  # table -> components that touch it
    unresolved_calls: list[Edge] = []
    built_at: datetime | None = None


class RepoSnapshot(BaseModel):
    """What the estate knows about one repo: its latest recovery. The estate graph is the join of
    every repo's latest snapshot, so a batch recovered later links to batches recovered earlier."""

    repo: str  # the repo's name in the estate: "owner/name" for https URLs, the directory name otherwise
    source: str  # the URL or resolved path it was recovered from
    commit: str
    job_id: str
    data_class: str = "general"
    recovered_at: datetime = Field(default_factory=utcnow)
    units: int = 0
    needs_review: int = 0
    owners: list[str] = []  # CODEOWNERS, else most frequent committers
    test_files: dict[str, int] = {}  # component -> test files under its root
    declared: DeclaredContracts = Field(default_factory=lambda: DeclaredContracts())
    summaries: list[ComponentSummary] = []


class DeclaredContracts(BaseModel):
    """Interfaces the repo declares in contract files (OpenAPI, .proto), as opposed to ones found in code."""

    routes: list[str] = []  # "METHOD /path"
    grpc: list[str] = []  # service names


# --- Jobs ----------------------------------------------------------------------------------------


class RepoScope(BaseModel):
    repo: str  # local path or clone URL
    commit: str = "HEAD"


class JobStage(StrEnum):
    QUEUED = "queued"
    DISCOVER = "discover"
    PLAN = "plan"
    MAP = "map"
    REDUCE = "reduce"
    DONE = "done"
    FAILED = "failed"


class JobCounts(BaseModel):
    units: int = 0
    cached: int = 0
    mapped: int = 0
    valid: int = 0
    needs_review: int = 0
    model_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0


class Job(BaseModel):
    job_id: str
    scope: list[RepoScope]
    data_class: str = "general"
    stage: JobStage = JobStage.QUEUED
    repos: dict[str, JobStage] = {}  # each repo's own stage; repos in a job run in parallel
    round: int = 0
    counts: JobCounts = Field(default_factory=JobCounts)
    error: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


RepoSnapshot.model_rebuild()

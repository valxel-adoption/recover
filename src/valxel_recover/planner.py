"""C1: plan units from a commit. Files are grouped by directory (a package) within a token budget,
and each unit gets a cache key from its blob hashes and the schema, prompt and parser versions, so a
re-run after a change redoes only the units whose code changed."""

from __future__ import annotations

import hashlib
import posixpath
from collections import defaultdict
from collections.abc import Iterable

from . import PARSER_VERSION, PROMPT_VERSION, SCHEMA_VERSION
from .gitutil import TreeEntry
from .models import FileRef, Unit

# Source languages that become map units. Other files (proto, SQL, OpenAPI, manifests) feed parser
# facts and component detection instead.
SOURCE_EXTENSIONS = {
    ".java": "java",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".py": "python",
    ".go": "go",
}

SKIP_DIRS = {
    "node_modules",
    "vendor",
    "third_party",
    "third-party",
    "dist",
    "build",
    "target",
    "out",
    ".git",
    ".github",
    "__pycache__",
    ".venv",
    "venv",
    "coverage",
    "generated",
}
TEST_DIRS = {"test", "tests", "__tests__", "spec", "testdata", "e2e", "it"}
GENERATED_SUFFIXES = (".pb.go", "_pb2.py", "_pb2_grpc.py", ".pb.ts", "_grpc.pb.go", ".min.js", ".d.ts", ".gen.go")

MAX_FILE_BYTES = 200_000
DEFAULT_TOKEN_BUDGET = 12_000


def language_of(path: str) -> str | None:
    return SOURCE_EXTENSIONS.get(posixpath.splitext(path)[1].lower())


def is_test_path(path: str) -> bool:
    parts = path.split("/")
    name = parts[-1]
    if any(p.lower() in TEST_DIRS for p in parts[:-1]):
        return True
    lower = name.lower()
    return (
        lower.startswith("test_")
        or lower.endswith(("_test.go", "_test.py"))
        or name.endswith(("Test.java", "Tests.java", "IT.java"))  # JUnit and Failsafe naming
        or ".test." in lower
        or ".spec." in lower
    )


def is_skipped(path: str) -> bool:
    parts = path.split("/")
    if any(p in SKIP_DIRS for p in parts[:-1]):
        return True
    return path.endswith(GENERATED_SUFFIXES)


def estimate_tokens(size_bytes: int) -> int:
    return max(1, size_bytes // 4)


def cache_key(repo: str, unit_id: str, blob_shas: Iterable[str]) -> str:
    h = hashlib.sha256()
    for part in (repo, unit_id, SCHEMA_VERSION, PROMPT_VERSION, PARSER_VERSION, *sorted(blob_shas)):
        h.update(part.encode())
        h.update(b"\0")
    return h.hexdigest()


def source_files(entries: Iterable[TreeEntry], include_tests: bool = False) -> list[FileRef]:
    files = []
    for e in entries:
        lang = language_of(e.path)
        if not lang or is_skipped(e.path) or e.size > MAX_FILE_BYTES or e.size == 0:
            continue
        if not include_tests and is_test_path(e.path):
            continue
        files.append(FileRef(path=e.path, blob_sha=e.blob_sha, size=e.size, language=lang))
    return files


def plan_units(
    repo: str,
    entries: Iterable[TreeEntry],
    token_budget: int = DEFAULT_TOKEN_BUDGET,
    include_tests: bool = False,
) -> list[Unit]:
    """Group source files into units: one directory and one language at a time, split when a
    directory's files exceed the token budget. A file larger than the budget is a unit on its own."""
    groups: dict[tuple[str, str], list[FileRef]] = defaultdict(list)
    for f in source_files(entries, include_tests):
        groups[(posixpath.dirname(f.path) or ".", f.language)].append(f)

    units: list[Unit] = []
    for (directory, lang), files in sorted(groups.items()):
        files.sort(key=lambda f: f.path)
        batches: list[list[FileRef]] = [[]]
        tokens = 0
        for f in files:
            t = estimate_tokens(f.size)
            if batches[-1] and tokens + t > token_budget:
                batches.append([])
                tokens = 0
            batches[-1].append(f)
            tokens += t
        for index, batch in enumerate(batches, start=1):
            unit_id = f"{directory}#{lang}#{index}"
            units.append(
                Unit(
                    repo=repo,
                    unit_id=unit_id,
                    language=lang,
                    files=batch,
                    est_tokens=sum(estimate_tokens(f.size) for f in batch),
                    cache_key=cache_key(repo, unit_id, (f.blob_sha for f in batch)),
                )
            )
    return units

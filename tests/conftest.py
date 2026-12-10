from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

ORDERS_CONTROLLER = """package com.acme.orders;

@RestController
@RequestMapping("/api/orders")
public class OrderController {
  @Value("${orders.limit}") int limit;

  @GetMapping("/{id}")
  public Order get(@PathVariable String id) {
    return repo.find(id);
  }

  @PostMapping
  public Order create(@RequestBody Order o) {
    kafkaTemplate.send("orders.created", o);
    return o;
  }
}
"""

ORDERS_ENTITY = """package com.acme.orders;

@Entity
@Table(name = "orders")
public class Order {}
"""

ORDERS_GRPC = """package com.acme.orders;

public class PricingImpl extends PricingServiceGrpc.PricingServiceImplBase {
  public void quote() {}
}
"""

GATEWAY_MAIN = """package main

func main() {
\tr.HandleFunc("/checkout", checkout).Methods("POST")
\tc := pb.NewPricingServiceClient(conn)
\tresp, _ := http.Get("http://orders/api/orders/42")
\trows, _ := db.Query("SELECT id FROM orders")
\t_ = os.Getenv("PORT")
}
"""

BILLING_WORKER = """from kafka import KafkaConsumer

consumer = KafkaConsumer("orders.created")

def handle():
    return requests.post("/api/orders", json={})
"""


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def make_repo(root: Path, name: str, files: dict[str, str]) -> Path:
    repo = root / name
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "dev@example.com")
    git(repo, "config", "user.name", "Dev One")
    write(repo, files)
    return repo


def write(repo: Path, files: dict[str, str], message: str = "commit") -> str:
    for rel, body in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def estate(tmp_path: Path) -> dict[str, Path]:
    """Two repos and four components: a Java orders service, a Go gateway, a Python billing worker."""
    orders = make_repo(
        tmp_path,
        "orders",
        {
            "orders/Dockerfile": "FROM eclipse-temurin:21\n",
            "orders/src/main/java/com/acme/orders/OrderController.java": ORDERS_CONTROLLER,
            "orders/src/main/java/com/acme/orders/Order.java": ORDERS_ENTITY,
            "orders/src/main/java/com/acme/orders/PricingImpl.java": ORDERS_GRPC,
            "orders/src/test/java/com/acme/orders/OrderControllerTest.java": "class OrderControllerTest {}\n",
            "pom.xml": "<project/>\n",
            "CODEOWNERS": "* @acme/orders-team @alice\n",
            ".github/workflows/ci.yml": "name: ci\n",
            "proto/pricing.proto": "service PricingService {\n  rpc Quote(Req) returns (Resp);\n}\n",
        },
    )
    platform = make_repo(
        tmp_path,
        "platform",
        {
            "gateway/Dockerfile": "FROM golang:1.23\n",
            "gateway/main.go": GATEWAY_MAIN,
            "billing/Dockerfile": "FROM python:3.12\n",
            "billing/worker.py": BILLING_WORKER,
            "billing/vendor/lib.py": "def x(): pass\n",
            "deploy/k8s.yaml": "apiVersion: apps/v1\nkind: Deployment\n",
        },
    )
    return {"orders": orders, "platform": platform}

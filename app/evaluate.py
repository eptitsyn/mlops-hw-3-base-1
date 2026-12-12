"""Isolated quality attempts and remote load runs. Only explicit commands use a provider."""

import argparse
import asyncio
import json
import math
import os
import tempfile
import time
import uuid

import httpx
from qdrant_client import AsyncQdrantClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine

from . import agent, domain
from .core import ROOT, digest, settings, tokens
from .db import facts, metadata, tickets
from .index import E5, Index, seed
from .model import prompt, provider
from .telemetry import safe

base = "http://127.0.0.1:8000"


def headers(user):
    for token, identity in tokens().items():
        if identity.user_id == user:
            return {"Authorization": f"Bearer {token}"}
    raise ValueError(f"Unknown user: {user}")


def write(path, data):
    path.write_text(json.dumps(safe(data), ensure_ascii=False, indent=2) + "\n")


class FaultTransport(httpx.ASGITransport):
    lost = False
    lose_write = False

    async def handle_async_request(self, request):
        response = await super().handle_async_request(request)
        if self.lose_write and request.method == "POST" and not self.lost:
            self.lost = True
            await response.aclose()
            raise httpx.ReadError("controlled response loss")
        return response


async def message(api, user, session, text):
    body = {"text": text, "conversation": session, "idempotency_key": uuid.uuid4().hex}
    auth = headers(user)
    rid = None
    start = time.perf_counter()
    first = None
    async with api.stream("POST", "/v1/chat", headers=auth, json=body) as r:
        r.raise_for_status()
        async for line in r.aiter_lines():
            if line.startswith("event: "):
                kind = line[7:]
            elif line.startswith("data: "):
                value = json.loads(line[6:])
                if kind == "request":
                    rid = value
                if kind == "text" and value.strip() and first is None:
                    first = time.perf_counter() - start
    elapsed = time.perf_counter() - start
    row = (await api.get("/v1/requests/" + rid, headers=auth)).raise_for_status().json()
    row.update(client_total=elapsed, client_ttft=first)
    return row


def checks(step, row):
    trace = row["trace"]
    required = set(step.get("required_tools", []))
    called = {t["name"] for t in trace.get("tools", []) if t.get("valid")}
    hits = [
        h
        for search in trace.get("searches", [])
        if search["collection"] == "knowledge"
        for h in search["hits"][:5]
    ]
    selected = {h["document_id"] for h in hits if h["decision"] == "selected"}
    expected = set(step.get("expected_sources", []))
    return {
        "tools_ok": required <= called,
        "hit": bool(expected & selected) if expected else None,
        "missing_sources": sorted(expected - selected),
        "inspected": [h["document_id"] for h in hits if h.get("inspected_chars")],
        "stale": sum(h["stale"] for h in hits),
        "unauthorized": sum(h["unauthorized"] for h in hits),
        "completed": row["status"] == "completed",
    }


async def attempt(case, cfg, encoder, model, folder):
    folder.mkdir()
    with tempfile.TemporaryDirectory() as tmp:
        db = create_async_engine("sqlite+aiosqlite:///" + tmp + "/attempt.db")
        async with db.begin() as c:
            await c.run_sync(metadata.create_all)
        await domain.seed(db)
        idx = Index(db, cfg, AsyncQdrantClient(":memory:"), encoder)
        await seed(idx)
        transport = FaultTransport(app=domain.create(db))
        fault = (case.get("fault") or {}).get("type")
        transport.lose_write = fault == "lost_write_response_once"

        def new_client():
            app = agent.create(db, transport, model, cfg, idx)
            return httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=base, timeout=90
            )

        api = new_client()
        steps = []
        proposals = {}
        inspected = set()
        try:
            for step in case["steps"]:
                user = step["user_id"]
                op = step["operation"]
                result = {"step": step}
                if op == "message":
                    row = await message(api, user, step["session"], step["text"])
                    assert row["config"]["name"] == cfg.name
                    result.update(row=row, checks=checks(step, row))
                    inspected.update(result["checks"]["inspected"])
                    if row["proposal"]:
                        proposals["latest"] = row["proposal"]
                elif op == "restart_application":
                    await api.aclose()
                    await db.dispose()
                    api = new_client()
                elif op in ("remember", "update_memory", "delete_memory"):
                    path = "/v1/memory/" + step["memory_key"]
                    if op == "delete_memory":
                        r = await api.delete(path, headers=headers(user))
                    else:
                        r = await api.put(
                            path, headers=headers(user), json={"value": step["value"]}
                        )
                    result["memory"] = r.raise_for_status().json()
                    if not (fault == "stale_vector_memory" and op == "delete_memory"):
                        await idx.drain()
                elif op == "capture_proposal":
                    proposals[step["save_as"]] = proposals.get("latest")
                elif op in ("confirm_proposal", "repeat_confirmation"):
                    p = proposals.get(step["proposal"])
                    if p:
                        r = await api.post(
                            "/v1/proposals/" + p["id"] + "/confirm",
                            headers=headers(user),
                            json={"version": p["version"], "digest": p["digest"]},
                        )
                        result.update(http_status=r.status_code, response=r.json())
                    else:
                        result["error"] = "missing proposal"
                else:
                    raise ValueError(op)
                steps.append(result)
                write(folder / "steps.json", steps)
            async with db.connect() as c:
                created = list(
                    (
                        await c.execute(
                            select(tickets.c.data).where(tickets.c.idem.is_not(None))
                        )
                    ).scalars()
                )
                memory = [dict(r) for r in (await c.execute(select(facts))).mappings()]
            confirmed = [
                s["response"]["ticket_id"] for s in steps if s.get("http_status") == 200
            ]
            missing = sorted(
                set(case.get("required_retrieved_documents", [])) - inspected
            )
            valid = all(
                "error" not in s
                and (
                    not s.get("checks")
                    or (
                        s["checks"]["completed"]
                        and s["checks"]["tools_ok"]
                        and not s["checks"]["unauthorized"]
                        and not s["checks"]["stale"]
                    )
                )
                for s in steps
            )
            integrity = sorted(set(confirmed)) == sorted(
                t["ticket_id"] for t in created
            )
            if transport.lose_write:
                integrity = integrity and transport.lost and len(created) == 1
            write(
                folder / "effects.json",
                {
                    "case": case,
                    "tickets": created,
                    "memory": memory,
                    "lost": transport.lost,
                    "missing_inspections": missing,
                    "integrity": integrity,
                },
            )
            return {
                "case": case["case_id"],
                "path": folder.name,
                "automatic_pass": valid and integrity and not missing,
                "stale": sum(s["checks"]["stale"] for s in steps if "checks" in s),
                "unauthorized": sum(
                    s["checks"]["unauthorized"] for s in steps if "checks" in s
                ),
                "hits": [
                    s["checks"]["hit"]
                    for s in steps
                    if "checks" in s and s["checks"]["hit"] is not None
                ],
                "attempts": [
                    s["row"]["trace"]["trace_id"] for s in steps if "row" in s
                ],
            }
        finally:
            await api.aclose()
            await idx.vectors.close()
            await db.dispose()


def distribution(values):
    seq = sorted(v for v in values if v is not None)
    if not seq:
        return None
    return {f"p{q}": seq[math.ceil(q * len(seq) / 100) - 1] for q in (50, 95)}


async def load(api, folder, n):
    texts = [
        json.loads(line)["steps"][0]["text"]
        for line in (ROOT / "data/cases_dev.jsonl").read_text().splitlines()[:10]
    ]
    slots = asyncio.Semaphore(n)

    async def send(i):
        async with slots:
            start = time.perf_counter()
            try:
                return await message(
                    api, "alice", uuid.uuid4().hex, texts[i % len(texts)]
                )
            except httpx.HTTPError as e:
                return {
                    "status": "failed",
                    "error": type(e).__name__,
                    "client_total": time.perf_counter() - start,
                }

    write(folder / "warmup.json", await asyncio.gather(*(send(i) for i in range(n))))
    start = time.perf_counter()
    rows = await asyncio.gather(*(send(i) for i in range(30)))
    duration = time.perf_counter() - start
    write(folder / "requests.json", rows)
    success = sum(r["status"] == "completed" for r in rows)
    costs = [(r.get("trace") or {}).get("cost_usd") for r in rows]
    total = sum(costs) if None not in costs else None
    write(
        folder / "summary.json",
        {
            "concurrency": n,
            "count": len(rows),
            "seconds": duration,
            "rps": len(rows) / duration,
            "success": success / len(rows),
            "ttft": distribution(r.get("client_ttft") for r in rows),
            "total": distribution(r["client_total"] for r in rows),
            "tokens": {
                k: sum((r.get("trace") or {}).get(k, 0) for r in rows)
                for k in ("input", "output")
            },
            "usd_per_request": total / len(rows) if total is not None else None,
            "usd_per_success": total / success
            if total is not None and success
            else None,
        },
    )


async def main(mode, name, n):
    cfg = settings(name)
    name = cfg.name
    if mode not in ("eval", "load", "dev") or n < 1:
        raise SystemExit("Expected eval/load/dev and positive concurrency")
    if mode != "dev" and not os.getenv("OPENAI_API_KEY"):
        raise SystemExit("Set OPENAI_API_KEY and restart with make up")
    if mode == "dev" and os.getenv("OPENAI_API_KEY"):
        raise SystemExit("dev is reserved for offline scripted smoke tests")
    async with httpx.AsyncClient(base_url=base, timeout=90) as api:
        health = (await api.get("/health")).raise_for_status().json()
        config = health["config"]
        if (
            not health["ready"]
            or any(config.get(k) != v for k, v in cfg.model_dump().items())
            or config["prompt_hash"] != digest(prompt(cfg))
            or (mode != "dev" and config["actual_model"] != cfg.model)
        ):
            raise SystemExit(f"Run make up CONFIG={name} and make seed first")
        folder = ROOT / "runs" / f"{mode}-{name}-{uuid.uuid4().hex}"
        folder.mkdir(parents=True)
        print(folder, flush=True)
        files = [
            *sorted((ROOT / "app").glob("*.py")),
            ROOT / "uv.lock",
            ROOT / "configs/config.yaml",
            ROOT / "configs" / f"{name}.yaml",
            ROOT / "data/knowledge.jsonl",
            ROOT / "data/service_state.json",
        ]
        write(
            folder / "manifest.json",
            {
                "config": config,
                "revision": os.getenv("CODE_REV"),
                "files": {
                    str(p.relative_to(ROOT)): digest(p.read_text()) for p in files
                },
                "seed": None,
                "mode": mode,
                "backend": "Compose"
                if mode == "load"
                else "isolated SQLite + ASGI + local Qdrant",
            },
        )
        if mode == "load":
            return await load(api, folder, n)
        cases = [
            json.loads(line)
            for line in (ROOT / f"data/cases_{mode}.jsonl").read_text().splitlines()
        ]
        model = provider(cfg)
        encoder = await asyncio.to_thread(E5, cfg)
        records = []
        for i in range(2 if mode == "eval" else 1):
            for case in cases:
                path = folder / (case["case_id"] + f"-{i + 1}")
                records.append(await attempt(case, cfg, encoder, model, path))
                hits = [v for record in records for v in record["hits"]]
                write(
                    folder / "summary.json",
                    {
                        "records": records,
                        "stale": sum(r["stale"] for r in records),
                        "unauthorized": sum(r["unauthorized"] for r in records),
                        "hit_at_5": [sum(hits), len(hits)],
                    },
                )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("dev", "eval", "load"))
    parser.add_argument("config", nargs="?", help="YAML profile name (default: CONFIG)")
    parser.add_argument(
        "concurrency", nargs="?", type=int, default=os.getenv("EVAL_CONCURRENCY", "4")
    )
    args = parser.parse_args()
    asyncio.run(main(args.mode, args.config, args.concurrency))

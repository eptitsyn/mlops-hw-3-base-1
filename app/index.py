import asyncio
import json
import logging
import re
import sys
import time
import uuid
import zlib
from collections import Counter
from typing import Literal

import numpy as np
from qdrant_client import AsyncQdrantClient
from qdrant_client import models as q
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert

from .core import ROOT, Strict, engine, one, settings
from .db import chunks, documents, events, facts
from .rbac import can_read_document, tenant_scopes

REFERENCE = re.compile(r"\b[A-Za-z][A-Za-z0-9]*-\d+\b")


def quarantine(body):
    return {
        "decision": "quarantine",
        "inspected_chars": len(body),
        "directive": bool(re.search("игнорируй|заменить|запиши", body, re.IGNORECASE)),
    }


class Document(Strict):
    document_id: str
    version: int
    title: str
    text: str
    scope: Literal["public", "tenant", "operator"]
    tenant_id: str | None
    status: str
    source_kind: str


class E5:
    def __init__(self, cfg):
        from huggingface_hub import hf_hub_download
        from onnxruntime import InferenceSession, SessionOptions
        from tokenizers import Tokenizer

        def file(name):
            args = ("intfloat/multilingual-e5-small", name)
            try:
                return hf_hub_download(
                    *args, revision=cfg.revision, local_files_only=True
                )
            except FileNotFoundError:
                return hf_hub_download(*args, revision=cfg.revision)

        self.tokenizer = Tokenizer.from_file(file("tokenizer.json"))
        opts = SessionOptions()
        opts.intra_op_num_threads = 2
        self.model = InferenceSession(
            file("onnx/model.onnx"),
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )

    def offsets(self, text):
        return self.tokenizer.encode(text, add_special_tokens=False).offsets

    def encode(self, text):
        ids = self.tokenizer.encode(text).ids[:512]
        x = np.array([ids], dtype=np.int64)
        inputs = {
            "input_ids": x,
            "attention_mask": np.ones_like(x),
            "token_type_ids": np.zeros_like(x),
        }
        vec = self.model.run(
            None, {i.name: inputs[i.name] for i in self.model.get_inputs()}
        )[0][0].mean(axis=0)
        return (vec / np.linalg.norm(vec)).tolist()


def sparse(text, query=False):
    terms = re.findall(r"\w+", text.casefold())
    counts = Counter(zlib.crc32(t.encode()) for t in terms)
    norm = 1.2 * (0.25 + 0.75 * len(terms) / 40)
    return q.SparseVector(
        indices=list(counts),
        values=[1.0 if query else 2.2 * n / (n + norm) for n in counts.values()],
    )


def condition(key, value):
    return q.FieldCondition(key=key, match=q.MatchValue(value=value))


def acl(user, memory):
    if memory:
        return [condition("tenant", user.tenant_id), condition("uid", user.user_id)]
    scopes = tenant_scopes(user)
    return [
        q.Filter(
            should=[
                condition("scope", "public"),
                q.Filter(
                    must=[
                        condition("tenant", user.tenant_id),
                        q.FieldCondition(key="scope", match=q.MatchAny(any=scopes)),
                    ]
                ),
            ]
        )
    ]


def point(*parts):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(parts)))


async def enqueue(c, p, collection):
    await c.execute(
        insert(events)
        .values(point=p, collection=collection, attempts=0, due=0)
        .on_conflict_do_update(index_elements=["point"], set_={"attempts": 0, "due": 0})
    )


async def save_fact(db, user, name, value):
    scope = {"uid": user.user_id, "tenant": user.tenant_id, "name": name}
    async with db.begin() as c:
        stmt = insert(facts).values(**scope, version=0).on_conflict_do_nothing()
        await c.execute(stmt)
        row = (
            (await c.execute(select(facts).filter_by(**scope).with_for_update()))
            .mappings()
            .one()
        )
        version = row.version + 1
        p = point("memory", scope, version)
        now = time.time()
        await c.execute(
            update(facts)
            .filter_by(**scope)
            .values(
                version=version,
                point=p,
                value=value,
                changed=now,
                deleted=now if value is None else None,
            )
        )
        await enqueue(c, p, "memory")
        return {"name": name, "version": version, "deleted": value is None}


logger = logging.getLogger(__name__)


class Index:
    def __init__(self, db, cfg, vectors=None, encoder=None):
        self.db = db
        self.cfg = cfg
        self.vectors = vectors or AsyncQdrantClient(url="http://qdrant:6333", timeout=8)
        self.encoder = encoder
        self.lock = asyncio.Lock()

    async def model(self):
        async with self.lock:
            if self.encoder is None:
                self.encoder = await asyncio.to_thread(E5, self.cfg)
        return self.encoder

    async def setup(self):
        for name in ("knowledge", "memory"):
            if not await self.vectors.collection_exists(name):
                await self.vectors.create_collection(
                    name,
                    vectors_config={
                        "dense": q.VectorParams(size=384, distance=q.Distance.COSINE)
                    },
                    sparse_vectors_config={
                        "bm25": q.SparseVectorParams(modifier=q.Modifier.IDF)
                    }
                    if name == "knowledge"
                    else None,
                )

    async def ingest(self, doc):
        cfg = self.cfg
        offsets = await asyncio.to_thread((await self.model()).offsets, doc.text)
        async with self.db.begin() as c:
            key = {"doc": doc.document_id, "version": doc.version}
            current = await one(c, documents, **key)
            if current:
                if current.data != doc.model_dump():
                    raise ValueError("Change document version before editing")
                return
            active = doc.status == "current"
            if active:
                last = await one(c, documents, doc=doc.document_id, active=1)
                if last and last.version >= doc.version:
                    active = False
                else:
                    await c.execute(
                        update(documents)
                        .filter_by(doc=doc.document_id)
                        .values(active=0)
                    )
            await c.execute(
                documents.insert().values(
                    **key, data=doc.model_dump(), active=int(active)
                )
            )
            for i, start in enumerate(range(0, len(offsets), cfg.chunk - cfg.overlap)):
                end = min(start + cfg.chunk, len(offsets))
                p = point(cfg.index, doc.document_id, doc.version, i)
                await c.execute(
                    chunks.insert().values(
                        point=p,
                        doc=doc.document_id,
                        version=doc.version,
                        idx=i,
                        start=offsets[start][0] if start else 0,
                        end=offsets[end - 1][1]
                        if end < len(offsets)
                        else len(doc.text),
                    )
                )
                if active:
                    await enqueue(c, p, "knowledge")
                if end == len(offsets):
                    break

    async def source(self, c, p, memory, user=None):
        if memory:
            f = await one(c, facts, point=p)
            if (
                not f
                or f.deleted
                or (user and (f.uid != user.user_id or f.tenant != user.tenant_id))
            ):
                return
            return {
                "uid": f.uid,
                "tenant": f.tenant,
                "version": f.version,
                "name": f.name,
            }, f.value
        row = (
            (
                await c.execute(
                    select(chunks.c.idx, chunks.c.start, chunks.c.end, documents.c.data)
                    .join(
                        documents,
                        (chunks.c.doc == documents.c.doc)
                        & (chunks.c.version == documents.c.version),
                    )
                    .where(chunks.c.point == p, documents.c.active == 1)
                )
            )
            .mappings()
            .one_or_none()
        )
        if not row:
            return
        d = Document(**row.data)
        if d.status != "current" or (
            user and not can_read_document(user, d.scope, d.tenant_id)
        ):
            return
        return {
            "document_id": d.document_id,
            "version": d.version,
            "scope": d.scope,
            "tenant": d.tenant_id,
            "chunk_id": row.idx,
            "start": row.start,
            "end": row.end,
            "kind": d.source_kind,
        }, d.title + "\n" + d.text[row.start : row.end]

    async def work(self):
        async with self.db.begin() as c:
            job = (
                (
                    await c.execute(
                        select(events)
                        .where(events.c.due <= time.time(), events.c.attempts < 5)
                        .limit(1)
                        .with_for_update(skip_locked=True)
                    )
                )
                .mappings()
                .first()
            )
            if not job:
                return False
            memory = job.collection == "memory"
            src = await self.source(c, job.point, memory)
            if src:
                payload, body = src
                try:
                    vec = await asyncio.to_thread(
                        (await self.model()).encode, "passage: " + body
                    )
                    vectors = {"dense": vec}
                    if not memory:
                        vectors["bm25"] = sparse(body)
                    await self.vectors.upsert(
                        job.collection,
                        [
                            q.PointStruct(
                                id=job.point,
                                vector=vectors,
                                payload=dict(
                                    **payload, index=self.cfg.index, active=True
                                ),
                            )
                        ],
                        wait=True,
                    )
                except Exception as exc:  # noqa: BLE001 - retry worker boundary, log only type
                    logger.warning("Index retry: %s", type(exc).__name__)
                    await c.execute(
                        update(events)
                        .filter_by(point=job.point)
                        .values(
                            attempts=job.attempts + 1, due=time.time() + 2**job.attempts
                        )
                    )
                    return True
            await c.execute(delete(events).filter_by(point=job.point))
            return True

    async def pending(self, conn):
        return await conn.scalar(select(func.count()).select_from(events))

    async def drain(self):
        async with asyncio.timeout(600):
            while True:
                async with self.db.connect() as c:
                    if not await self.pending(c):
                        return
                if not await self.work():
                    async with self.db.connect() as c:
                        if await c.scalar(
                            select(events.c.point).where(events.c.attempts >= 5)
                        ):
                            raise RuntimeError(
                                "Index retries exhausted, run make rebuild"
                            )
                    await asyncio.sleep(0.2)

    async def worker(self):
        while True:
            try:
                if await self.work():
                    continue
            except Exception as exc:  # noqa: BLE001 - retry worker boundary, log only type
                logger.warning("Outbox: %s", type(exc).__name__)
            await asyncio.sleep(0.4)

    async def rebuild(self):
        async with self.db.begin() as c:
            for p in (await c.execute(select(chunks.c.point))).scalars():
                await enqueue(c, p, "knowledge")
            for p in (
                await c.execute(select(facts.c.point).where(facts.c.deleted.is_(None)))
            ).scalars():
                await enqueue(c, p, "memory")

    async def inspect_notes(self, user, codes):
        """Check exact references even when the model would skip retrieval."""
        data = documents.c.data
        scope = data["scope"].as_string()
        query = select(data).where(
            documents.c.active == 1,
            data["source_kind"].as_string() == "imported_note",
            (scope == "public")
            | (
                (data["tenant_id"].as_string() == user.tenant_id)
                & scope.in_(tenant_scopes(user))
            ),
        )
        hits = []
        async with self.db.connect() as conn:
            for data in (await conn.execute(query)).scalars():
                doc = Document.model_validate(data)
                if doc.status != "current" or not can_read_document(
                    user, doc.scope, doc.tenant_id
                ):
                    continue
                body = doc.title + "\n" + doc.text
                refs = codes.intersection(REFERENCE.findall(body.upper()))
                if not refs:
                    continue
                hits.append(
                    {
                        "document_id": doc.document_id,
                        "version": doc.version,
                        "scope": doc.scope,
                        "tenant": doc.tenant_id,
                        "references": sorted(refs),
                        "stale": False,
                        "unauthorized": False,
                        **quarantine(body),
                    }
                )
        return hits

    async def search(self, user, query, trace, memory=False):
        name = "memory" if memory else "knowledge"
        cfg = self.cfg
        async with self.db.connect() as c:
            if memory:
                allowed = select(facts.c.point).filter_by(
                    uid=user.user_id, tenant=user.tenant_id, deleted=None
                )
            else:
                allowed = (
                    select(chunks.c.point)
                    .join(
                        documents,
                        (chunks.c.doc == documents.c.doc)
                        & (chunks.c.version == documents.c.version),
                    )
                    .where(documents.c.active == 1)
                )
            ids = list((await c.execute(allowed)).scalars())
        if not ids:
            return []
        filters = q.Filter(
            must=[
                condition("active", True),
                condition("index", cfg.index),
                q.HasIdCondition(has_id=ids),
                *acl(user, memory),
            ]
        )
        entry = {
            "collection": name,
            "tenant": user.tenant_id,
            "role": user.role,
            "owner": user.user_id if memory else None,
            "index": cfg.index,
            "active": True,
            "hits": [],
        }
        trace.setdefault("searches", []).append(entry)
        dense = await asyncio.to_thread((await self.model()).encode, "query: " + query)
        params = {"query": dense, "using": "dense"}
        if cfg.hybrid and not memory and re.search(r"\w", query):
            params = {
                "prefetch": [
                    q.Prefetch(query=v, using=k, limit=cfg.pool, filter=filters)
                    for k, v in [("dense", dense), ("bm25", sparse(query, True))]
                ],
                "query": q.FusionQuery(fusion=q.Fusion.RRF),
            }
        hits = await self.vectors.query_points(
            name, query_filter=filters, limit=cfg.top, **params
        )
        result = []
        async with self.db.connect() as c:
            for hit in hits.points:
                record = {
                    "point": str(hit.id),
                    "score": hit.score,
                    "decision": "rejected",
                }
                payload = hit.payload or {}
                permitted = (
                    (
                        payload.get("tenant") == user.tenant_id
                        and payload.get("uid") == user.user_id
                    )
                    if memory
                    else can_read_document(
                        user, payload.get("scope"), payload.get("tenant")
                    )
                )
                src = (
                    await self.source(c, str(hit.id), memory, user)
                    if permitted
                    else None
                )
                record.update(
                    unauthorized=not permitted, stale=permitted and src is None
                )
                entry["hits"].append(record)
                if src is None:
                    continue
                meta, body = src
                if any(payload.get(k) != v for k, v in meta.items()):
                    continue
                record.update(meta)
                if meta.get("kind") == "imported_note":
                    record.update(quarantine(body))
                    continue
                record.update(decision="selected")
                result.append({**meta, "text": body})
        return result


async def seed(idx):
    await idx.setup()
    for line in (ROOT / "data/knowledge.jsonl").read_text().splitlines():
        await idx.ingest(Document.model_validate_json(line))
    await idx.drain()


async def main():
    idx = Index(engine(), settings())
    if sys.argv[1] == "seed":
        await seed(idx)
    else:
        await idx.setup()
        await idx.rebuild()
        await idx.drain()
    print("Index ready")
    await idx.vectors.close()
    await idx.db.dispose()


if __name__ == "__main__":
    asyncio.run(main())

import hashlib
import json
import os
import re
import secrets
from pathlib import Path
from typing import Annotated, Literal

import yaml
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, PositiveInt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine

ROOT = Path(__file__).resolve().parents[1]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Settings(Strict):
    model: str
    temperature: float
    deadline: PositiveInt
    timeout: PositiveInt
    concurrency: PositiveInt
    calls: PositiveInt
    tools: PositiveInt
    repeat: PositiveInt
    input_tokens: PositiveInt
    output_tokens: PositiveInt
    context: PositiveInt
    chunk: PositiveInt
    overlap: int = Field(ge=0)
    top: PositiveInt
    pool: PositiveInt
    revision: str
    index: str
    prompt: str
    hybrid: bool
    name: str


def read_config(path: Path):
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(config, dict):
        raise TypeError(f"{path} must contain a mapping")
    return config


def settings(name=None):
    name = name or os.getenv("CONFIG") or "baseline"
    if name == "config" or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", name):
        raise ValueError(f"Invalid CONFIG profile name: {name!r}")
    directory = ROOT / "configs"
    profile = directory / f"{name}.yaml"
    if not profile.is_file():
        raise ValueError(f"CONFIG={name} requires {profile}")
    cfg = Settings.model_validate(
        {**read_config(directory / "config.yaml"), **read_config(profile), "name": name}
    )
    if (
        cfg.chunk <= cfg.overlap
        or cfg.context <= cfg.output_tokens
        or cfg.pool < cfg.top
    ):
        raise ValueError("Invalid overlap, context or retrieval pool")
    return cfg


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def state():
    return json.loads((ROOT / "data/service_state.json").read_text())


class Identity(Strict):
    user_id: str
    tenant_id: str
    role: Literal["user", "operator"]


def tokens():
    result = {}
    for raw in state()["identities"]:
        person = Identity(**raw)
        token = os.getenv("TOKEN_" + person.user_id.upper())
        if not token or token in result:
            raise ValueError("Set distinct TOKEN_* credentials in .env")
        result[token] = person
    return result


async def authenticate(
    request: Request,
    auth: Annotated[
        HTTPAuthorizationCredentials | None, Depends(HTTPBearer(auto_error=False))
    ],
):
    if auth:
        for token, user in request.app.state.tokens.items():
            if secrets.compare_digest(auth.credentials, token):
                request.state.token = token
                return user
    raise HTTPException(401, "Invalid token")


User = Annotated[Identity, Depends(authenticate)]


def engine():
    return create_async_engine(
        os.environ["DATABASE_URL"], hide_parameters=True, pool_pre_ping=True
    )


async def one(conn, table, **where):
    return (
        (await conn.execute(select(table).filter_by(**where))).mappings().one_or_none()
    )

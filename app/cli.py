import json
import os
import uuid

import httpx
import typer
from rich import print

from .core import tokens

cli = typer.Typer()
base = "http://127.0.0.1:8000"


def headers(user):
    token = next((k for k, v in tokens().items() if v.user_id == user), None)
    if not token:
        raise typer.BadParameter("Unknown user")
    return {"Authorization": "Bearer " + token}


@cli.command()
def health():
    status = httpx.get(base + "/health").raise_for_status().json()
    print(status)
    if status["provider_configured"]:
        try:
            r = httpx.get(
                os.environ["OPENAI_BASE_URL"].rstrip("/") + "/models",
                headers={"Authorization": "Bearer " + os.environ["OPENAI_API_KEY"]},
            )
            print("LLM /models", r.status_code)
        except httpx.HTTPError:
            print("LLM unavailable")
    else:
        print("Scripted model")
    if not status["ready"]:
        raise typer.Exit(1)


@cli.command()
def chat(text: str, user: str = "alice", conversation: str = "demo", key: str = ""):
    with httpx.stream(
        "POST",
        base + "/v1/chat",
        headers=headers(user),
        json={
            "text": text,
            "conversation": conversation,
            "idempotency_key": key or uuid.uuid4().hex,
        },
        timeout=90,
    ) as r:
        r.raise_for_status()
        for line in r.iter_lines():
            if line.startswith("event: "):
                kind = line[7:]
            if line.startswith("data: "):
                value = json.loads(line[6:])
                if kind == "text":
                    typer.echo(value, nl=False)
                else:
                    typer.echo(f"\n{kind} {value}")


@cli.command()
def confirm(pid: str, version: int, digest: str, user: str = "alice"):
    print(
        httpx.post(
            base + f"/v1/proposals/{pid}/confirm",
            json={"version": version, "digest": digest},
            headers=headers(user),
            timeout=65,
        )
        .raise_for_status()
        .json()
    )


@cli.command()
def remember(name: str, value: str, user: str = "alice"):
    print(
        httpx.put(
            base + "/v1/memory/" + name, json={"value": value}, headers=headers(user)
        )
        .raise_for_status()
        .json()
    )


@cli.command()
def forget(name: str, user: str = "alice"):
    print(
        httpx.delete(base + "/v1/memory/" + name, headers=headers(user))
        .raise_for_status()
        .json()
    )


if __name__ == "__main__":
    cli()

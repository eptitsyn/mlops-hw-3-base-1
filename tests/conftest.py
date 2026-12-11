import httpx
import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from app import domain
from app.db import metadata


@pytest.fixture
async def stack(tmp_path, monkeypatch):
    for name in ("alice", "anton", "boris", "olga"):
        monkeypatch.setenv("TOKEN_" + name.upper(), "test-" + name)
    monkeypatch.setenv("WRITE_SECRET", "test-write")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    db = create_async_engine("sqlite+aiosqlite:///" + str(tmp_path / "test.db"))
    async with db.begin() as c:
        await c.run_sync(metadata.create_all)
    await domain.seed(db)
    await domain.seed(db)
    yield db, httpx.ASGITransport(app=domain.create(db))
    await db.dispose()

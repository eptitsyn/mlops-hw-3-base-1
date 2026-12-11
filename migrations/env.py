import asyncio

from alembic import context

from app.core import engine


def migrate(conn):
    context.configure(connection=conn)
    with context.begin_transaction():
        context.run_migrations()


async def main():
    db = engine()
    async with db.connect() as conn:
        await conn.run_sync(migrate)
    await db.dispose()


asyncio.run(main())

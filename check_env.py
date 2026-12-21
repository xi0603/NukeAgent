import asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from pymilvus import connections, utility

from backend.config import get_settings


async def check_postgres():
    settings = get_settings()
    engine = create_async_engine(settings.database_url)
    async with engine.connect() as conn:
        r = await conn.execute(text("SELECT 1"))
        print("✅ PostgreSQL 连通：", r.scalar())
    await engine.dispose()


def check_milvus():
    settings = get_settings()
    connections.connect(alias="default", host=settings.milvus_host, port=str(settings.milvus_port))
    print("✅ Milvus 连通，已有集合：", utility.list_collections())


async def main():
    await check_postgres()
    check_milvus()


if __name__ == "__main__":
    asyncio.run(main())

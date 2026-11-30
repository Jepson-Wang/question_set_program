import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.dao.memory_mapper import MemoryMapper
from backend.model import Base
from backend.model.memory import MemoryDigest, MemoryRecord  # noqa: F401  建表需要先导入模型


@pytest_asyncio.fixture
async def sqlite_mapper(tmp_path):
    """真实的 MemoryMapper，跑在临时 SQLite 文件库上：短期记忆的数据源换成它，测的是真 SQL"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'memory.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield MemoryMapper(async_sessionmaker(engine, expire_on_commit=False))
    await engine.dispose()

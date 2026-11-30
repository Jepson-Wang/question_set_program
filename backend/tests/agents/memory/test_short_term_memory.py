"""
短期记忆：直接读写 MySQL（这里是 SQLite）。只有旧版数据迁移用到 Redis（db 15）。
"""
import json
import logging

import pytest

from backend.agents.memory.short_term_memory import MAX_READ_LIMIT, MemoryUnit, ShortTermMemory

USER, SESSION = 1, 1


@pytest.fixture
def stm(sqlite_mapper):
    return ShortTermMemory(memory_mapper=sqlite_mapper)


@pytest.fixture
def stm_redis(stm, redis_test_client, monkeypatch):
    """迁移测试用：旧版数据在 Redis 里"""
    monkeypatch.setattr(stm, "_client", redis_test_client)
    return stm


async def _talk(stm, n: int, start: int = 0) -> None:
    for i in range(start, start + n):
        assert await stm.add_memory(USER, SESSION, MemoryUnit(f"问题{i}", f"回答{i}")) is True


def _questions(memories) -> list[str]:
    return [m["memory"]["user_memory"] for m in memories]


# ---------------- 读写 ----------------

async def test_every_turn_is_persisted(stm, sqlite_mapper):
    """旧实现只有挤出窗口的才落库；现在每一轮都在库里，不会随 Redis TTL 消失"""
    await _talk(stm, 5)
    rows = await sqlite_mapper.list_records(USER, SESSION, limit=100)
    assert [r["user_text"] for r in rows] == [f"问题{i}" for i in range(5)]


async def test_latest_memories_newest_first(stm):
    await _talk(stm, 5)
    assert _questions(await stm.get_latest_memories(USER, SESSION, limit=3)) == ["问题4", "问题3", "问题2"]


async def test_read_shape_matches_memory_unit(stm):
    """读出来的和 MemoryUnit 同一个形状，调用方沿用原来的读法"""
    await _talk(stm, 1)
    [got] = await stm.get_latest_memories(USER, SESSION)
    assert got["memory"] == {"user_memory": "问题0", "model_memory": "回答0"}
    assert got["timestamp"]


async def test_read_limit_has_upper_bound(stm):
    await _talk(stm, MAX_READ_LIMIT + 2)
    assert len(await stm.get_latest_memories(USER, SESSION, limit=1000)) == MAX_READ_LIMIT


async def test_get_since_returns_records_after_id(stm, sqlite_mapper):
    """缓冲区 = 要点 covered_until_id 之后的原文"""
    await _talk(stm, 6)
    covered = (await sqlite_mapper.list_records(USER, SESSION, limit=100))[2]["id"]   # 要点覆盖到问题2
    got = await stm.get_since(USER, SESSION, after_id=covered, limit=8)
    assert _questions(got) == ["问题5", "问题4", "问题3"]


async def test_get_since_keeps_newest_when_over_limit(stm):
    await _talk(stm, 6)
    assert _questions(await stm.get_since(USER, SESSION, after_id=0, limit=2)) == ["问题5", "问题4"]


async def test_db_write_failure_returns_false(stm, sqlite_mapper, monkeypatch):
    """回答已经发给用户了，记忆写不进去不能让请求报错"""
    async def boom(*args, **kwargs):
        raise RuntimeError("MySQL 挂了")
    monkeypatch.setattr(sqlite_mapper, "add_record", boom)
    assert await stm.add_memory(USER, SESSION, MemoryUnit("问题", "回答")) is False


async def test_db_read_failure_returns_empty(stm, sqlite_mapper, monkeypatch):
    async def boom(*args, **kwargs):
        raise RuntimeError("MySQL 挂了")
    monkeypatch.setattr(sqlite_mapper, "list_records", boom)
    assert await stm.get_latest_memories(USER, SESSION) == []


async def test_new_session_is_empty(stm):
    assert await stm.get_latest_memories(USER, 999) == []


async def test_sessions_are_isolated(stm):
    await stm.add_memory(USER, 1, MemoryUnit("会话1", ""))
    await stm.add_memory(USER, 2, MemoryUnit("会话2", ""))
    assert _questions(await stm.get_latest_memories(USER, 1)) == ["会话1"]
    assert _questions(await stm.get_latest_memories(USER, 2)) == ["会话2"]


# ---------------- 旧版数据迁移 ----------------

def _legacy(i: int, ts: str = "2026-11-01T10:00:00") -> str:
    return json.dumps(MemoryUnit(f"旧{i}", f"旧答{i}") | {"timestamp": ts}, ensure_ascii=False)


async def test_migrate_moves_window_and_pending_in_time_order(stm_redis, sqlite_mapper, redis_test_client):
    # 旧版两个 LIST 都是 index 0 最新；pending 里是更早被挤出窗口的
    await redis_test_client.rpush(ShortTermMemory.legacy_pending_key(USER, SESSION), _legacy(1), _legacy(0))
    await redis_test_client.rpush(ShortTermMemory.legacy_key(USER, SESSION), _legacy(3), _legacy(2))

    assert await stm_redis.migrate_legacy() == {(USER, SESSION): 4}

    rows = await sqlite_mapper.list_records(USER, SESSION, limit=10)
    assert [r["user_text"] for r in rows] == ["旧0", "旧1", "旧2", "旧3"], "id 按对话时间递增"
    assert rows[0]["created_at"].isoformat() == "2026-11-01T10:00:00", "保留原始时间，不是迁移时间"
    assert await redis_test_client.exists(
        ShortTermMemory.legacy_key(USER, SESSION), ShortTermMemory.legacy_pending_key(USER, SESSION)
    ) == 0


async def test_migrate_is_idempotent(stm_redis, sqlite_mapper, redis_test_client):
    """删旧 key 失败时下次启动会再迁一遍：同一条不能写成两行"""
    raw = _legacy(0)
    await redis_test_client.rpush(ShortTermMemory.legacy_key(USER, SESSION), raw)
    await stm_redis.migrate_legacy()
    await redis_test_client.rpush(ShortTermMemory.legacy_key(USER, SESSION), raw)

    assert await stm_redis.migrate_legacy() == {}
    assert len(await sqlite_mapper.list_records(USER, SESSION, limit=10)) == 1


async def test_migrate_leaves_other_keys_alone(stm_redis, redis_test_client):
    """只认 stm:{数字}:{数字} 和 stm:pending:*；候选池等其他 key 不能被当成旧数据删掉"""
    await redis_test_client.hset("profile:candidates:1", "preferences.题目风格", "{}")
    await redis_test_client.set("stm:something", "x")

    assert await stm_redis.migrate_legacy() == {}
    assert await redis_test_client.exists("profile:candidates:1", "stm:something") == 2


async def test_migrate_drops_unparseable_and_keeps_going(stm_redis, redis_test_client, caplog):
    await redis_test_client.rpush(ShortTermMemory.legacy_key(USER, SESSION), _legacy(0), "{不是json")
    with caplog.at_level(logging.ERROR):
        assert await stm_redis.migrate_legacy() == {(USER, SESSION): 1}
    assert "无法反序列化" in caplog.text
    assert await redis_test_client.exists(ShortTermMemory.legacy_key(USER, SESSION)) == 0


async def test_migrate_keeps_legacy_key_when_db_fails(stm_redis, sqlite_mapper, redis_test_client, monkeypatch):
    await redis_test_client.rpush(ShortTermMemory.legacy_key(USER, SESSION), _legacy(0))

    async def boom(*args, **kwargs):
        raise RuntimeError("MySQL 挂了")
    monkeypatch.setattr(sqlite_mapper, "add_record", boom)

    assert await stm_redis.migrate_legacy() == {}
    assert await redis_test_client.exists(ShortTermMemory.legacy_key(USER, SESSION)) == 1, "下次启动再试"

"""
短期记忆：MySQL（这里是 SQLite）为数据源，Redis db 15 为窗口缓存。
"""
import json
import logging

import pytest
from redis.exceptions import RedisError

from backend.agents.memory.short_term_memory import MemoryUnit, ShortTermMemory

USER, SESSION = 1, 1
WINDOW = 3


@pytest.fixture
def stm(redis_test_client, sqlite_mapper, monkeypatch):
    memory = ShortTermMemory(max_memory_size=WINDOW, memory_mapper=sqlite_mapper)
    monkeypatch.setattr(memory, "_client", redis_test_client)
    return memory


async def _talk(stm, n: int, start: int = 0) -> None:
    for i in range(start, start + n):
        assert await stm.add_memory(USER, SESSION, MemoryUnit(f"问题{i}", f"回答{i}")) is True


def _questions(memories) -> list[str]:
    return [m["memory"]["user_memory"] for m in memories]


async def _cached(redis_test_client) -> list[str]:
    raw = await redis_test_client.lrange(ShortTermMemory.key(USER, SESSION), 0, -1)
    return [json.loads(r)["memory"]["user_memory"] for r in raw]


# ---------------- 写路径 ----------------

async def test_every_turn_is_persisted_not_only_evicted_ones(stm, sqlite_mapper):
    """旧实现只有挤出窗口的才落库；现在每一轮都在库里，窗口里的那几轮不会随 TTL 消失"""
    await _talk(stm, WINDOW + 2)
    rows = await sqlite_mapper.list_records(USER, SESSION, limit=100)
    assert [r["user_text"] for r in rows] == [f"问题{i}" for i in range(WINDOW + 2)]


async def test_write_to_cold_cache_does_not_create_partial_window(stm, redis_test_client):
    """key 不存在时直接 LPUSH，缓存里只有 1 条而库里有很多，读的人会以为命中了完整窗口"""
    await _talk(stm, 2)
    await redis_test_client.delete(ShortTermMemory.key(USER, SESSION))   # 模拟 TTL 到期

    await _talk(stm, 1, start=2)
    assert await redis_test_client.exists(ShortTermMemory.key(USER, SESSION)) == 0


async def test_warm_cache_is_appended_and_trimmed(stm, redis_test_client):
    await _talk(stm, 1)
    await stm.get_latest_memories(USER, SESSION)        # 回填，缓存变热
    await _talk(stm, WINDOW + 1, start=1)

    assert await _cached(redis_test_client) == [f"问题{i}" for i in range(WINDOW + 1, 0, -1)][:WINDOW]


async def test_db_failure_leaves_cache_untouched(stm, sqlite_mapper, redis_test_client, monkeypatch):
    """缓存里不能出现库里没有的数据"""
    await _talk(stm, 1)
    await stm.get_latest_memories(USER, SESSION)

    async def boom(*args, **kwargs):
        raise RuntimeError("MySQL 挂了")
    monkeypatch.setattr(sqlite_mapper, "add_record", boom)

    assert await stm.add_memory(USER, SESSION, MemoryUnit("问题X", "回答X")) is False
    assert await _cached(redis_test_client) == ["问题0"]


async def test_cache_failure_after_db_write_invalidates_key(stm, redis_test_client, monkeypatch):
    """库写成功、缓存没追加上：删掉缓存让下次回源，而不是一直读一个缺了最新一轮的窗口"""
    await _talk(stm, 1)
    await stm.get_latest_memories(USER, SESSION)

    class BrokenScript:
        async def __call__(self, *args, **kwargs):
            raise RedisError("连接断了")
    monkeypatch.setattr(stm, "_append", lambda: BrokenScript())

    assert await stm.add_memory(USER, SESSION, MemoryUnit("问题1", "回答1")) is True
    assert await redis_test_client.exists(ShortTermMemory.key(USER, SESSION)) == 0
    assert _questions(await stm.get_latest_memories(USER, SESSION)) == ["问题1", "问题0"]


# ---------------- 读路径 ----------------

async def test_cache_miss_reads_through_and_refills(stm, redis_test_client):
    await _talk(stm, WINDOW + 2)
    key = ShortTermMemory.key(USER, SESSION)
    assert await redis_test_client.exists(key) == 0   # 一直没人读过，缓存是冷的

    got = await stm.get_latest_memories(USER, SESSION, limit=2)
    assert _questions(got) == [f"问题{WINDOW + 1}", f"问题{WINDOW}"], "从新到旧"

    assert await redis_test_client.llen(key) == WINDOW, "回填的是整个窗口，不是这次要的 2 条"
    assert 0 < await redis_test_client.ttl(key) <= stm.ttl


async def test_hit_does_not_touch_db(stm, sqlite_mapper, monkeypatch):
    await _talk(stm, 2)
    await stm.get_latest_memories(USER, SESSION)

    async def boom(*args, **kwargs):
        raise AssertionError("命中缓存时不该查库")
    monkeypatch.setattr(sqlite_mapper, "list_records", boom)

    assert _questions(await stm.get_latest_memories(USER, SESSION)) == ["问题1", "问题0"]


async def test_refill_shape_matches_written_shape(stm):
    """回填进缓存的条目和 MemoryUnit 同一个形状，调用方不用区分来源"""
    await _talk(stm, 1)
    [from_db] = await stm.get_latest_memories(USER, SESSION)
    assert from_db["memory"] == {"user_memory": "问题0", "model_memory": "回答0"}
    assert from_db["timestamp"]


async def test_redis_down_falls_back_to_db(stm, redis_test_client, monkeypatch):
    await _talk(stm, 2)

    async def down(*args, **kwargs):
        raise RedisError("Redis 挂了")
    monkeypatch.setattr(redis_test_client, "lrange", down)

    assert _questions(await stm.get_latest_memories(USER, SESSION)) == ["问题1", "问题0"]


async def test_fill_does_not_overwrite_existing_window(stm, redis_test_client):
    """两个读者同时未命中：后到的回填不能把先到的覆盖掉"""
    key = ShortTermMemory.key(USER, SESSION)
    await redis_test_client.rpush(key, json.dumps({"memory": {"user_memory": "已在缓存"}}))
    assert await stm._fill()(keys=[key], args=[stm.ttl, "x", "y"]) == 0
    assert await redis_test_client.llen(key) == 1


async def test_default_limit_is_one_window(stm):
    await _talk(stm, WINDOW + 2)
    assert len(await stm.get_latest_memories(USER, SESSION)) == WINDOW


async def test_reading_beyond_window_goes_to_db_without_touching_cache(stm, redis_test_client):
    """query_memory_tool 查更早的历史：缓存里没有，直接查库；缓存仍然只放一个窗口"""
    await _talk(stm, WINDOW + 2)
    await stm.get_latest_memories(USER, SESSION)                  # 缓存变热
    before = await _cached(redis_test_client)

    got = await stm.get_latest_memories(USER, SESSION, limit=WINDOW + 2)
    assert _questions(got) == [f"问题{i}" for i in range(WINDOW + 1, -1, -1)]
    assert await _cached(redis_test_client) == before


async def test_read_limit_has_upper_bound(stm):
    from backend.agents.memory.short_term_memory import MAX_READ_LIMIT
    await _talk(stm, MAX_READ_LIMIT + 2)
    assert len(await stm.get_latest_memories(USER, SESSION, limit=1000)) == MAX_READ_LIMIT


def test_every_production_instance_shares_one_window():
    """两个实例共用一个 Redis key：窗口大小不一致时，一边回填的会被另一边截断"""
    from backend.agents.memory.short_term_memory import CACHE_WINDOW
    from backend.api.user_api import agent_api
    assert CACHE_WINDOW == 3
    assert agent_api.short_term_memory.max_memory_size == CACHE_WINDOW
    assert ShortTermMemory().max_memory_size == CACHE_WINDOW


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


async def test_migrate_moves_window_and_pending_in_time_order(stm, sqlite_mapper, redis_test_client):
    # 旧版两个 LIST 都是 index 0 最新；pending 里是更早被挤出窗口的
    await redis_test_client.rpush(ShortTermMemory.legacy_pending_key(USER, SESSION), _legacy(1), _legacy(0))
    await redis_test_client.rpush(ShortTermMemory.legacy_key(USER, SESSION), _legacy(3), _legacy(2))

    assert await stm.migrate_legacy() == {(USER, SESSION): 4}

    rows = await sqlite_mapper.list_records(USER, SESSION, limit=10)
    assert [r["user_text"] for r in rows] == ["旧0", "旧1", "旧2", "旧3"], "id 按对话时间递增"
    assert rows[0]["created_at"].isoformat() == "2026-11-01T10:00:00", "保留原始时间，不是迁移时间"
    assert await redis_test_client.exists(
        ShortTermMemory.legacy_key(USER, SESSION), ShortTermMemory.legacy_pending_key(USER, SESSION)
    ) == 0


async def test_migrate_is_idempotent(stm, sqlite_mapper, redis_test_client):
    """删旧 key 失败时下次启动会再迁一遍：同一条不能写成两行"""
    raw = _legacy(0)
    await redis_test_client.rpush(ShortTermMemory.legacy_key(USER, SESSION), raw)
    await stm.migrate_legacy()
    await redis_test_client.rpush(ShortTermMemory.legacy_key(USER, SESSION), raw)

    assert await stm.migrate_legacy() == {}
    assert len(await sqlite_mapper.list_records(USER, SESSION, limit=10)) == 1


async def test_migrate_ignores_new_cache_keys(stm, redis_test_client):
    """stm:[0-9]* 只匹配旧窗口，新缓存 stm:v2:* 不能被当成旧数据迁走、删掉"""
    await _talk(stm, 1)
    await stm.get_latest_memories(USER, SESSION)

    assert await stm.migrate_legacy() == {}
    assert await redis_test_client.exists(ShortTermMemory.key(USER, SESSION)) == 1


async def test_migrate_drops_unparseable_and_keeps_going(stm, sqlite_mapper, redis_test_client, caplog):
    await redis_test_client.rpush(ShortTermMemory.legacy_key(USER, SESSION), _legacy(0), "{不是json")
    with caplog.at_level(logging.ERROR):
        assert await stm.migrate_legacy() == {(USER, SESSION): 1}
    assert "无法反序列化" in caplog.text
    assert await redis_test_client.exists(ShortTermMemory.legacy_key(USER, SESSION)) == 0


async def test_migrate_keeps_legacy_key_when_db_fails(stm, sqlite_mapper, redis_test_client, monkeypatch):
    await redis_test_client.rpush(ShortTermMemory.legacy_key(USER, SESSION), _legacy(0))

    async def boom(*args, **kwargs):
        raise RuntimeError("MySQL 挂了")
    monkeypatch.setattr(sqlite_mapper, "add_record", boom)

    assert await stm.migrate_legacy() == {}
    assert await redis_test_client.exists(ShortTermMemory.legacy_key(USER, SESSION)) == 1, "下次启动再试"

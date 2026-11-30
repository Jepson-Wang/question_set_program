import asyncio
import json
import logging

import pytest

import backend.agents.memory.memory_manager as mm
from backend.agents.memory.memory_manager import DIGEST_EVERY, KEEP_RAW_TURNS, MAX_BUFFER_TURNS, MemoryManager
from backend.agents.memory.short_term_memory import MemoryUnit, ShortTermMemory

USER, SESSION = 7, 7
WINDOW = KEEP_RAW_TURNS   # 最新这几轮永远保留原文，不进摘要


@pytest.fixture
def manager(sqlite_mapper, monkeypatch):
    stm = ShortTermMemory(memory_mapper=sqlite_mapper)

    async def fake_digest(records):
        return f"摘要：共{len(records)}条"

    monkeypatch.setattr(mm, "build_session_digest", fake_digest)

    mgr = MemoryManager.__new__(MemoryManager)
    mgr.long_term_memory = None
    mgr.short_term_memory = stm
    mgr.memory_mapper = sqlite_mapper
    mgr._tasks = set()
    mgr._digesting = set()
    return mgr


async def _talk(manager, n: int, start: int = 0) -> None:
    """逐轮对话，每轮等后台摘要检查跑完——真实场景里两轮之间隔着用户打字的时间"""
    for i in range(start, start + n):
        await manager.add_memory(USER, SESSION, MemoryUnit(f"问题{i}", f"回答{i}"))
        await manager.shutdown(5)


async def _records(manager) -> list[dict]:
    return await manager.memory_mapper.list_records(USER, SESSION, limit=100)


async def test_every_turn_is_written_to_db(manager):
    await _talk(manager, 1)
    [record] = await _records(manager)
    assert (record["user_text"], record["model_text"]) == ("问题0", "回答0"), "存的是原文，不是摘要"


async def test_no_digest_until_enough_records_outside_latest_turns(manager):
    """最新几轮永远以原文进 prompt；它们之外还没攒够 DIGEST_EVERY 条时不调用大模型"""
    await _talk(manager, WINDOW + DIGEST_EVERY - 1)
    assert await manager.memory_mapper.get_digest(USER, SESSION) is None


async def test_digest_covers_only_records_outside_window(manager, monkeypatch):
    seen: list[list[dict]] = []

    async def spy(records):
        seen.append(records)
        return "摘要"
    monkeypatch.setattr(mm, "build_session_digest", spy)

    await _talk(manager, WINDOW + DIGEST_EVERY)

    [records] = seen
    assert [r["user_text"] for r in records] == [f"问题{i}" for i in range(DIGEST_EVERY)], \
        "最新几轮不该进摘要"
    digest = await manager.memory_mapper.get_digest(USER, SESSION)
    assert digest.covered_until_id == records[-1]["id"]


async def test_request_path_does_not_wait_for_digest(manager, monkeypatch):
    async def slow_digest(records):
        await asyncio.sleep(1.0)
        return "慢摘要"
    monkeypatch.setattr(mm, "build_session_digest", slow_digest)

    await _talk(manager, WINDOW + DIGEST_EVERY - 1)
    start = asyncio.get_running_loop().time()
    await manager.add_memory(USER, SESSION, MemoryUnit("触发摘要", ""))
    assert asyncio.get_running_loop().time() - start < 0.2, "摘要必须在后台跑，不能拖慢用户请求"
    await manager.shutdown(5)


async def test_digest_is_not_started_twice_for_one_session(manager, monkeypatch):
    """上一次摘要还没回来时又来一轮对话：不能再起一个大模型调用"""
    calls = 0
    release = asyncio.Event()

    async def blocking_digest(records):
        nonlocal calls
        calls += 1
        await release.wait()
        return "摘要"
    monkeypatch.setattr(mm, "build_session_digest", blocking_digest)

    await _talk(manager, WINDOW + DIGEST_EVERY - 1)
    await manager.add_memory(USER, SESSION, MemoryUnit("触发1", ""))
    await asyncio.sleep(0.2)                              # 第一次摘要已经卡在大模型那一步
    await manager.add_memory(USER, SESSION, MemoryUnit("触发2", ""))
    release.set()
    await manager.shutdown(5)

    assert calls == 1
    assert manager._digesting == set(), "跑完要把会话从「正在摘要」里移除，否则这个会话再也不会摘要"


async def test_digest_is_rebuilt_from_raw_records(manager, monkeypatch):
    """重算摘要时喂给模型的必须是原文，绝不是上一版摘要——否则信息会一轮轮失真"""
    seen: list[list[dict]] = []

    async def spy(records):
        seen.append(records)
        return f"摘要{len(seen)}"
    monkeypatch.setattr(mm, "build_session_digest", spy)

    await _talk(manager, WINDOW + DIGEST_EVERY)
    await _talk(manager, DIGEST_EVERY, start=WINDOW + DIGEST_EVERY)   # 再来一批，触发第二次重算

    assert len(seen) == 2
    assert all("user_text" in r for r in seen[1]), "第二次拿到的仍然是原文"
    assert not any("摘要1" in str(r) for r in seen[1]), "上一版摘要不能作为输入"


async def test_digest_failure_does_not_lose_records(manager, monkeypatch, caplog):
    async def boom(records):
        raise RuntimeError("摘要模型超时")
    monkeypatch.setattr(mm, "build_session_digest", boom)

    with caplog.at_level(logging.ERROR):
        await _talk(manager, WINDOW + DIGEST_EVERY)

    assert len(await _records(manager)) == WINDOW + DIGEST_EVERY, "原文已经落库，不能因为摘要失败而回滚"
    assert "会话摘要更新失败" in caplog.text


async def test_db_failure_spawns_no_digest(manager, monkeypatch):
    async def boom(*args, **kwargs):
        raise RuntimeError("MySQL 挂了")
    monkeypatch.setattr(manager.memory_mapper, "add_record", boom)

    await manager.add_memory(USER, SESSION, MemoryUnit("问题", "回答"))
    assert manager._tasks == set()


async def test_background_exception_is_logged(manager, monkeypatch, caplog):
    async def boom(*args, **kwargs):
        raise RuntimeError("意料之外的错误")
    monkeypatch.setattr(manager, "_refresh_digest", boom)

    with caplog.at_level(logging.ERROR):
        await _talk(manager, 1)
    assert "意料之外的错误" in caplog.text
    assert manager._tasks == set()
    assert manager._digesting == set()


async def test_shutdown_timeout_cancels_and_waits(manager, monkeypatch):
    async def forever(records):
        await asyncio.sleep(30)
    monkeypatch.setattr(mm, "build_session_digest", forever)

    await _talk(manager, WINDOW + DIGEST_EVERY - 1)
    await manager.add_memory(USER, SESSION, MemoryUnit("触发摘要", ""))
    [task] = manager._tasks
    await asyncio.sleep(0.2)
    await manager.shutdown(timeout=0.05)

    assert task.done() and task.cancelled()
    assert manager._tasks == set()
    assert len(await _records(manager)) == WINDOW + DIGEST_EVERY, "原文已经落库，只是摘要没来得及做"


async def test_planner_gets_short_memory_and_digest(manager):
    class FakeProfile:
        async def get_by_user_id(self, user_id):
            return "画像"
    manager.long_term_memory = FakeProfile()

    await _talk(manager, WINDOW + DIGEST_EVERY)
    await manager.add_memory(USER, SESSION, MemoryUnit("最新问题", "最新回答"))
    await manager.shutdown(5)

    data = await manager.get_memory_for_planner(USER, SESSION)
    assert data["short_memory"][0]["memory"]["user_memory"] == "最新问题"
    assert data["session_digest"] == f"摘要：共{DIGEST_EVERY}条"
    assert data["long_memory"] == "画像"


async def test_planner_digest_is_empty_for_new_session(manager):
    class FakeProfile:
        async def get_by_user_id(self, user_id):
            return None
    manager.long_term_memory = FakeProfile()
    data = await manager.get_memory_for_planner(USER, 999)
    assert data["session_digest"] == ""
    assert data["short_memory"] == []


async def test_migrate_legacy_triggers_digest(manager, redis_test_client, monkeypatch):
    """旧版窗口迁进来的记录也要能进摘要，不然它们只在库里躺着、模型永远看不到"""
    raws = [
        json.dumps(MemoryUnit(f"旧{i}", f"旧答{i}"), ensure_ascii=False)
        for i in range(WINDOW + DIGEST_EVERY)
    ]
    monkeypatch.setattr(manager.short_term_memory, "_client", redis_test_client)
    await redis_test_client.rpush(ShortTermMemory.legacy_key(USER, SESSION), *reversed(raws))

    assert await manager.migrate_legacy() == WINDOW + DIGEST_EVERY
    await manager.shutdown(5)
    digest = await manager.memory_mapper.get_digest(USER, SESSION)
    assert digest is not None and digest.summary == f"摘要：共{DIGEST_EVERY}条"


# ---------------- 摘要 + 缓冲区 ----------------

class _NoProfile:
    async def get_by_user_id(self, user_id):
        return None


async def _visible(manager) -> set[str]:
    """模型这一轮能看到的：要点覆盖到的记录 + 缓冲区里的原文"""
    data = await manager.get_memory_for_planner(USER, SESSION)
    digest = await manager.memory_mapper.get_digest(USER, SESSION)
    covered = digest.covered_until_id if digest else 0
    summarised = {r["user_text"] for r in await _records(manager) if r["id"] <= covered}
    buffered = {m["memory"]["user_memory"] for m in data["short_memory"]}
    return summarised | buffered


async def test_no_turn_falls_between_digest_and_buffer(manager):
    """
    旧做法是「要点 + 固定最近 3 轮」：要点每 5 条才重算，中间最多 4 轮两头都不在。
    现在缓冲区从要点覆盖到的地方接着取，任何时候每一轮都能被看到。
    """
    manager.long_term_memory = _NoProfile()
    for n in range(1, 3 * (KEEP_RAW_TURNS + DIGEST_EVERY)):
        await _talk(manager, 1, start=n - 1)
        assert await _visible(manager) == {f"问题{i}" for i in range(n)}, f"第 {n} 轮后有对话两头都不在"


async def test_buffer_stays_within_bounds(manager):
    manager.long_term_memory = _NoProfile()
    sizes = []
    for n in range(3 * (KEEP_RAW_TURNS + DIGEST_EVERY)):
        await _talk(manager, 1, start=n)
        sizes.append(len((await manager.get_memory_for_planner(USER, SESSION))["short_memory"]))
    assert max(sizes) <= KEEP_RAW_TURNS + DIGEST_EVERY - 1, "摘要正常时缓冲区不超过 7 轮"
    assert min(sizes[KEEP_RAW_TURNS + DIGEST_EVERY:]) == KEEP_RAW_TURNS, "重算完缩回最新几轮"


async def test_buffer_is_capped_when_digest_keeps_failing(manager, monkeypatch):
    """摘要一直失败时缓冲区不能无限变长，截取最新的 MAX_BUFFER_TURNS 轮"""
    manager.long_term_memory = _NoProfile()

    async def boom(records):
        raise RuntimeError("摘要模型挂了")
    monkeypatch.setattr(mm, "build_session_digest", boom)

    await _talk(manager, MAX_BUFFER_TURNS + 5)
    data = await manager.get_memory_for_planner(USER, SESSION)
    assert [m["memory"]["user_memory"] for m in data["short_memory"]] == \
        [f"问题{i}" for i in range(MAX_BUFFER_TURNS + 4, 4, -1)]

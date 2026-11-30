"""
短期会话记忆：直接读写 MySQL 的 memory_record，不经过 Redis。

为什么不再放 Redis：旧实现只有被挤出窗口的条目才落库，窗口里的最后几轮
从来不进 MySQL。key 一过期（24h）或 Redis 被清空，这几轮就永久丢了，
会话要点也覆盖不到它们。

为什么也不在 MySQL 前面加一层 Redis 缓存：这份数据的读写比大约是 1:1
（每个请求读一次最近几轮、写一次本轮），回源是一条走联合索引的 LIMIT 查询，
毫秒级；缓存每写一次还要跟着维护一次，并带来双写一致性问题。
读远多于写、回源又贵的数据才值得缓存，这里两条都不满足。

旧版数据：stm:{user_id}:{session_id}（窗口）和 stm:pending:*（待归档）里是从没落过库的数据，
启动时由 migrate_legacy 迁进 MySQL 后删除。这是 Redis 在这个模块里唯一的用途。
"""
import hashlib
import json
from datetime import datetime
from typing import Any, Dict, List, Optional

from redis.exceptions import RedisError

from backend.middleware.logging import get_logger
from backend.utils.redis_client import get_redis_client

logger = get_logger(__name__)

# 一次最多读多少轮：防止模型给 query_memory_tool 传一个很大的 limit 把整段会话都拉出来
MAX_READ_LIMIT = 10

_short_term_memory: Optional["ShortTermMemory"] = None


class MemoryUnit(dict):
    def __init__(self, user_memory: str = "", model_memory: str = ""):
        # 注意：这里不要使用 typing.Dict（不可实例化），而要用普通 dict。
        super().__init__(
            memory={
                "user_memory": user_memory,
                "model_memory": model_memory,
            },
            timestamp=datetime.now().isoformat(),
        )


def _fingerprint(raw: str) -> str:
    """原始条目的 sha1。和旧版归档用的是同一个算法，迁移时撞上已归档的条目会被唯一键挡下"""
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _parse_time(value: Any) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _to_unit(record: dict) -> Dict[str, Any]:
    """把一行 memory_record 转成和 MemoryUnit 同样的形状，调用方沿用原来的读法"""
    created_at = record.get("created_at")
    return {
        "memory": {"user_memory": record["user_text"], "model_memory": record["model_text"]},
        "timestamp": created_at.isoformat() if isinstance(created_at, datetime) else "",
    }


class ShortTermMemory:
    def __init__(self, memory_mapper=None):
        """
        Args:
            memory_mapper: 不传就用进程内单例 get_memory_mapper()
        """
        self._mapper = memory_mapper
        # 只给旧版数据迁移用
        self._client = get_redis_client().client

    @property
    def mapper(self):
        if self._mapper is None:
            from backend.dao.memory_mapper import get_memory_mapper
            self._mapper = get_memory_mapper()
        return self._mapper

    async def add_memory(self, user_id: int, session_id: int, memory: MemoryUnit) -> bool:
        """
        写入一轮对话。

        :return: 是否已经落库。失败只记日志、不抛出：这一轮的回答已经发给用户了，
                 记忆写不进去不该让整个请求报错
        """
        raw = json.dumps(memory, ensure_ascii=False)
        unit = memory.get("memory", {})
        try:
            await self.mapper.add_record(
                user_id, session_id,
                unit.get("user_memory", ""), unit.get("model_memory", ""),
                _fingerprint(raw), created_at=_parse_time(memory.get("timestamp")),
            )
            return True
        except Exception as e:
            logger.error("短期记忆落库失败: %s", e, exc_info=True)
            return False

    async def get_latest_memories(self, user_id: int, session_id: int, limit: int = 5) -> List[Dict[str, Any]]:
        """获取最新 N 条记忆，从新到旧，最多 MAX_READ_LIMIT 条"""
        limit = max(1, min(limit, MAX_READ_LIMIT))
        return await self._read(user_id, session_id, limit)

    async def get_since(self, user_id: int, session_id: int, after_id: int, limit: int) -> List[Dict[str, Any]]:
        """
        id 大于 after_id 的记忆，从新到旧，最多 limit 条。
        after_id 传会话要点的 covered_until_id，取到的就是「要点还没覆盖到的原文」
        """
        return await self._read(user_id, session_id, limit, after_id=after_id)

    async def _read(self, user_id: int, session_id: int, limit: int,
                    after_id: Optional[int] = None) -> List[Dict[str, Any]]:
        try:
            records = await self.mapper.list_records(user_id, session_id, limit, after_id=after_id)
        except Exception as e:
            # 读不到就当没有上下文继续答，不让记忆层的故障变成请求失败
            logger.error("读取短期记忆失败: %s", e, exc_info=True)
            return []
        return [_to_unit(r) for r in reversed(records)]   # list_records 从旧到新，这里从新到旧

    # ---------------- 旧版数据迁移 ----------------

    @staticmethod
    def legacy_key(user_id: int, session_id: int) -> str:
        return f"stm:{user_id}:{session_id}"

    @staticmethod
    def legacy_pending_key(user_id: int, session_id: int) -> str:
        return f"stm:pending:{user_id}:{session_id}"

    async def _scan_legacy_sessions(self) -> set[tuple[int, int]]:
        sessions: set[tuple[int, int]] = set()
        # stm:[0-9]* 只匹配旧窗口 stm:{uid}:{sid}，不会匹配 stm:pending:*
        for pattern, offset in (("stm:[0-9]*", 1), ("stm:pending:*", 2)):
            async for key in self._client.scan_iter(match=pattern, count=100):
                parts = key.split(":")
                try:
                    sessions.add((int(parts[offset]), int(parts[offset + 1])))
                except (IndexError, ValueError):
                    logger.error("无法解析旧版短期记忆 key，已跳过: %s", key)
        return sessions

    async def migrate_legacy(self) -> dict[tuple[int, int], int]:
        """
        把旧版只存在 Redis 里的数据（窗口 + 待归档队列）迁进 MySQL，迁完删掉旧 key。

        可重复执行：指纹和旧版归档一致，已经归档过的条目会被唯一键挡下；
        某个会话有条目写库失败时保留它的旧 key，下次启动再试。

        :return: {(user_id, session_id): 新写入的条数}，调用方据此决定要不要重算会话要点
        """
        written: dict[tuple[int, int], int] = {}
        try:
            sessions = await self._scan_legacy_sessions()
        except RedisError as e:
            logger.error("扫描旧版短期记忆失败: %s", e)
            return written

        for user_id, session_id in sorted(sessions):
            window_key = self.legacy_key(user_id, session_id)
            pending_key = self.legacy_pending_key(user_id, session_id)
            try:
                pending = await self._client.lrange(pending_key, 0, -1)
                window = await self._client.lrange(window_key, 0, -1)
            except RedisError as e:
                logger.error("读取旧版短期记忆失败，下次启动再试: %s", e)
                continue

            # 两个 LIST 都是 index 0 最新；pending 里是更早被挤出窗口的，先写它，id 才按时间递增
            ok, count = True, 0
            for raw in [*reversed(pending), *reversed(window)]:
                try:
                    unit = json.loads(raw)
                except json.JSONDecodeError:
                    # 坏数据迁多少次都不会好，跳过它，否则这个会话永远删不掉旧 key
                    logger.error("旧版短期记忆无法反序列化，已丢弃: %s", raw[:100])
                    continue
                memory = unit.get("memory", {}) if isinstance(unit, dict) else {}
                stamp = unit.get("timestamp") if isinstance(unit, dict) else None
                try:
                    if await self.mapper.add_record(
                        user_id, session_id,
                        memory.get("user_memory", ""), memory.get("model_memory", ""),
                        _fingerprint(raw), created_at=_parse_time(stamp),
                    ):
                        count += 1
                except Exception as e:
                    logger.error("迁移旧版短期记忆失败，保留旧 key 待下次重试: %s", e, exc_info=True)
                    ok = False
                    break

            if count:
                written[(user_id, session_id)] = count
            if ok:
                try:
                    await self._client.delete(window_key, pending_key)
                except RedisError as e:
                    logger.error("删除旧版短期记忆 key 失败，下次启动会再迁一遍（幂等）: %s", e)
        return written


async def get_short_term_memory() -> ShortTermMemory:
    """获取进程内单例"""
    global _short_term_memory
    if _short_term_memory is None:
        _short_term_memory = ShortTermMemory()
    return _short_term_memory

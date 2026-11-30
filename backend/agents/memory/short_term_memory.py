"""
短期会话记忆：MySQL 是唯一数据源，Redis 只缓存每个会话最近一个窗口。

为什么不再只放 Redis：旧实现只有被挤出窗口的条目才落库，窗口里的最后几轮
从来不进 MySQL。key 一过期（24h）或 Redis 被清空，这几轮就永久丢了，
会话要点也覆盖不到它们。

写路径（先库后缓存）：
1. INSERT memory_record。失败就记日志返回，不碰缓存——缓存里不能出现库里没有的数据
2. 缓存 key 存在才 LPUSH + LTRIM，不存在什么都不做。
   key 过期后直接 LPUSH，缓存里只有 1 条、库里有 10 条，读的人会以为命中了一个完整窗口
3. 更新缓存失败就尽量删掉 key，让下一次读回源重建，而不是一直读一个缺了最新一轮的窗口

读路径（读穿透）：
1. LRANGE 命中就返回。Redis 的 LIST 删空即消失，所以「空」只可能是未命中
2. 未命中或 Redis 出错：从 MySQL 取最近一个窗口（CACHE_WINDOW 条），
   Redis 正常就整窗回填（key 仍不存在才填，防止覆盖别人刚填好的窗口）

一致性边界：同一会话的请求由 core/session_lock 串行化，单进程内
「读到旧快照 → 别人写入 → 把旧快照回填进缓存」这种交错不会发生。
多 worker 部署时这把锁不跨进程，理论上存在这个窗口，只能靠 TTL 兜底。

存储结构：
- MySQL memory_record                   全部原文，只增不改
- Redis stm:v2:{user_id}:{session_id}   LIST 缓存，index 0 为最新，只存最近 CACHE_WINDOW 轮

key 带 v2 是为了和旧版的 stm:{user_id}:{session_id} 区分开：旧 key 里是从没落过库的数据，
启动时由 migrate_legacy 迁进 MySQL 后删除；用 stm:[0-9]* 能精确扫到它们，扫不到新 key。
"""
import hashlib
import json
from datetime import datetime
from typing import Any, Dict, List, Optional

from redis.exceptions import RedisError

from backend.middleware.logging import get_logger
from backend.utils.redis_client import get_redis_client

logger = get_logger(__name__)

DEFAULT_TTL = 86400

# Redis 只缓存最近这么多轮：正好是每次请求注入 prompt 的轮数，热路径上的读全部命中缓存。
# 进程里有不止一个 ShortTermMemory 实例共用同一个 key（agent_api 一个，get_short_term_memory 一个），
# 窗口大小必须一致，否则一边回填 10 条、另一边追加时截成 3 条，缓存内容取决于谁最后写
CACHE_WINDOW = 3

# 一次最多读多少轮。超出缓存窗口的读（query_memory_tool 查更早的历史）直接查 MySQL，
# 不回填缓存；上限防止模型传一个很大的 limit 把整段会话都拉出来
MAX_READ_LIMIT = 10

# key 存在才追加：不存在说明缓存已失效，等下一次读整窗回填，绝不能凭一条数据新建一个残缺窗口。
# 三步写都在 key 已存在、参数合法的前提下执行，正常情况下不会中途出错。
_APPEND_IF_CACHED_LUA = """
if redis.call('EXISTS', KEYS[1]) == 0 then
  return 0
end
redis.call('LPUSH', KEYS[1], ARGV[1])
redis.call('LTRIM', KEYS[1], 0, tonumber(ARGV[2]) - 1)
redis.call('EXPIRE', KEYS[1], tonumber(ARGV[3]))
return 1
"""

# key 不存在才回填：两个读者同时未命中时，后到的不会把先到的覆盖成一份更旧的快照。
# ARGV[1] 是 TTL，ARGV[2..] 是窗口内容，从新到旧排列（与 LPUSH 维护的顺序一致，所以用 RPUSH）。
_FILL_IF_ABSENT_LUA = """
if redis.call('EXISTS', KEYS[1]) == 1 then
  return 0
end
if #ARGV < 2 then
  return 0
end
redis.call('RPUSH', KEYS[1], unpack(ARGV, 2))
redis.call('EXPIRE', KEYS[1], tonumber(ARGV[1]))
return 1
"""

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


def _encode_record(record: dict) -> str:
    """把一行 memory_record 编成和 MemoryUnit 同样形状的 JSON，缓存里只有一种格式"""
    created_at = record.get("created_at")
    return json.dumps({
        "memory": {"user_memory": record["user_text"], "model_memory": record["model_text"]},
        "timestamp": created_at.isoformat() if isinstance(created_at, datetime) else "",
    }, ensure_ascii=False)


def _decode(raw_items: List[str]) -> List[Dict[str, Any]]:
    result: List[Dict[str, Any]] = []
    for item in raw_items:
        try:
            result.append(json.loads(item))
        except json.JSONDecodeError:
            logger.error("短期记忆反序列化失败，已跳过: %s", item[:100])
    return result


class ShortTermMemory:
    def __init__(
            self,
            max_memory_size: int = CACHE_WINDOW,
            ttl: int = DEFAULT_TTL,
            memory_mapper=None,
    ):
        """
        Args:
            max_memory_size: 缓存窗口的条数。生产代码不要传，用 CACHE_WINDOW；测试用小窗口
            ttl: 缓存窗口的过期时间（秒）。过期只是缓存失效，数据还在 MySQL
            memory_mapper: 不传就用进程内单例 get_memory_mapper()
        """
        self.max_memory_size = max_memory_size
        self.ttl = ttl
        self._client = get_redis_client().client
        self._mapper = memory_mapper
        self._append_script = None
        self._fill_script = None

    @property
    def mapper(self):
        if self._mapper is None:
            from backend.dao.memory_mapper import get_memory_mapper
            self._mapper = get_memory_mapper()
        return self._mapper

    @staticmethod
    def key(user_id: int, session_id: int) -> str:
        return f"stm:v2:{user_id}:{session_id}"

    def _append(self):
        if self._append_script is None:
            self._append_script = self._client.register_script(_APPEND_IF_CACHED_LUA)
        return self._append_script

    def _fill(self):
        if self._fill_script is None:
            self._fill_script = self._client.register_script(_FILL_IF_ABSENT_LUA)
        return self._fill_script

    async def add_memory(self, user_id: int, session_id: int, memory: MemoryUnit) -> bool:
        """
        写入一轮对话：先落 MySQL，再更新缓存。

        :return: 是否已经落库。False 时缓存也没动，这一轮不会出现在任何读路径上
        """
        raw = json.dumps(memory, ensure_ascii=False)
        unit = memory.get("memory", {})
        try:
            await self.mapper.add_record(
                user_id, session_id,
                unit.get("user_memory", ""), unit.get("model_memory", ""),
                _fingerprint(raw), created_at=_parse_time(memory.get("timestamp")),
            )
        except Exception as e:
            logger.error("短期记忆落库失败，本轮不写缓存: %s", e, exc_info=True)
            return False

        key = self.key(user_id, session_id)
        try:
            await self._append()(keys=[key], args=[raw, self.max_memory_size, self.ttl])
        except RedisError as e:
            # 库里已经有这一轮，缓存却没追加上：留着它就会一直读到缺了最新一轮的窗口
            logger.error("更新短期记忆缓存失败，尝试删除缓存: %s", e)
            await self._invalidate(key)
        return True

    async def _invalidate(self, key: str) -> None:
        try:
            await self._client.delete(key)
        except RedisError as e:
            # Redis 整个挂了时删也删不掉；恢复后这个 key 可能是旧的，最迟 TTL 到期自愈
            logger.error("删除短期记忆缓存失败，最迟 TTL 到期后自愈: %s", e)

    async def get_latest_memories(self, user_id: int, session_id: int,
                                  limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """
        获取最新 N 条记忆，从新到旧。不传 limit 就是一个缓存窗口。

        N 不超过窗口时走缓存（每次请求的热路径）；超过窗口说明是在查更早的历史
        （query_memory_tool），缓存里本来就没有，直接查 MySQL，最多 MAX_READ_LIMIT 条。
        这种读不回填：回填的永远是一个窗口，多读的部分放进缓存也会被下一次追加截掉。
        """
        if limit is None:
            limit = self.max_memory_size
        limit = max(1, min(limit, MAX_READ_LIMIT))
        if limit > self.max_memory_size:
            return await self._read_db(user_id, session_id, limit)

        key = self.key(user_id, session_id)

        redis_ok = True
        try:
            cached = await self._client.lrange(key, 0, limit - 1)
            if cached:
                return _decode(cached)
        except RedisError as e:
            redis_ok = False
            logger.error("读取短期记忆缓存失败，降级查 MySQL: %s", e)

        try:
            records = await self.mapper.list_records(user_id, session_id, self.max_memory_size)
        except Exception as e:
            logger.error("从 MySQL 读取短期记忆失败: %s", e, exc_info=True)
            return []

        window = [_encode_record(r) for r in reversed(records)]   # list_records 从旧到新，缓存从新到旧
        if window and redis_ok:
            try:
                await self._fill()(keys=[key], args=[self.ttl, *window])
            except RedisError as e:
                logger.error("回填短期记忆缓存失败: %s", e)
        return _decode(window[:limit])

    async def _read_db(self, user_id: int, session_id: int, limit: int) -> List[Dict[str, Any]]:
        try:
            records = await self.mapper.list_records(user_id, session_id, limit)
        except Exception as e:
            logger.error("从 MySQL 读取短期记忆失败: %s", e, exc_info=True)
            return []
        return _decode([_encode_record(r) for r in reversed(records)])

    # ---------------- 旧版数据迁移 ----------------

    @staticmethod
    def legacy_key(user_id: int, session_id: int) -> str:
        return f"stm:{user_id}:{session_id}"

    @staticmethod
    def legacy_pending_key(user_id: int, session_id: int) -> str:
        return f"stm:pending:{user_id}:{session_id}"

    async def _scan_legacy_sessions(self) -> set[tuple[int, int]]:
        sessions: set[tuple[int, int]] = set()
        # stm:[0-9]* 只匹配旧窗口 stm:{uid}:{sid}，不会匹配 stm:v2:* 和 stm:pending:*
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

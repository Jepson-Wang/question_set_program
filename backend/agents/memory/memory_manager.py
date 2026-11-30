"""
三层记忆的统一入口。

短期记忆每一轮都直接写进 MySQL（见 short_term_memory）。
旧版的「挤出窗口才归档 → pending 队列 → 后台写库 → ack」整条链路因此不再需要。

注入 prompt 的是「摘要 + 缓冲区」（summary buffer）：会话要点，加上要点还没覆盖到的全部原文。
不是「要点 + 固定最近 3 轮」——要点每攒 5 条才重算一次，固定 3 轮的话，
窗口之外、还没进要点的那几轮（最多 4 轮）既不在 prompt 里，也不在要点里。

原文与摘要的分工：
- memory_record 存原文，只增不改。一条几百字节，存得起；出问题能追溯，mysqldump 天然备份
- memory_digest 存会话要点，是从原文重算出来的派生数据。摘坏了、换了提示词，重跑一遍就行，
  不会像「在摘要上继续摘要」那样一轮轮失真
- 最新 KEEP_RAW_TURNS 轮永远保留原文、不进要点：刚发生的对话细节最重要，压缩会丢细节

缓冲区的大小因此在 KEEP_RAW_TURNS 到 KEEP_RAW_TURNS + DIGEST_EVERY - 1（3~7 轮）之间：
攒到 8 轮时触发重算，重算完缩回 3 轮。只有摘要连续失败时缓冲区才会继续变大，
这时截取最新的 MAX_BUFFER_TURNS 轮，更早的那些在摘要恢复之前看不到（日志里有失败记录）。
"""
import asyncio
from typing import Any

from backend.agents.agent.session_digest_agent import build_session_digest
from backend.agents.memory.long_term_memory import LongTermMemory
from backend.agents.memory.short_term_memory import ShortTermMemory, MemoryUnit
from backend.core.single_tool import singleMeta
from backend.dao.memory_mapper import MemoryMapper
from backend.middleware.logging import get_logger

logger = get_logger(__name__)

# 最新这么多轮永远以原文进 prompt，不参与摘要
KEEP_RAW_TURNS = 3
# 最新几轮之外攒够这么多条还没进摘要的记录，就重算一次会话摘要。太小则频繁调用大模型，太大则缓冲区太长
DIGEST_EVERY = 5
# 注入 prompt 的原文最多几轮：正常情况下缓冲区不超过 KEEP_RAW_TURNS + DIGEST_EVERY - 1 = 7，留 1 轮余量
MAX_BUFFER_TURNS = 8
# 重算摘要时最多回看多少条原文：会话再长，单次摘要的输入也有上限
DIGEST_SOURCE_LIMIT = 40


class MemoryManager(metaclass=singleMeta):
    def __init__(self,
                 long_term_memory: LongTermMemory,
                 short_term_memory: ShortTermMemory,
                 memory_mapper: MemoryMapper):
        self.long_term_memory = long_term_memory
        self.short_term_memory = short_term_memory
        self.memory_mapper = memory_mapper
        self._tasks: set[asyncio.Task] = set()
        # 正在重算摘要的会话。每轮对话都会触发一次检查，上一次的大模型调用还没回来时
        # 不能再起一个：既白花一次调用，晚结束的那个还可能用更旧的摘要覆盖更新的
        self._digesting: set[tuple[int, int]] = set()

    async def get_memory_for_planner(self, user_id: int, session_id: int) -> dict[str, Any]:
        """
        规划器需要的三样：本会话要点、要点之后的原文（缓冲区）、长期画像。
        先读要点，缓冲区才知道从哪一条接着取。
        """
        digest = await self.memory_mapper.get_digest(user_id, session_id)
        covered = digest.covered_until_id if digest else 0
        short_memory = await self.short_term_memory.get_since(
            user_id, session_id, after_id=covered, limit=MAX_BUFFER_TURNS
        )
        long_memory = await self.long_term_memory.get_by_user_id(user_id)
        return {
            "short_memory": short_memory,                       # list[dict]，从新到旧
            "long_memory": long_memory,                         # UserProfileResponse | None
            "session_digest": digest.summary if digest else "",  # str
        }

    async def add_memory(self, user_id: int, session_id: int, memory: MemoryUnit) -> None:
        """写入一轮对话（先库后缓存）；落库成功后在后台检查要不要重算会话要点，不占用请求路径"""
        if await self.short_term_memory.add_memory(user_id, session_id, memory):
            self._spawn_digest(user_id, session_id)

    def _spawn_digest(self, user_id: int, session_id: int) -> None:
        session = (user_id, session_id)
        if session in self._digesting:
            return
        self._digesting.add(session)

        async def run():
            try:
                await self._refresh_digest(user_id, session_id)
            finally:
                self._digesting.discard(session)

        self._spawn(run())

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        # 事件循环对任务只持弱引用，自己不存一份的话，任务可能跑到一半被垃圾回收
        self._tasks.add(task)
        task.add_done_callback(self._on_task_done)
        return task

    def _on_task_done(self, task: asyncio.Task) -> None:
        """任务结束（成功、失败或被取消）时调用：释放引用，并把异常记进日志"""
        self._tasks.discard(task)
        # 被取消的任务调用 exception() 会抛 CancelledError，要先排除
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            # 回调里没有「当前异常」，exc_info=True 取不到堆栈，要把异常对象直接传进去
            logger.error("记忆后台任务异常退出: %s", exc, exc_info=exc)

    async def _refresh_digest(self, user_id: int, session_id: int) -> bool:
        """
        最新 KEEP_RAW_TURNS 轮之外攒够 DIGEST_EVERY 条新记录，就重算一次会话摘要。
        摘要失败不影响已经落库的原文：下一轮对话还会再试一次。
        """
        try:
            boundary = await self.memory_mapper.id_outside_window(user_id, session_id, KEEP_RAW_TURNS)
            if not boundary:
                return False   # 会话还不到 KEEP_RAW_TURNS + 1 轮
            digest = await self.memory_mapper.get_digest(user_id, session_id)
            covered = digest.covered_until_id if digest else 0
            pending, _ = await self.memory_mapper.count_since(user_id, session_id, covered, until_id=boundary)
            if pending < DIGEST_EVERY:
                return False

            records = await self.memory_mapper.list_records(
                user_id, session_id, DIGEST_SOURCE_LIMIT, until_id=boundary
            )
            if not records:
                return False
            summary = await build_session_digest(records)
            if not summary:
                logger.warning("会话摘要为空，本次不更新: user=%s session=%s", user_id, session_id)
                return False

            await self.memory_mapper.save_digest(user_id, session_id, summary, records[-1]["id"])
            logger.info("会话摘要已更新: user=%s session=%s 覆盖到记录 %s", user_id, session_id, records[-1]["id"])
            return True
        except Exception as e:
            logger.error("会话摘要更新失败: %s", e, exc_info=True)
            return False

    async def migrate_legacy(self) -> int:
        """
        启动时调用：把旧版只存在 Redis 里的短期记忆迁进 MySQL。
        迁进了新记录的会话，在后台补一次摘要检查。返回新写入的条数。
        """
        written = await self.short_term_memory.migrate_legacy()
        for user_id, session_id in written:
            self._spawn_digest(user_id, session_id)
        total = sum(written.values())
        if total:
            logger.info("旧版短期记忆迁移完成: %s 个会话 %s 条", len(written), total)
        return total

    async def shutdown(self, timeout: float = 10.0) -> None:
        tasks = list(self._tasks)
        if not tasks:
            return
        logger.info("shutdown 等待 %s 个记忆后台任务", len(tasks))
        done, pending = await asyncio.wait(tasks, timeout=timeout)
        if pending:
            # 后台只剩摘要重算：原文早已落库，取消掉只是这次摘要没做，下一轮对话会再触发
            logger.warning("shutdown 时有 %s 个记忆后台任务超时，已取消", len(pending))
            for task in pending:
                task.cancel()
            # cancel() 只是发出取消请求，要等任务真正退出，否则事件循环关闭时会报 Task was destroyed but it is pending
            await asyncio.gather(*pending, return_exceptions=True)

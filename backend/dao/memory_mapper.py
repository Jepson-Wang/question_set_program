"""
对话记忆的数据访问层：原文表 memory_record、会话摘要表 memory_digest。

memory_record 是短期记忆的唯一存储：每一轮对话写完就落在这里，读也直接读这里。

返回的都是普通 dict 和 dataclass，不是 ORM 对象：会话一关，ORM 对象就处于游离状态，
调用方再访问属性容易踩到 DetachedInstanceError。
"""
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from backend.model.memory import MemoryDigest, MemoryRecord


@dataclass
class DigestState:
    summary: str
    covered_until_id: int


class MemoryMapper:
    def __init__(self, session_factory):
        self.session_factory = session_factory

    async def add_record(self, user_id: int, session_id: int, user_text: str,
                         model_text: str, fingerprint: str,
                         created_at: Optional[datetime] = None) -> bool:
        """
        写入一条对话原文。返回是否真的写入：fingerprint 已存在说明这条之前写过，
        返回 False（幂等，调用方当作成功即可）。

        created_at 传这一轮对话发生的时间。不传就用数据库的当前时间——
        迁移旧数据时必须传，否则一批老对话全会被记成「迁移那一刻」。
        """
        async with self.session_factory() as session:
            row = MemoryRecord(
                user_id=user_id, session_id=session_id,
                user_text=user_text, model_text=model_text, fingerprint=fingerprint,
            )
            if created_at is not None:
                row.created_at = created_at
            session.add(row)
            try:
                await session.commit()
                return True
            except IntegrityError:
                await session.rollback()
                return False

    async def list_records(self, user_id: int, session_id: int, limit: int,
                           until_id: Optional[int] = None,
                           after_id: Optional[int] = None) -> list[dict]:
        """
        取这个会话最近 limit 条原文，按时间从旧到新返回（摘要要按时序读）。
        - until_id：只取 id <= until_id 的部分。摘要只摘最新几轮之外的记录
        - after_id：只取 id > after_id 的部分。注入 prompt 的是「要点还没覆盖到的原文」

        走联合索引 (user_id, session_id, id)：等值条件用掉前两列，
        ORDER BY id DESC LIMIT 直接在索引上倒序取，不需要 filesort。
        """
        async with self.session_factory() as session:
            conds = [MemoryRecord.user_id == user_id, MemoryRecord.session_id == session_id]
            if until_id is not None:
                conds.append(MemoryRecord.id <= until_id)
            if after_id is not None:
                conds.append(MemoryRecord.id > after_id)
            stmt = select(MemoryRecord).where(*conds).order_by(MemoryRecord.id.desc()).limit(limit)
            rows = (await session.execute(stmt)).scalars().all()
        return [
            {"id": r.id, "user_text": r.user_text, "model_text": r.model_text, "created_at": r.created_at}
            for r in reversed(rows)
        ]

    async def id_outside_window(self, user_id: int, session_id: int, window: int) -> int:
        """
        最近 window 条之外、最新那条记录的 id；记录不足 window + 1 条时返回 0。
        它就是摘要的上界：比它新的那几轮永远以原文进 prompt，不必再摘。
        """
        async with self.session_factory() as session:
            stmt = (
                select(MemoryRecord.id)
                .where(MemoryRecord.user_id == user_id, MemoryRecord.session_id == session_id)
                .order_by(MemoryRecord.id.desc())
                .offset(window)
                .limit(1)
            )
            return (await session.execute(stmt)).scalar() or 0

    async def count_since(self, user_id: int, session_id: int, after_id: int,
                          until_id: Optional[int] = None) -> tuple[int, int]:
        """
        返回 (after_id < id <= until_id 的记录条数, 这个会话最大的记录 id)。用来判断该不该重算摘要。
        until_id 不给就不设上界。
        """
        async with self.session_factory() as session:
            base = (MemoryRecord.user_id == user_id, MemoryRecord.session_id == session_id)
            conds = [*base, MemoryRecord.id > after_id]
            if until_id is not None:
                conds.append(MemoryRecord.id <= until_id)
            pending = (await session.execute(
                select(func.count()).select_from(MemoryRecord).where(*conds)
            )).scalar_one()
            latest = (await session.execute(
                select(func.max(MemoryRecord.id)).where(*base)
            )).scalar()
        return pending, latest or 0

    async def get_digest(self, user_id: int, session_id: int) -> Optional[DigestState]:
        async with self.session_factory() as session:
            stmt = select(MemoryDigest).where(
                MemoryDigest.user_id == user_id, MemoryDigest.session_id == session_id
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                return None
            return DigestState(summary=row.summary, covered_until_id=row.covered_until_id)

    async def save_digest(self, user_id: int, session_id: int, summary: str, covered_until_id: int) -> None:
        """有则更新、无则插入"""
        async with self.session_factory() as session:
            stmt = select(MemoryDigest).where(
                MemoryDigest.user_id == user_id, MemoryDigest.session_id == session_id
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                session.add(MemoryDigest(
                    user_id=user_id, session_id=session_id,
                    summary=summary, covered_until_id=covered_until_id,
                ))
            else:
                row.summary = summary
                row.covered_until_id = covered_until_id
            await session.commit()


_mapper: Optional[MemoryMapper] = None


def get_memory_mapper() -> MemoryMapper:
    """进程内单例。与 get_short_term_memory 同一个用法。"""
    global _mapper
    if _mapper is None:
        from backend.model import AsyncSessionLocal
        _mapper = MemoryMapper(AsyncSessionLocal)
    return _mapper

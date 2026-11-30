from backend.core.executors import shutdown_executors
from backend.middleware.logging import get_logger
from backend.model import engine, Base
# RAG 的表只在入库链路用到，main 的 import 链碰不到，必须在这里显式注册，
# 否则建表钩子认不到这两张表，上线后第一次入库就会报表不存在
import backend.model.rag  # noqa: F401
from backend.utils.redis_client import close_redis, ensure_redis_version, get_redis_client

logger = get_logger(__name__)


def _get_memory_manager():
    """延迟导入：agent_api 在导入时才完成记忆模块的实例化。"""
    from backend.api.user_api.agent_api import memory_manager
    return memory_manager


async def startup_event():
    """应用启动：检查 Redis 版本 + 建表 + 把旧版只存在 Redis 里的短期记忆迁进 MySQL"""
    # 不捕获异常：版本不够是配置错误，重启也好不了，必须让启动失败
    version = await ensure_redis_version(get_redis_client().client)
    logger.info("Redis 版本 %s", version)

    logger.info("应用启动中，正在创建数据库表...")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    logger.info("数据库表创建完成")

    try:
        migrated = await _get_memory_manager().migrate_legacy()
        logger.info("旧版短期记忆迁移检查完成，迁入 %s 条", migrated)
    except Exception as e:
        # 迁移失败不应阻止服务启动；旧 key 原样保留，下次启动再试
        logger.error("旧版短期记忆迁移失败：%s", e, exc_info=True)


async def shutdown_event():
    """应用关闭：先等在途的记忆后台任务（摘要重算）做完，再释放线程池与连接"""
    logger.info("应用关闭中，等待在途记忆后台任务...")
    try:
        await _get_memory_manager().shutdown(timeout=10.0)
    except Exception as e:
        logger.error("等待记忆后台任务时出错：%s", e, exc_info=True)

    logger.info("正在释放线程池与数据库连接...")
    shutdown_executors(wait=True)
    await engine.dispose()
    await close_redis()
    logger.info("资源已全部释放")
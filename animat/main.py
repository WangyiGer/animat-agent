"""
Animat Agent 启动入口

用法:
  uv run animat            # 通过 entry point
  uv run animat --reset    # 启动前清除Redis状态
  uv run python -m animat  # 通过模块

环境变量 (或 .env 文件):
  OPENAI_API_KEY    - LLM API密钥
  OPENAI_BASE_URL   - LLM API地址 (默认OpenAI)
  ANIMAT_LLM_MODEL  - LLM模型名 (默认gpt-4o-mini)
  MQTT_BROKER_HOST  - MQTT Broker地址
  REDIS_HOST        - Redis地址
"""

import argparse
import asyncio
import logging
import signal
from pathlib import Path

from dotenv import load_dotenv

# 加载 .env (优先级: .env.local > .env)
load_dotenv(Path(__file__).resolve().parent.parent / ".env.local", override=True)
load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from animat.nervous import NervousSystem
from animat.memory import MemoryStore
from animat.brain import AnimatBrain
from animat.config import RedisKeys

# 配置日志
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("animat")


async def _reset_state():
    """清除Redis中的Animat状态（用于从死亡状态恢复）"""
    import redis.asyncio as aioredis
    import os
    r = aioredis.Redis(
        host=os.getenv("REDIS_HOST", "localhost"),
        port=int(os.getenv("REDIS_PORT", 6379)),
    )
    keys_to_delete = [
        RedisKeys.STATE_HOMEOSTASIS,
        RedisKeys.STATE_EMOTION,
        RedisKeys.CORTEX_HISTORY,
        RedisKeys.MEMORY_SEMANTIC,
    ]
    for key in keys_to_delete:
        await r.delete(key)
    await r.aclose()
    logger.info("State reset complete — Redis keys cleared")


async def run(reset: bool = False) -> int:
    logger.info("╔═════════════════════════════════════════════╗")
    logger.info("║     Animat Agent — The agent that lives.    ║")
    logger.info("╚═════════════════════════════════════════════╝")

    if reset:
        logger.info("Resetting state...")
        await _reset_state()

    # 初始化核心系统
    nervous = NervousSystem()
    memory = MemoryStore()
    brain = AnimatBrain(nervous, memory)

    # 优雅退出
    loop = asyncio.get_running_loop()
    shutdown_event = asyncio.Event()

    def _signal_handler():
        logger.info("Shutdown signal received")
        loop.call_soon_threadsafe(shutdown_event.set)

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _signal_handler)
        except (NotImplementedError, RuntimeError):
            # Windows 的 ProactorEventLoop 不支持 add_signal_handler。
            # 退回到同步 signal handler，只设置事件，不做阻塞操作。
            try:
                signal.signal(sig, lambda *_: _signal_handler())
            except (ValueError, OSError):
                logger.debug("signal %s fallback unavailable", sig, exc_info=True)

    # 启动。boot_task 必须在退出信号之前被等待；否则初始化失败时
    # 主协程会永远停在 shutdown_event.wait()，进程看起来活着但大脑没上线。
    boot_task = asyncio.create_task(brain.boot(), name="animat-boot")
    shutdown_task = asyncio.create_task(
        shutdown_event.wait(), name="animat-shutdown-wait"
    )
    exit_code = 0

    try:
        done, _ = await asyncio.wait(
            {boot_task, shutdown_task},
            return_when=asyncio.FIRST_COMPLETED,
        )

        if boot_task in done:
            exc = boot_task.exception()
            if exc is not None:
                logger.error("Brain boot failed; exiting", exc_info=exc)
                exit_code = 1
            else:
                logger.error(
                    "Brain main loop exited unexpectedly while the process was still running"
                )
                exit_code = 1
        else:
            logger.info("Shutdown requested")
    except asyncio.CancelledError:
        logger.info("Run cancelled; shutting down")
        exit_code = 130
    finally:
        # 无论正常退出、启动失败还是取消，都走同一条清理路径。
        shutdown_event.set()
        shutdown_task.cancel()
        try:
            await shutdown_task
        except asyncio.CancelledError:
            pass
        if not boot_task.done():
            boot_task.cancel()

        # 取消后必须 await，既避免 pending task 警告，也确保 loop 已经退出。
        try:
            await boot_task
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.debug("boot task ended with exception during shutdown", exc_info=True)

        try:
            await brain.shutdown()
        except Exception:
            logger.exception("Brain shutdown failed")
            exit_code = exit_code or 1

        logger.info("Goodbye. I was alive.")

    return exit_code


def cli():
    """Entry point for `animat` command"""
    parser = argparse.ArgumentParser(description="Animat Agent")
    parser.add_argument("--reset", action="store_true",
                        help="清除Redis状态后启动（从死亡状态恢复）")
    args = parser.parse_args()

    try:
        exit_code = asyncio.run(run(reset=args.reset))
    except KeyboardInterrupt:
        logger.info("Interrupted by user")
        exit_code = 130
    except Exception:
        logger.exception("Fatal animat error")
        exit_code = 1

    raise SystemExit(exit_code)


if __name__ == "__main__":
    cli()

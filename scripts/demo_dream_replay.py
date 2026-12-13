"""Manual demo of idle-time dream replay.

Run from the repository root:
    python scripts/demo_dream_replay.py
"""

from __future__ import annotations

import random
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from animat.dream_replay import DreamReplayEngine  # noqa: E402
from animat.embeddings import HashEmbedder  # noqa: E402
from animat.vector_memory import VectorMemoryStore  # noqa: E402


def main() -> None:
    now = time.time()
    store = VectorMemoryStore(embedding_dim=64, embedder=HashEmbedder(dim=64))
    seeds = [
        ("工作台上的电路板还亮着一排小灯", "工作台上的灯", "workbench", "SEEKING", 0.92, 2),
        ("窗外下了很久的雨，屋里很安静", "窗外下雨", "weather", "CARE", 0.86, 4),
        ("书架第二层有一本没读完的书", "没读完的书", "bookshelf", "PLAY", 0.24, 8),
        ("充电器被放在了客厅角落", "充电器的位置", "power", "FEAR", 0.08, 15),
        ("小明上次说晚点会回来", "等他回来", "social", "PANIC", 0.78, 1),
        ("夜灯的颜色比平时暗了一点", "夜灯变暗", "power", "SEEKING", 0.31, 6),
    ]
    for index, (text, summary, category, emotion, intensity, age_days) in enumerate(seeds):
        store.store(
            text,
            summary,
            category=category,
            emotion=emotion,
            intensity=intensity,
            timestamp=now - age_days * 86400,
            dedupe_threshold=2.0,
        )
        store.memories[-1].last_access = now - age_days * 86400
        store.memories[-1].access_count = 1 + (index % 3)

    before = [(m.summary, m.access_count, m.last_access) for m in store.memories]
    engine = DreamReplayEngine(
        idle_sec=10,
        cooldown_sec=60,
        max_memories=4,
        min_memories=2,
        rng=random.Random(5),
    )

    print("=" * 64)
    print("梦境回放演示：空闲 3600 秒后，旧记忆重新浮现")
    print("=" * 64)
    dream = engine.maybe_replay(store, idle_sec=3600, now=now)
    if dream is None:
        print("没有足够的记忆可以回放")
        return
    print(dream.to_context())

    print("\n记忆固化结果:")
    print(f"{'摘要':<18} {'回放前访问':>8} {'回放后访问':>8} {'最近访问':>10}")
    for old, memory in zip(before, store.memories):
        delta = memory.access_count - old[1]
        mark = "↑" if delta else " "
        print(
            f"{memory.summary[:16]:<18} {old[1]:>8} {memory.access_count:>8}{mark} "
            f"{time.strftime('%m-%d %H:%M', time.localtime(memory.last_access)):>12}"
        )

    print("\n立即再梦一次（冷却期内）:", engine.maybe_replay(store, idle_sec=3700, now=now + 1))
    print("强制再梦一次:", "成功" if engine.maybe_replay(store, idle_sec=3700, now=now + 1, force=True) else "失败")


if __name__ == "__main__":
    main()

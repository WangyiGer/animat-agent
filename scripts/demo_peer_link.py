"""Two-Animat peer-link demo over an in-memory bus (no MQTT required).

Run:
    python scripts/demo_peer_link.py

It creates two independent PeerLink instances, lets 小安 notice 小岚, sends
one social utterance, and prints the context that 小岚 would receive.  This
is a protocol demo, not a second brain: no LLM, body, or memory is involved.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from animat.peer_link import PeerIdentity, PeerLink  # noqa: E402


class MemoryBus:
    def __init__(self):
        self.handlers: list[tuple[str, object]] = []

    async def listen(self, topic, handler, qos=0):
        self.handlers.append((topic, handler))

    async def fire(self, topic, payload, qos=1):
        for pattern, handler in list(self.handlers):
            if self._matches(pattern, topic):
                await handler(topic, payload)

    @staticmethod
    def _matches(pattern: str, topic: str) -> bool:
        p, t = pattern.split("/"), topic.split("/")
        return len(p) == len(t) and all(
            part in ("+", "*") or part == value for part, value in zip(p, t)
        )


async def main() -> None:
    bus = MemoryBus()
    xiaoan = PeerLink(PeerIdentity("animat-a", "小安"), bus)
    xiaolan = PeerLink(PeerIdentity("animat-b", "小岚"), bus)

    await xiaoan.start()
    await xiaolan.start()
    print("小安看到:", xiaoan.peer_summary())
    print("小岚看到:", xiaolan.peer_summary())

    result = await xiaoan.say("小岚，你也在看这盏灯吗？", recipient_id="animat-b")
    print("发送结果:", result)
    print("\n小岚此刻的同伴上下文:\n" + xiaolan.social_context())

    await xiaoan.close()
    await xiaolan.close()


if __name__ == "__main__":
    asyncio.run(main())

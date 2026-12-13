"""Publish a second Animat presence over the real MQTT bus.

Requires the normal MQTT broker (EMQX) to be running.  Use this when the main
Animat is already live and you want the LIVE panel to show a nearby peer:

    python scripts/peer_simulator.py --name 小岚 --id animat-b --linger 60
    python scripts/peer_simulator.py --name 小岚 --id animat-b \
        --message "我在这边，看到你的灯了" --to animat-main --linger 20

The simulator has no brain and no memory.  It only speaks the peer protocol
(``animat/peer/<id>/out``) so the main link can be tested without launching
a second full Animat process.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from animat.nervous import NervousSystem  # noqa: E402
from animat.peer_link import PeerIdentity, PeerLink  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("peer-simulator")


async def _run(args: argparse.Namespace) -> None:
    identity = PeerIdentity(
        agent_id=args.agent_id,
        display_name=args.name,
    )
    nervous = NervousSystem(client_id=f"animat-peer-{identity.agent_id}")
    await nervous.start()
    link = PeerLink(identity, nervous, publish_state=False)
    await link.start()
    logger.info(
        "peer simulator online: %s (%s), broker=%s:%s",
        identity.display_name,
        identity.agent_id,
        nervous.host,
        nervous.port,
    )
    try:
        if args.message:
            for index in range(max(1, args.repeats)):
                result = await link.say(
                    args.message,
                    recipient_id=args.to,
                    require_peer=False,
                )
                logger.info("message %s/%s: %s", index + 1, args.repeats, result)
                if index + 1 < args.repeats:
                    await asyncio.sleep(args.interval)
        if args.linger <= 0:
            logger.info("lingering until Ctrl+C")
            await asyncio.Event().wait()
        else:
            logger.info("lingering for %ss", args.linger)
            await asyncio.sleep(args.linger)
    finally:
        await link.close()
        await nervous.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description="Animat peer protocol simulator")
    parser.add_argument("--id", dest="agent_id", default="animat-peer-2")
    parser.add_argument("--name", dest="name", default="小岚")
    parser.add_argument("--message", default="")
    parser.add_argument("--to", default="*")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--interval", type=float, default=5.0)
    parser.add_argument("--linger", type=float, default=60.0,
                        help="seconds to stay online; <=0 means forever")
    args = parser.parse_args()
    if args.agent_id == os.getenv("ANIMAT_AGENT_ID", "animat-main"):
        parser.error("peer id must differ from ANIMAT_AGENT_ID")
    asyncio.run(_run(args))


if __name__ == "__main__":
    main()

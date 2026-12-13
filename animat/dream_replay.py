"""Dream replay: consolidate a few old memories while Animat is alone.

The brain already keeps a stream of thoughts even when nobody is talking.
This module adds a slower, quieter rhythm on top: after a long stretch with
no external speech, it selects a handful of emotionally salient but rarely
rehearsed memories and touches them.  The selected memories are not rewritten
or merged; replay only raises their access count and last-access time, so
they decay more slowly later.

The result is exposed to ``StreamCortex`` as a short dream context.  It is
explicitly marked as "not something that just happened" so the model can use
it as associative background without turning it into a false recent event.
"""

from __future__ import annotations

import json
import logging
import os
import random
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

logger = logging.getLogger("animat.dream_replay")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        logger.warning("Invalid %s; using default %.1f", name, default)
        return float(default)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        logger.warning("Invalid %s; using default %d", name, default)
        return int(default)


DEFAULT_IDLE_SEC = _env_float("ANIMAT_DREAM_IDLE_SEC", 600.0)
DEFAULT_COOLDOWN_SEC = _env_float("ANIMAT_DREAM_COOLDOWN_SEC", 1800.0)
DEFAULT_MAX_MEMORIES = _env_int("ANIMAT_DREAM_MAX_MEMORIES", 5)


@dataclass(frozen=True)
class DreamMemory:
    """A compact snapshot of one memory selected for replay."""

    id: int
    summary: str
    text: str
    emotion: str
    category: str
    intensity: float
    timestamp: float
    access_count: int

    @classmethod
    def from_memory(cls, memory) -> "DreamMemory":
        return cls(
            id=int(getattr(memory, "id", 0) or 0),
            summary=" ".join(str(getattr(memory, "summary", "") or "").split()),
            text=" ".join(str(getattr(memory, "text", "") or "").split()),
            emotion=str(getattr(memory, "emotion", "") or "neutral").upper(),
            category=str(getattr(memory, "category", "") or "general"),
            intensity=max(0.0, min(1.0, float(getattr(memory, "intensity", 0.0) or 0.0))),
            timestamp=float(getattr(memory, "timestamp", 0.0) or 0.0),
            access_count=max(1, int(getattr(memory, "access_count", 1) or 1)),
        )

    @property
    def display_text(self) -> str:
        return self.summary or self.text or "（没有留下文字的旧记忆）"

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "summary": self.summary,
            "text": self.text,
            "emotion": self.emotion,
            "category": self.category,
            "intensity": round(self.intensity, 3),
            "timestamp": self.timestamp,
            "access_count": self.access_count,
        }


@dataclass(frozen=True)
class DreamReplay:
    """One completed replay, ready to be injected into the next thought."""

    created_at: float
    idle_sec: float
    memories: tuple[DreamMemory, ...]

    def to_dict(self) -> dict:
        return {
            "created_at": self.created_at,
            "idle_sec": round(self.idle_sec, 1),
            "count": len(self.memories),
            "memories": [memory.to_dict() for memory in self.memories],
        }

    def to_context(self) -> str:
        lines = ["你刚才半梦半醒时，几段旧记忆自己浮了上来："]
        for memory in self.memories:
            lines.append(
                f"- [{memory.emotion} · 强度 {memory.intensity:.2f}] "
                f"{memory.display_text}"
            )
        lines.append(
            "这些不是刚刚发生的事，只是旧经历在脑子里重新连成了一条线。"
        )
        return "\n".join(lines)


class DreamReplayEngine:
    """Decide when to dream and which memories to rehearse."""

    def __init__(
        self,
        *,
        idle_sec: Optional[float] = None,
        cooldown_sec: Optional[float] = None,
        max_memories: int = DEFAULT_MAX_MEMORIES,
        min_memories: int = 2,
        journal_path: Optional[str | Path] = None,
        rng: Optional[random.Random] = None,
    ):
        self.idle_sec = max(1.0, float(idle_sec if idle_sec is not None else DEFAULT_IDLE_SEC))
        self.cooldown_sec = max(
            1.0, float(cooldown_sec if cooldown_sec is not None else DEFAULT_COOLDOWN_SEC)
        )
        self.max_memories = max(1, int(max_memories))
        self.min_memories = max(1, int(min_memories))
        self.max_memories = max(self.max_memories, self.min_memories)
        self.journal_path = Path(journal_path) if journal_path else None
        self._rng = rng or random.Random()
        self._last_replay_at = 0.0
        self._booted_at = time.time()

    @property
    def last_replay_at(self) -> float:
        return self._last_replay_at

    def _score(self, memory, now: float) -> float:
        age_days = max(0.0, now - float(memory.last_access or memory.timestamp)) / 86400.0
        dormant = min(1.0, age_days / 7.0)
        scarce = max(0.0, min(1.0, (6.0 - min(int(memory.access_count), 5)) / 6.0))
        return (
            float(memory.intensity or 0.0) * 2.4
            + dormant * 0.8
            + scarce * 0.5
            + self._rng.random() * 0.2
        )

    def _select(self, store, now: float) -> list:
        candidates = [
            memory for memory in store.memories
            if (memory.summary or memory.text).strip()
        ]
        if len(candidates) < self.min_memories:
            return []
        ranked = sorted(
            candidates,
            key=lambda memory: self._score(memory, now),
            reverse=True,
        )
        selected: list = []
        per_category: dict[str, int] = {}
        for memory in ranked:
            if len(selected) >= self.max_memories:
                break
            category = str(memory.category or "general")
            if per_category.get(category, 0) >= 2:
                continue
            selected.append(memory)
            per_category[category] = per_category.get(category, 0) + 1
        return selected

    def maybe_replay(
        self,
        store,
        *,
        idle_sec: Optional[float] = None,
        now: Optional[float] = None,
        force: bool = False,
    ) -> Optional[DreamReplay]:
        """Return a replay if the idle/cooldown gates allow it.

        ``force=True`` is for demos and explicit tests; normal operation
        always goes through both gates.
        """
        now = time.time() if now is None else float(now)
        idle = max(0.0, now - self._booted_at) if idle_sec is None else max(0.0, float(idle_sec))
        if not force:
            if idle < self.idle_sec:
                return None
            if self._last_replay_at and now - self._last_replay_at < self.cooldown_sec:
                return None

        selected = self._select(store, now)
        if len(selected) < self.min_memories:
            return None

        snapshots = tuple(DreamMemory.from_memory(memory) for memory in selected)
        store.reinforce_memories(selected, now=now)
        dream = DreamReplay(created_at=now, idle_sec=idle, memories=snapshots)
        self._last_replay_at = now
        if self.journal_path is not None:
            self._append_journal(dream)
        logger.info(
            "Dream replay: %d memories after %.0fs idle (%s)",
            len(snapshots),
            idle,
            ", ".join(memory.display_text[:24] for memory in snapshots[:3]),
        )
        return dream

    def _append_journal(self, dream: DreamReplay) -> None:
        if self.journal_path is None:
            return
        try:
            self.journal_path.parent.mkdir(parents=True, exist_ok=True)
            with self.journal_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(dream.to_dict(), ensure_ascii=False) + "\n")
        except OSError:
            logger.warning("Dream journal write failed", exc_info=True)


def read_dream_journal(path: Optional[str | Path], limit: int = 20) -> list[dict]:
    """Read the newest dream records first; malformed lines are skipped."""
    if path is None:
        return []
    journal_path = Path(path)
    if not journal_path.exists():
        return []
    limit = max(1, min(100, int(limit)))
    try:
        with journal_path.open("r", encoding="utf-8") as handle:
            lines = deque(handle, maxlen=max(limit * 3, limit))
    except OSError:
        logger.warning("Dream journal read failed", exc_info=True)
        return []
    records: list[dict] = []
    for line in reversed(lines):
        try:
            record = json.loads(line)
        except (TypeError, ValueError):
            continue
        if isinstance(record, dict):
            records.append(record)
        if len(records) >= limit:
            break
    return records

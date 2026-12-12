"""对话回复时的具体记忆召回测试。

长期主题负责“最近反复在做什么”，这里负责“对方这句话提到的
那件事”的具体细节。测试不启动完整 StreamCortex，只构造一个带
向量库和身体状态的最小对象。
"""
from animat.attention_modulator import BodyState
from animat.embeddings import HashEmbedder
from animat.stream_cortex import StreamCortex
from animat.vector_memory import VectorMemoryStore


def _make_cortex():
    store = VectorMemoryStore(128, embedder=HashEmbedder(128))
    for text in (
        "工作台上的电路板散着，小明不在，我把它们归拢一下",
        "我又绕回书架边，心里还是惦记着工作台的电路板",
        "小明还没有回来，我站在工作台边看着那些电路板",
        "电路板收好了，工作台空了，我有点想小明",
    ):
        store.store(text, f"[aloud] {text}", emotion="PANIC", intensity=0.7)
    cortex = object.__new__(StreamCortex)
    cortex.vector_memory = store
    cortex._body_state = BodyState()
    return cortex, store


def test_dialogue_recalls_related_episode_without_mode_prefix():
    cortex, store = _make_cortex()
    try:
        lines = cortex._recall_for_dialogue("你还记得工作台上的电路板吗")
        assert lines
        assert len(lines) <= 4
        joined = "\n".join(lines)
        assert "电路板" in joined
        assert "[aloud]" not in joined
    finally:
        store.close()


def test_dialogue_does_not_force_unrelated_memories():
    cortex, store = _make_cortex()
    try:
        assert cortex._recall_for_dialogue("请打开计算器软件") == []
    finally:
        store.close()


def test_dialogue_recall_is_empty_without_store():
    cortex = object.__new__(StreamCortex)
    cortex.vector_memory = None
    cortex._body_state = BodyState()
    assert cortex._recall_for_dialogue("你还记得电路板吗") == []

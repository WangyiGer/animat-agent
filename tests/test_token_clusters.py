"""Token 语义聚类扩展测试。"""
from animat.attention_modulator import AttentionModulator
from animat.token_clusters import TokenClusterExpander, expand_cluster_seeds


class CharTokenizer:
    """把每个字符映射成一个 token id，避免测试依赖云端 tokenizer。"""

    def tokenize(self, text: bytes, add_bos: bool = False):
        return [ord(ch) for ch in text.decode("utf-8")]


def test_expander_assigns_related_words_without_duplicates():
    seeds = {
        "danger": ["危险", "警报", "充电"],
        "comfort": ["舒服", "温柔", "安静"],
    }
    vocab = (
        "警报器", "危险品", "充电器", "很舒服", "温柔地", "安静地",
        "书架", "完全无关",
    )
    expanded = TokenClusterExpander(vocabulary=vocab).expand(seeds)

    danger_added = set(expanded["danger"]) - set(seeds["danger"])
    comfort_added = set(expanded["comfort"]) - set(seeds["comfort"])
    assert "警报器" in danger_added
    assert "充电器" in danger_added
    assert "很舒服" in comfort_added
    assert "温柔地" in comfort_added
    assert "书架" not in danger_added | comfort_added
    for words in expanded.values():
        assert len(words) == len(set(words))


def test_expander_respects_max_per_cluster():
    expanded = TokenClusterExpander(
        vocabulary=("危险品", "很危险", "危险了", "警报器", "充电器"),
        max_per_cluster=2,
    ).expand({"danger": ["危险"]})
    assert len(expanded["danger"]) <= 3


def test_attention_modulator_extends_and_rebuilds_clusters():
    modulator = AttentionModulator()
    modulator.set_tokenizer(CharTokenizer())
    modulator._ensure_clusters()
    before = sum(len(cluster.tokens) for cluster in modulator._clusters.values())

    added = modulator.extend_seed_words({"danger": ["警报器"], "unknown": ["忽略"]})
    assert added == {"danger": ["警报器"]}
    modulator._ensure_clusters()

    alert_ids = {ord(ch) for ch in "警报器"}
    assert alert_ids <= set(modulator._clusters["danger"].tokens)
    after = sum(len(cluster.tokens) for cluster in modulator._clusters.values())
    assert after >= before
    assert "unknown" not in modulator.get_seed_words()


def test_attention_modulator_seed_maps_are_isolated_copies():
    first = AttentionModulator()
    second = AttentionModulator()
    seeds = first.get_seed_words()
    seeds["danger"].append("只存在于副本")
    assert "只存在于副本" not in first.get_seed_words()["danger"]
    assert "只存在于副本" not in second.get_seed_words()["danger"]

    first.extend_seed_words({"danger": ["只给第一个实例"]})
    assert "只给第一个实例" in first.get_seed_words()["danger"]
    assert "只给第一个实例" not in second.get_seed_words()["danger"]


def test_grouped_vocabulary_does_not_add_unrelated_words():
    seeds = {"danger": ["危险", "充电"], "social": ["聊天", "陪伴"]}
    vocab = {
        "danger": ("危险品", "书架"),
        "social": ("陪我", "完全无关"),
    }
    expanded = TokenClusterExpander(vocabulary=vocab).expand(seeds)

    assert "危险品" in expanded["danger"]
    assert "陪我" in expanded["social"]
    assert "书架" not in expanded["danger"]
    assert "完全无关" not in expanded["social"]


def test_expand_cluster_seeds_is_deterministic():
    seeds = {"danger": ["危险", "充电"], "comfort": ["温柔", "安静"]}
    first = expand_cluster_seeds(seeds, max_per_cluster=8)
    second = expand_cluster_seeds(seeds, max_per_cluster=8)
    assert first == second


def test_default_vocabulary_gives_hostility_real_coverage():
    """敌意回路不能只有“不要/滚开”，否则身体愤怒时几乎没有词可调。"""
    seeds = {"hostility": ["不要", "滚开", "讨厌", "攻击"]}
    expanded = TokenClusterExpander(max_per_cluster=16).expand(seeds)
    added = set(expanded["hostility"]) - set(seeds["hostility"])

    assert len(added) >= 8
    assert {"警告", "别过来", "受够了", "滚出去"} & added

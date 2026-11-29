"""可解释事件聚类。

- 英文词 token + 中文 bigram；数字与含数字的名称（如 7.2、G7）作为独立 token。
- 48 小时时间窗 + 标题 Jaccard 相似度 + 显著词重叠，三者共同决定合并。
- 仅宽泛词相同不合并（显著词须来自非宽泛词表）。
- 跨语言合并要求更严格（更多共享显著词），首版承认跨语言聚类能力有限。
- 相似度与阈值全部来自配置，确定性、可测试。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_ASCII_WORD = re.compile(r"[A-Za-z][A-Za-z0-9'&.\-]*")
_NUMBER = re.compile(r"\d+(?:\.\d+)?%?")
_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")


def tokenize(text: str) -> frozenset:
    """标题分词：英文词、数字、中文 bigram。"""
    tokens: set[str] = set()
    for m in _ASCII_WORD.finditer(text):
        tok = m.group(0).lower().strip(".-")
        if tok:
            tokens.add(tok)
    for m in _NUMBER.finditer(text):
        tokens.add(m.group(0))
    for run in _CJK_RUN.findall(text):
        if len(run) == 1:
            tokens.add(run)
        else:
            tokens.update(run[i:i + 2] for i in range(len(run) - 1))
    return frozenset(tokens)


@dataclass
class Entry:
    """事件内一篇文章的聚类索引项。"""

    event_id: str
    tokens: frozenset
    salient: frozenset
    published_at: float
    language: str


class Clusterer:
    def __init__(self, thresholds: dict, broad_words: list[str] | None = None):
        self.window_seconds = float(thresholds.get("cluster_time_window_hours", 48)) * 3600
        self.sim_threshold = float(thresholds.get("title_similarity", 0.30))
        self.min_shared_salient = int(thresholds.get("min_shared_salient", 2))
        self.cross_lang_min_shared = int(thresholds.get("cross_lang_min_shared_salient", 3))
        self.cross_lang_extra_similarity = float(thresholds.get("cross_lang_extra_similarity", 0.15))
        self.broad = set(broad_words or [])

    def salient(self, tokens: frozenset) -> frozenset:
        """显著词：去掉宽泛词（报道/说/新等），宽泛词重叠不能作为合并依据。"""
        return frozenset(t for t in tokens if t not in self.broad)

    def build_entries(self, event_id: str, articles) -> list[Entry]:
        out = []
        for a in articles:
            tokens = tokenize(a.title)
            out.append(Entry(event_id, tokens, self.salient(tokens), a.published_at, a.language or ""))
        return out

    def find_event(self, cand_title: str, cand_time: float, cand_language: str,
                   index: dict[str, list[Entry]]) -> str | None:
        """返回最相似且满足全部条件的 event_id；找不到返回 None。"""
        cand_tokens = tokenize(cand_title)
        cand_salient = self.salient(cand_tokens)
        if not cand_salient:
            # 标题全部由宽泛词构成：保守起见不参与合并。
            return None
        best_id = None
        best_sim = 0.0
        for event_id, entries in index.items():
            for e in entries:
                if abs(cand_time - e.published_at) > self.window_seconds:
                    continue
                inter = cand_tokens & e.tokens
                if not inter:
                    continue
                union = cand_tokens | e.tokens
                sim = len(inter) / len(union)
                same_lang = (cand_language or "") == (e.language or "")
                need = self.min_shared_salient if same_lang else self.cross_lang_min_shared
                threshold = self.sim_threshold if same_lang else self.sim_threshold + self.cross_lang_extra_similarity
                shared_salient = cand_salient & e.salient
                if len(shared_salient) >= need and sim >= threshold and sim > best_sim:
                    best_id = event_id
                    best_sim = sim
        return best_id

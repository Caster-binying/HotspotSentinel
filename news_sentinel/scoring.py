"""透明规则评分：出圈度 H、重要度 I、个人相关度 R。

- 所有权重、阈值、关键词、归一化参数全部来自配置（data/scoring.json 或内置默认），
  不在代码中散落硬编码。
- 评分确定、可读、可测试；不调用外部 LLM；无法自动判断的字段取保守默认值。
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass

from .models import OriginInfo, Scores

_ACRONYM = re.compile(r"^[A-Z]{1,5}$")
_NUMBER = re.compile(r"\d+(?:\.\d+)?")


def default_scoring_dict() -> dict:
    """首版默认评分配置；与 data/scoring.json 保持一致。"""
    return {
        "version": 1,
        "note": "全部权重/阈值/关键词可调整；阈值可在 settings.json 的 thresholds 中按用户覆盖。",
        "thresholds": {
            "H_push": 75,
            "I_push": 80,
            "R_push": 70,
            "H_min_origins": 3,
            "H_min_groups": 2,
            "cooldown_minutes": 30,
            "cluster_time_window_hours": 48,
            "title_similarity": 0.30,
            "min_shared_salient": 2,
            "cross_lang_min_shared_salient": 3,
            "cross_lang_extra_similarity": 0.15,
            "recent_window_hours": 6,
            "sustained_span_hours": 12,
            "origin_cap": 6,
            "fact_novelty_baseline": 0.3,
            "norm_divisors": {
                "speed_origins": 3,
                "groups": 2,
                "state_hits": 2,
                "time_hits": 1,
                "subtopic_hits": 3,
                "entity_hits": 2,
            },
        },
        "origin_weights": {"S": 1.0, "A": 0.9, "B": 0.5, "unknown": 0.15},
        "H_weights": {
            "coverage": 30,
            "speed": 25,
            "cross_region_language": 20,
            "cross_circle": 15,
            "sustained": 10,
        },
        "I_weights": {
            "impact_scope": 25,
            "severity": 25,
            "state_change": 20,
            "time_sensitivity": 20,
            "fact_novelty": 10,
        },
        "R_max": {"domain": 50, "subtopic": 30, "entity": 20},
        "circle_scores": {"0": 0, "1": 3, "2": 10, "3": 15},
        "impact_category_scores": {
            "global": 15, "nation": 10, "industry": 8, "market": 8, "infrastructure": 8,
        },
        "severity_category_scores": {
            "life_safety": 12, "conflict": 10, "major_policy": 10, "economic": 8, "tech_change": 6,
        },
        "keywords": {
            "domains": {
                "ai": ["artificial intelligence", "machine learning", "deep learning", "language model",
                        "neural network", "generative", "AI", "人工智能", "机器学习", "深度学习", "大模型", "神经网络"],
                "radar": ["radar", "phased array", "radome", "X-band", "S-band", "雷达", "相控阵"],
                "military": ["military", "troops", "missile", "warship", "fighter jet", "armed forces",
                              "drone strike", "军事", "军队", "导弹", "军舰", "战机", "无人机"],
                "politics": ["election", "parliament", "sanctions", "summit", "treaty", "president",
                              "government", "选举", "议会", "制裁", "峰会", "条约", "政府"],
            },
            "interest_subtopics": {
                "ai": ["language model", "benchmark", "reasoning", "inference", "training data", "dataset",
                        "GPU", "芯片", "推理", "基准", "算力"],
                "radar": ["radar", "phased array", "detection range", "target recognition",
                           "探测距离", "目标识别", "相控阵"],
                "military": ["deployment", "exercise", "weapon", "defense budget", "军演", "部署", "武器", "国防预算"],
                "politics": ["sanctions", "election", "legislation", "diplomatic", "制裁", "选举", "立法", "外交"],
            },
            "entities": ["OpenAI", "Anthropic", "Google", "DeepMind", "Microsoft", "Meta", "NVIDIA", "MIT",
                          "Stanford", "IEEE", "Janes", "Raytheon", "Lockheed", "Northrop", "Anduril",
                          "华为", "中电科", "航天科技"],
            "impact": {
                "global": ["global", "worldwide", "international", "跨国", "全球", "国际"],
                "nation": ["nationwide", "national", "全国", "国家"],
                "industry": ["industry", "sector", "行业", "产业"],
                "market": ["market", "stocks", "investors", "股市", "市场", "投资者"],
                "infrastructure": ["infrastructure", "power grid", "airport", "port", "基础设施", "电网", "机场", "港口"],
            },
            "severity": {
                "life_safety": ["killed", "dead", "death toll", "casualties", "injured", "earthquake",
                                 "flood", "typhoon", "explosion", "伤亡", "遇难", "死亡", "地震", "洪水", "台风", "爆炸"],
                "conflict": ["war", "attack", "strike", "clashes", "invasion", "ceasefire", "战争", "袭击", "冲突", "停火", "入侵"],
                "major_policy": ["ban", "sanction", "decree", "regulation", "state of emergency",
                                  "禁止", "制裁", "法令", "紧急状态", "管制"],
                "economic": ["crisis", "recession", "inflation", "default", "bankrupt", "rate cut", "rate hike",
                              "危机", "衰退", "通胀", "破产", "降息", "加息"],
                "tech_change": ["breakthrough", "release", "patent", "突破", "发布", "专利"],
            },
            "state_change": ["announce", "approve", "sign", "decide", "halt", "suspend", "declare",
                              "unveil", "release", "issue", "resign", "collapse", "struck", "ban",
                              "宣布", "批准", "签署", "决定", "暂停", "宣布", "辞职"],
            # 纯评论/回顾/播客类型标记：strong 命中即否决该文本单元的事实性；
            # weak（analysis/review）只在单元无明确新行动（状态变化关键词）时否决，
            # 因为 review 常出现在正常论文/评测语境，不得仅凭其拦截有明确新行动的新闻。
            "commentary": {
                "strong": ["opinion", "commentary", "editorial", "podcast", "hosts", "look back",
                            "retrospective", "观点", "评论", "播客", "回顾", "复盘"],
                "weak": ["analysis", "review"],
            },
            "time_sensitive": ["emergency", "urgent", "immediately", "breaking", "alert", "warning",
                                "紧急", "突发", "刚刚", "立即", "警报"],
            "broad_words": [
                "report", "reports", "reported", "reporting", "say", "says", "said", "new", "update",
                "updated", "latest", "news", "media", "official", "officials", "source", "sources",
                "claims", "claimed", "according", "amid", "least", "behind", "gets", "not", "was",
                "报道", "消息", "新闻", "表示", "媒体", "记者", "相关", "情况", "进行", "已经",
            ],
        },
        "attribution_patterns": [
            r"据(.{2,16}?)报道",
            r"据(.{2,16}?)消息",
            r"援引(.{2,16}?)",
            r"according to ((?:[A-Z][\w.&'-]+[,;\s]*){1,4})",
            r"citing ((?:[A-Z][\w.&'-]+[,;\s]*){1,4})",
            r"((?:[A-Z][\w.&'-]+\s?){1,4}) reported",
        ],
    }


def _clamp01(x: float) -> float:
    return max(0.0, min(1.0, x))


@dataclass
class _Pattern:
    regex: re.Pattern
    acronym: bool


class Scorer:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.thresholds: dict = cfg["thresholds"]
        self.origin_weights = cfg["origin_weights"]
        self.h_weights = cfg["H_weights"]
        self.i_weights = cfg["I_weights"]
        self.r_max = cfg["R_max"]
        self.circle_scores = cfg["circle_scores"]
        self.impact_scores = cfg["impact_category_scores"]
        self.severity_scores = cfg["severity_category_scores"]
        kw = cfg["keywords"]
        self.kw = kw
        self._cache: dict[str, _Pattern] = {}
        for group in ("domains", "interest_subtopics", "entities", "state_change", "time_sensitive"):
            for kws in self._iter_kw_values(kw.get(group, {})):
                for kw_item in kws:
                    self._pattern(kw_item)
        for cats in ("impact", "severity"):
            for kws in kw.get(cats, {}).values():
                for kw_item in kws:
                    self._pattern(kw_item)

    @staticmethod
    def _iter_kw_values(group):
        if isinstance(group, dict):
            for v in group.values():
                yield v
        elif isinstance(group, list):
            yield group

    def _pattern(self, keyword: str) -> _Pattern:
        pat = self._cache.get(keyword)
        if pat is not None:
            return pat
        acronym = bool(_ACRONYM.match(keyword))
        if acronym:
            regex = re.compile(rf"\b{re.escape(keyword)}\b")
        else:
            parts = [re.escape(p) for p in keyword.split()]
            body = r"\s+".join(parts)
            regex = re.compile(rf"\b{body}(?:s|es|ed|d)?\b", re.IGNORECASE)
        pat = _Pattern(regex=regex, acronym=acronym)
        self._cache[keyword] = pat
        return pat

    def match_count(self, text: str, keywords: list[str]) -> int:
        total = 0
        for kw in keywords:
            total += len(self._pattern(kw).regex.findall(text))
        return total

    @staticmethod
    def _is_cjk(keyword: str) -> bool:
        return any("\u4e00" <= ch <= "\u9fff" for ch in keyword)

    def _marker_hit(self, text: str, keywords: list[str]) -> bool:
        """评论类型标记命中判断。英文用词边界正则（避免 preview 误伤 review）；
        中文关键字不受 \\b 词边界保护（CJK 之间无边界），改用子串匹配。"""
        for kw in keywords:
            if self._is_cjk(kw):
                if kw in text:
                    return True
            elif self._pattern(kw).regex.search(text):
                return True
        return False

    def _unit_has_fact(self, text: str) -> bool:
        """单个文本单元（事件首标题或一篇摘要）是否含实质事实：
        有明确状态变化关键词或数字，且不被强评论标记否决；
        弱评论标记（analysis/review）只在无明确新行动时否决。"""
        if not text:
            return False
        action = self.match_count(text, self.kw.get("state_change", [])) > 0
        if not (action or self.extract_numbers(text)):
            return False
        commentary = self.kw.get("commentary", {})
        if not isinstance(commentary, dict):
            return True
        if self._marker_hit(text, commentary.get("strong", [])):
            return False
        if not action and self._marker_hit(text, commentary.get("weak", [])):
            return False
        return True

    def matched_categories(self, text: str, categories: dict) -> list[str]:
        return [cat for cat, kws in categories.items() if self.match_count(text, kws) > 0]

    def domain_of(self, text: str) -> str:
        """领域判定：命中数最多的兴趣领域；并列按配置顺序；否则全民。"""
        order = self.kw.get("domains", {})
        best_domain = "general"
        best_hits = 0
        for domain, kws in order.items():
            hits = self.match_count(text, kws)
            if hits > best_hits:
                best_domain = domain
                best_hits = hits
        return best_domain

    @staticmethod
    def extract_numbers(text: str) -> tuple:
        return tuple(sorted(set(_NUMBER.findall(text))))[:20]

    def _origin_weight(self, origin: OriginInfo) -> float:
        key = origin.grade if origin.grade in ("S", "A", "B") else "unknown"
        return float(self.origin_weights.get(key, self.origin_weights.get("unknown", 0.15)))

    def reliable_origins(self, origins: list[OriginInfo]) -> list[OriginInfo]:
        return [o for o in origins if o.reliable]

    def region_language_groups(self, origins: list[OriginInfo]) -> int:
        """可靠独立来源覆盖的地区组数与语言组数取较大者。不同国家/语言不自动增加 origin 数。"""
        reliable = self.reliable_origins(origins)
        countries = {c for o in reliable for c in o.countries if c}
        languages = {l for o in reliable for l in o.languages if l}
        return max(len(countries), len(languages))

    def circles(self, origins: list[OriginInfo]) -> int:
        reliable = self.reliable_origins(origins)
        return len({c for o in reliable for c in o.circles if c})

    def _circle_fraction(self, circle_count: int) -> float:
        key = "3" if circle_count >= 3 else str(circle_count)
        return float(self.circle_scores.get(key, 0)) / 15.0

    def score(self, title: str, summaries: list[str], origins: list[OriginInfo],
              first_at: float, last_at: float, now: float) -> Scores:
        text = f"{title}。" + "。".join(s for s in summaries if s)
        div = self.thresholds.get("norm_divisors", {})
        components: dict = {}

        # ---- 出圈度 H ----
        # coverage 与 speed 只统计可靠 origin：未知等级或地方来源不得抬高 H。
        reliable = self.reliable_origins(origins)
        total_weight = sum(self._origin_weight(o) for o in reliable)
        cap = max(1.0, float(self.thresholds.get("origin_cap", 6)))
        cov = self.h_weights["coverage"] * _clamp01(math.log2(1 + total_weight) / math.log2(1 + cap))
        recent_window = float(self.thresholds.get("recent_window_hours", 6)) * 3600
        recent = sum(1 for o in reliable if now - o.latest_at <= recent_window)
        speed_div = max(1, int(div.get("speed_origins", 3)))
        speed = self.h_weights["speed"] * _clamp01(recent / speed_div)
        groups = self.region_language_groups(origins)
        group_div = max(1, int(div.get("groups", 2)))
        crl = self.h_weights["cross_region_language"] * _clamp01(groups / group_div)
        circle_count = self.circles(origins)
        cc = self.h_weights["cross_circle"] * self._circle_fraction(circle_count)
        span = max(0.0, last_at - first_at)
        sustained_window = float(self.thresholds.get("sustained_span_hours", 12)) * 3600
        sustained = self.h_weights["sustained"] * _clamp01(span / sustained_window) if sustained_window > 0 else 0.0
        H = cov + speed + crl + cc + sustained
        components.update({
            "H_coverage": round(cov, 3), "H_speed": round(speed, 3),
            "H_cross_region_language": round(crl, 3), "H_cross_circle": round(cc, 3),
            "H_sustained": round(sustained, 3),
            "H_independent_origins": len(self.reliable_origins(origins)),
            "H_groups": groups, "H_circles": circle_count,
        })

        # ---- 重要度 I ----
        impact_cats = self.matched_categories(text, self.kw.get("impact", {}))
        impact = min(self.i_weights["impact_scope"],
                     sum(self.impact_scores.get(c, 0) for c in impact_cats))
        severity_cats = self.matched_categories(text, self.kw.get("severity", {}))
        severity = min(self.i_weights["severity"],
                       sum(self.severity_scores.get(c, 0) for c in severity_cats))
        state_hits = self.match_count(text, self.kw.get("state_change", []))
        state = self.i_weights["state_change"] * _clamp01(state_hits / max(1, int(div.get("state_hits", 2))))
        time_hits = self.match_count(text, self.kw.get("time_sensitive", []))
        time_sens = self.i_weights["time_sensitivity"] * _clamp01(time_hits / max(1, int(div.get("time_hits", 1))))
        numbers = self.extract_numbers(text)
        baseline = float(self.thresholds.get("fact_novelty_baseline", 0.3))
        novelty = self.i_weights["fact_novelty"] * (1.0 if numbers else baseline)
        I = impact + severity + state + time_sens + novelty
        components.update({
            "I_impact": round(impact, 3), "I_severity": round(severity, 3),
            "I_state_change": round(state, 3), "I_time_sensitivity": round(time_sens, 3),
            "I_fact_novelty": round(novelty, 3),
            "I_impact_categories": impact_cats, "I_severity_categories": severity_cats,
        })

        # ---- 个人相关度 R ----
        domain = self.domain_of(text)
        r_domain = self.r_max["domain"] if domain != "general" else 0.0
        subtopic_hits = self.match_count(text, self.kw.get("interest_subtopics", {}).get(domain, []))
        r_sub = self.r_max["subtopic"] * _clamp01(subtopic_hits / max(1, int(div.get("subtopic_hits", 3))))
        entity_hits = self.match_count(text, self.kw.get("entities", []))
        r_ent = self.r_max["entity"] * _clamp01(entity_hits / max(1, int(div.get("entity_hits", 2))))
        R = r_domain + r_sub + r_ent
        components.update({
            "R_domain": domain, "R_domain_points": round(r_domain, 3),
            "R_subtopic_hits": subtopic_hits, "R_subtopic_points": round(r_sub, 3),
            "R_entity_hits": entity_hits, "R_entity_points": round(r_ent, 3),
        })

        # ---- 事实性判断 ----
        # 对事件首标题及各摘要分别判断：任一单元有实质事实即 has_new_fact=True，
        # 一篇评论文章只否决自身，不得否决同一事件其他事实报道。
        units = [title] + [s for s in summaries if s]
        has_new_fact = any(self._unit_has_fact(u) for u in units)
        components["has_new_fact"] = has_new_fact

        scores = Scores(H=round(H, 3), I=round(I, 3), R=round(R, 3),
                        components=components, fact_numbers=numbers,
                        has_new_fact=has_new_fact)
        return scores

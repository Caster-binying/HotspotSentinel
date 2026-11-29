"""测试公共设施：固定时钟、测试注册表、文章工厂、流水线构建。

所有测试不访问网络；数据库一律写入临时目录。
"""
from __future__ import annotations

from news_sentinel.models import Article, parse_iso8601
from news_sentinel.pipeline import Pipeline
from news_sentinel.scoring import Scorer, default_scoring_dict
from news_sentinel.sources import SourceRegistry
from news_sentinel.storage import Settings, Store

# 固定演示时钟：2026-01-15T12:00:00Z（不依赖当前日期）
BASE_TIME = parse_iso8601("2026-01-15T12:00:00Z")

# 演示用显式 origin 登记（模拟"转载追溯后的独立来源"）。
TEST_ORIGIN_MAP = {
    "org-s-official": {"name": "Test Official Agency（S）", "grade": "S",
                       "country": "ZZ", "language": "en", "circle": "general"},
    "org-s-lab": {"name": "Test Lab Official（S）", "grade": "S",
                  "country": "ZZ", "language": "en", "circle": "tech"},
    "org-wire": {"name": "Test Wire Agency（A）", "grade": "A",
                 "country": "GB", "language": "en", "circle": "general"},
    "org-media-one": {"name": "Test Media One（A）", "grade": "A",
                      "country": "GB", "language": "en", "circle": "general"},
    "org-media-two": {"name": "Test Media Two（A）", "grade": "A",
                      "country": "US", "language": "en", "circle": "finance"},
    "org-media-three": {"name": "Test Media Three（A）", "grade": "A",
                        "country": "JP", "language": "ja", "circle": "general"},
    "org-pro": {"name": "Test Pro Outlet（B）", "grade": "B",
                "country": "US", "language": "en", "circle": "tech"},
}


def test_registry_dict() -> dict:
    """小型确定性测试注册表：覆盖 S/A/B、地方媒体、转载白名单、禁用编辑来源。"""
    return {
        "version": 1,
        "sources": [
            {"source_id": "s_official", "name": "Test Official", "grade": "S",
             "country": "ZZ", "language": "en", "circle": "general"},
            {"source_id": "s_lab", "name": "Test Lab", "grade": "S",
             "country": "ZZ", "language": "en", "circle": "tech"},
            {"source_id": "wire", "name": "Test Wire", "aliases": ["Test Wire"], "grade": "A",
             "country": "GB", "language": "en", "circle": "general"},
            {"source_id": "media_one", "name": "Media One", "grade": "A",
             "country": "GB", "language": "en", "circle": "general"},
            {"source_id": "media_two", "name": "Media Two", "grade": "A",
             "country": "US", "language": "en", "circle": "finance"},
            {"source_id": "media_three", "name": "Media Three", "grade": "A",
             "country": "JP", "language": "ja", "circle": "general"},
            {"source_id": "b_pro", "name": "Pro Outlet", "grade": "B",
             "country": "US", "language": "en", "circle": "tech"},
            {"source_id": "local_city", "name": "Test City Daily", "grade": None,
             "country": "CN", "language": "zh", "circle": "general", "excluded_local": True},
            {"source_id": "reposter", "name": "Whitelist Reposter", "grade": "A",
             "country": "CN", "language": "zh", "circle": "general"},
            {"source_id": "disabled_src", "name": "Disabled Source", "grade": "A",
             "country": "GB", "language": "en", "circle": "general",
             "editorial_enabled": False},
        ],
        "local_media": [
            {"name": "测试地方日报", "aliases": ["测试地方日报", "Test Local Daily"],
             "excluded_local": True},
        ],
    }


class FakeClock:
    """确定性时钟：advance 手动推进，测试不受当前时间影响。"""

    def __init__(self, start: float = BASE_TIME):
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


def make_article(source_id: str, url: str, title: str, summary: str = "",
                 published_at: float = BASE_TIME - 600.0, origin_id: str | None = None,
                 is_correction: bool = False, contradict: bool = False,
                 language: str = "en", demo: bool = True) -> Article:
    return Article(
        article_id=f"ar-test-{url}",
        source_id=source_id,
        url=url,
        title=title,
        summary=summary,
        published_at=published_at,
        fetched_at=published_at,
        origin_id=origin_id,
        is_correction=is_correction,
        contradict=contradict,
        demo=demo,
        language=language,
    )


def make_settings(**overrides) -> Settings:
    """旧规则测试 fixture：显式启用旧版四个固定领域。

    生产默认 Settings().interests == {}（新用户零预置兴趣）；大量旧流水线
    用例依赖固定领域关键词评分，这里在测试工厂统一隔离，覆盖项仍可经
    overrides 覆盖。不得为通过测试改回生产默认。
    """
    st = Settings()
    st.interests = {"ai": True, "radar": True, "military": True, "politics": True}
    for key, value in overrides.items():
        setattr(st, key, value)
    return st


def make_pipeline(store: Store, clock: FakeClock, settings: Settings | None = None,
                  registry: SourceRegistry | None = None) -> Pipeline:
    settings = settings or make_settings()
    registry = registry or SourceRegistry.from_dict(test_registry_dict())
    scorer = Scorer(default_scoring_dict())
    return Pipeline(store, registry, scorer, lambda: settings, clock=clock)


def make_store(tmp_path, name: str = "test.db") -> Store:
    return Store(tmp_path / name)

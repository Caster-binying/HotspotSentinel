"""开放标签服务：标签规范化、动态注册、新闻打标与初始兴趣域扩充。

设计原则（与个性化改造指导文档一致）：
- 开放性：标签词表不封闭，模型与用户可持续新增任意专业方向的主题词；
  打标 prompt 中的兴趣上下文仅用于匹配，明确不限制模型继续生成开放新标签。
- 稳定性：权重绑定规范化后的标签身份（canonical id），而不是每次生成的
  原始字符串。normalize_tag 只做文本规范化（去标点/空白/大小写），并不做
  语义同义归并；同义表达要么经用户手动治理（TagRegistry.add_alias 登记
  别名，如“财经”登记“金融”），要么保留为独立标签，共现标签不会被自动
  当成同义词。历史原始写法保留为 alias 供审计。
- 可治理性：注册表保存 display（首个展示名）、aliases（历史原始写法与
  用户登记的别名）、origin（来源 user/ai/migrated/submission）与 created_at。
- 用户手动标签与 AI 标签进入同一套机制，但手动标签在偏好侧有更强的兴趣先验。
- 兴趣匹配：EventTagger 可注入 interest_provider（当前全部兴趣 canonical id）；
  打标时把候选（含 display/aliases）组成有界上下文加入 prompt，并对模型
  返回与缓存命中统一执行确定性匹配后处理（别名等值/包含、素材出现），
  命中的用户标签与开放标签同时保留。兴趣上下文纳入缓存签名，新增/修改
  兴趣后不会沿用旧缓存。
- 打标失败（模型不可用/解析失败）抛 TagError，由调用方降级：事件保持无标签，
  绝不丢失新闻或历史记录；成功结果按素材哈希缓存，重复打标不重复联网。
- 标签生成发生在推送决策之前的事件处理流程，不依附推送后的摘要生成。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .feed import clean_text
from .model_client import ModelClient, ModelError

log = logging.getLogger("news_sentinel.tags")

# 单标签长度与单次打标数量上限（防止模型输出刷屏或超长标签）。
TAG_MAX_CHARS = 24
MAX_EVENT_TAGS = 6
MAX_EXPANSION_TAGS = 8
# 打标 prompt 中兴趣候选上限（防止极端大的兴趣档案撑爆 prompt）。
MAX_INTEREST_CANDIDATES = 100

# 生成/扩充统一输出契约：只输出一个 JSON 对象。
_TAG_SYSTEM_PROMPT = (
    "你是本地新闻标签助手。为一条新闻事件生成开放主题标签，供个性化推荐使用。\n"
    "规则：\n"
    "1. 标签范围完全开放：娱乐、财经、政治、科技、医学、教育以及任意专业方向"
    "都可以，不限于固定领域。\n"
    "2. 标签是简短主题词（中文为主，可含英文专有名），每个不超过 12 个汉字或"
    "24 个字符；不要输出“新闻”“报道”“事件”这类宽泛词。\n"
    "3. 生成 3—6 个标签：优先具体子主题、专有名称与任务方向，"
    "避免过于宽泛的上位领域。\n"
    "4. 只依据材料内容打标，不使用外部知识。\n"
    "5. 只输出一个 JSON 对象：{\"tags\": [\"标签1\", \"标签2\"]}；"
    "不要 Markdown、代码块或任何说明文字。"
)

_EXPAND_SYSTEM_PROMPT = (
    "你是本地兴趣域扩充助手。用户给出若干明确的兴趣标签，请围绕它们提出"
    "合理的相邻兴趣标签候选，供用户确认。\n"
    "规则：\n"
    "1. 优先向专业子主题、别名和具体任务方向扩展；"
    "不要仅因为话题经常共现就把兴趣泛化到过于宽泛的上位领域。\n"
    "2. 每个标签是简短主题词（中文为主，可含英文专有名），不超过 12 个汉字或"
    "24 个字符；不要输出“新闻”“报道”这类宽泛词。\n"
    "3. 提出 4—8 个候选标签，不要重复用户已给的标签。\n"
    "4. 只输出一个 JSON 对象：{\"tags\": [\"候选1\", \"候选2\"]}；"
    "不要 Markdown、代码块或任何说明文字。"
)

_FENCE_RE = re.compile(r"^```(?:json)?\s*(\{.*\})\s*```\s*$", re.DOTALL)
_STRIP_TAIL = "。,，、;；:：!！?？ \t"
_WS_RE = re.compile(r"\s+")


class TagError(Exception):
    """打标/扩充失败（未配置模型、网络、解析等原因）；调用方降级不丢数据。"""


def normalize_tag(raw: str) -> str:
    """标签规范化：得到稳定的 canonical id（权重绑定的身份）。

    - 去首尾空白与常见标点、压缩连续空白、统一小写；
    - 保留 CJK 原样（中文标签大小写无意义但不转写）；
    - 硬上限 TAG_MAX_CHARS，超出截断（标签身份对截断结果稳定）。
    非字符串或清洗后为空返回空字符串。
    """
    if not isinstance(raw, str):
        return ""
    text = clean_text(raw)
    if not text:
        return ""
    text = text.strip(_STRIP_TAIL)
    text = _WS_RE.sub(" ", text).strip()
    text = text.lower()
    text = text[:TAG_MAX_CHARS].strip(_STRIP_TAIL)
    return text


def parse_tag_list_output(content: str, max_tags: int) -> list[str]:
    """解析模型输出的标签 JSON：剥可安全识别的代码块包裹，校验结构并清洗。

    只接受 {"tags": [str, ...]} 形态（宽松容忍多余字段）；单个标签经
    clean_text + normalize_tag 清洗，空标签与重复（规范化后相同）剔除，
    超出 max_tags 截断。无法解析抛 TagError。
    """
    text = (content or "").strip()
    obj = None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            obj = parsed
    except ValueError:
        mobj = _FENCE_RE.match(text)  # 仅剥“整体恰为一个 JSON 对象”的代码块
        if mobj:
            try:
                parsed = json.loads(mobj.group(1))
                if isinstance(parsed, dict):
                    obj = parsed
            except ValueError:
                obj = None
    if obj is None:
        raise TagError("模型输出不是可解析的标签 JSON")
    raw_tags = obj.get("tags")
    if not isinstance(raw_tags, list):
        raise TagError("模型输出缺少 tags 列表")
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_tags:
        cid = normalize_tag(item if isinstance(item, str) else str(item))
        if not cid or cid in seen:
            continue
        seen.add(cid)
        out.append(cid)
        if len(out) >= max_tags:
            break
    return out


@dataclass
class TagEntry:
    """注册表中的一个标签身份。"""

    canonical: str
    display: str
    aliases: list
    origin: str = "ai"
    created_at: float = 0.0


class TagRegistry:
    """标签注册表：canonical id ↔ 展示名/别名/来源，JSON 持久化。

    - register(raw, origin)：规范化并注册；同义原始写法归并到同一 canonical
      （display 保留首个非空写法，alias 保留全部历史写法，便于审计）。
    - save 采用“读盘合并”写入：多实例（界面/后台线程各一份）并发注册时
      不会互相覆盖，只新增缺失条目；进程内锁 + 原子写。
    - 注册表只负责身份与展示，不存任何权重（权重在偏好服务）。
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._data: dict = self._load()

    def _load(self) -> dict:
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return {"version": 1, "tags": {}}
        if not isinstance(data, dict) or not isinstance(data.get("tags"), dict):
            return {"version": 1, "tags": {}}
        return data

    def _merge_disk_locked(self) -> dict:
        """读盘并与内存合并（磁盘缺失/损坏时以内存为准）。"""
        disk = self._load()
        merged = dict(disk.get("tags") or {})
        for cid, entry in self._data.get("tags", {}).items():
            if cid not in merged:
                merged[cid] = entry
        return {"version": 1, "tags": merged}

    def save(self) -> None:
        with self._lock:
            merged = self._merge_disk_locked()
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_name(self.path.name + ".tmp")
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(merged, f, ensure_ascii=False, indent=1)
                os.replace(tmp, self.path)
                self._data = merged
            except OSError as exc:
                log.warning("标签注册表写入失败（仅保留内存）: %s", exc)

    def refresh(self) -> None:
        """重新读盘（多实例场景拉取其他线程/实例的注册结果）。"""
        with self._lock:
            disk = self._load()
            for cid, entry in disk.get("tags", {}).items():
                if cid not in self._data.get("tags", {}):
                    self._data.setdefault("tags", {})[cid] = entry

    def register(self, raw: str, origin: str = "ai") -> str:
        """规范化并注册一个标签写法，返回 canonical id；空写法返回空串。"""
        cid = normalize_tag(raw)
        if not cid:
            return ""
        with self._lock:
            tags = self._data.setdefault("tags", {})
            entry = tags.get(cid)
            if entry is None:
                tags[cid] = {"display": raw.strip(), "aliases": [raw.strip()],
                             "origin": origin, "created_at": time.time()}
            else:
                raw_stripped = raw.strip()
                if raw_stripped and raw_stripped not in entry.get("aliases", []):
                    entry.setdefault("aliases", []).append(raw_stripped)
                if not entry.get("display"):
                    entry["display"] = raw_stripped
        return cid

    def display(self, canonical: str) -> str:
        entry = self._data.get("tags", {}).get(canonical)
        if isinstance(entry, dict) and entry.get("display"):
            return str(entry["display"])
        return canonical

    def add_alias(self, canonical: str, alias: str) -> bool:
        """为已有 canonical 登记一个原始别名（如“财经”登记“金融”）。

        - 仅对注册表中已有的 canonical 添加非空原始别名；
        - 重复（别名已存在）返回 False，成功返回 True，canonical 不存在或
          别名为空同样返回 False；
        - 保存仍由调用方 save() 负责；打标侧经 entries() 读取 aliases，
          因此登记后的别名立即参与兴趣匹配（AI 输出“金融”即匹配“财经”）。
        共现标签不会自动成为同义词；别名只经此显式治理入口登记。
        """
        alias_clean = (alias or "").strip()
        if not alias_clean:
            return False
        with self._lock:
            entry = self._data.get("tags", {}).get(canonical)
            if not isinstance(entry, dict):
                return False
            aliases = entry.setdefault("aliases", [])
            if alias_clean in aliases:
                return False
            aliases.append(alias_clean)
        return True

    def displays(self, canonical_list) -> list[str]:
        return [self.display(c) for c in (canonical_list or [])]

    def entries(self) -> dict[str, TagEntry]:
        out: dict[str, TagEntry] = {}
        for cid, entry in self._data.get("tags", {}).items():
            if not isinstance(entry, dict):
                continue
            out[cid] = TagEntry(
                canonical=cid,
                display=str(entry.get("display") or cid),
                aliases=[a for a in entry.get("aliases", []) if isinstance(a, str)],
                origin=str(entry.get("origin") or "ai"),
                created_at=float(entry.get("created_at") or 0.0),
            )
        return out

    def remove(self, canonical: str) -> None:
        """仅从注册表移除身份（偏好侧标签由偏好服务管理）。"""
        with self._lock:
            self._data.get("tags", {}).pop(canonical, None)


class _TagCache:
    """成功打标结果的持久缓存：key = 模型名 + 素材 SHA-256；FIFO 上限。

    线程锁 + 原子写入；坏 JSON 安全回退空缓存；只缓存成功结果。
    """

    def __init__(self, path: str | Path, max_entries: int = 2000):
        self.path = Path(path)
        self.max_entries = max(1, int(max_entries))
        self._lock = threading.Lock()
        self._data: dict = self._load()

    def _load(self) -> dict:
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def make_key(model: str, material: str) -> str:
        digest = hashlib.sha256(material.encode("utf-8")).hexdigest()
        return f"{model}|{digest}"

    def get(self, key: str) -> list | None:
        with self._lock:
            raw = self._data.get(key)
        if not isinstance(raw, list):
            return None
        return [str(t) for t in raw if isinstance(t, str)]

    def put(self, key: str, tags: list[str]) -> None:
        with self._lock:
            while len(self._data) >= self.max_entries and key not in self._data:
                oldest = next(iter(self._data))
                del self._data[oldest]
            self._data[key] = [str(t) for t in tags]
            self._save_locked()

    def _save_locked(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._data, f, ensure_ascii=False)
            os.replace(tmp, self.path)
        except OSError as exc:
            log.warning("标签缓存写入失败（仅保留内存缓存）: %s", exc)


def build_tag_material(title: str, texts: list[str],
                       title_chars: int = 150, unit_chars: int = 600,
                       max_units: int = 4, max_chars: int = 3000) -> str:
    """拼接打标素材：标题 + 最多 4 段报道摘要，硬上限截断（只发公开 feed 内容）。"""
    parts: list[str] = [f"标题：{(title or '').strip()[:title_chars]}"]
    total = sum(len(p) for p in parts)
    for text in (texts or [])[:max_units]:
        unit = (text or "").strip()[:unit_chars]
        if not unit:
            continue
        parts.append(unit)
        total += len(unit)
        if total >= max_chars:
            break
    material = "\n".join(parts)
    return material[:max_chars]


def build_interest_context(registry: TagRegistry, candidates: list[str]) -> tuple[list, str]:
    """把兴趣候选（canonical id 列表）展开为匹配条目与 prompt 上下文文本。

    - 候选最多 MAX_INTEREST_CANDIDATES 个；
    - 每个候选对 canonical、display、aliases 全部做 normalize_tag，得到去重
      变体列表（用于确定性兴趣匹配）；
    - 上下文文本明确告知模型：这些标签仅用于兴趣匹配、不限制开放打标；
      新闻与某用户兴趣相关时应在 tags 中原样包含该用户标签，同时仍可生成
      具体新标签。
    返回 (entries, context_text)；entries 为 [(canonical, [变体...])]，
    context_text 为空字符串表示无兴趣候选（prompt 不加入兴趣段）。
    """
    entries: list[tuple[str, list[str]]] = []
    lines: list[str] = []
    all_entries = registry.entries()
    for cid in candidates[:MAX_INTEREST_CANDIDATES]:
        entry = all_entries.get(cid)
        variants: list[str] = []
        raw_texts = [cid]
        if entry is not None:
            raw_texts.append(entry.display)
            raw_texts.extend(entry.aliases)
        for raw in raw_texts:
            v = normalize_tag(raw)
            if v and v not in variants:
                variants.append(v)
        entries.append((cid, variants))
        if entry is not None:
            aliases = [str(a).strip() for a in entry.aliases
                       if str(a).strip() and str(a).strip() != entry.display]
            if aliases:
                lines.append(f"- {entry.display}（别名：{'、'.join(aliases)}）")
                continue
        lines.append(f"- {registry.display(cid)}")
    if not lines:
        return [], ""
    context = (
        "用户兴趣标签（仅用于兴趣匹配，不限制开放打标，标签范围仍然完全开放）：\n"
        + "\n".join(lines)
        + "\n若新闻与上述某用户兴趣相关，请在 tags 中原样包含该用户标签；"
          "同时仍应生成具体的开放新标签，不要只输出这些兴趣标签。"
    )
    return entries, context


def _variant_hits_material(variant: str, material: str) -> bool:
    """兴趣变体是否出现在素材中：中文/混合用子串匹配；纯 ASCII 用字母数字
    边界 + 忽略大小写匹配（变体已规范化为小写），避免把 said 中的 ai、
    status 中的 us 误判为命中，同时仍能命中大写形式的兴趣词。"""
    if not variant or len(variant) < 2 or not material:
        return False
    if variant.isascii():
        pattern = re.compile(rf"(?<![A-Za-z0-9]){re.escape(variant)}(?![A-Za-z0-9])",
                             re.IGNORECASE)
        return bool(pattern.search(material))
    return variant in material


def apply_interest_matches(tags: list[str], entries: list, material: str,
                           max_tags: int) -> list[str]:
    """确定性兴趣匹配后处理（缓存命中与模型返回都必须经过）。

    - 候选变体与某生成标签相同，或双方长度均至少 2 且一方包含另一方 →
      补入对应 canonical 用户标签（如用户“雷达”+AI“相控阵雷达”同时保留）；
    - 长度至少 2 的中文/混合变体出现在素材中同样补入；纯 ASCII 用词边界；
    - 最终顺序：匹配的兴趣标签在前、其余开放标签在后，去重；总数仍受
      max_tags 限制，且兴趣命中不得丢弃全部开放标签（至少保留一个）。
    """
    generated = [t for t in (tags or []) if t]
    matched: list[str] = []
    for cid, variants in (entries or []):
        hit = False
        for v in variants:
            for g in generated:
                if v == g or (len(v) >= 2 and len(g) >= 2 and (v in g or g in v)):
                    hit = True
                    break
            if not hit and _variant_hits_material(v, material):
                hit = True
            if hit:
                break
        if hit and cid not in matched:
            matched.append(cid)
    open_part: list[str] = []
    for t in generated:
        if t not in matched and t not in open_part:
            open_part.append(t)
    interest_part = list(matched)
    if open_part and len(interest_part) + len(open_part) > max_tags:
        # 兴趣命中让位但不清空：至少给开放标签保留一个位置。
        interest_part = interest_part[:max(1, max_tags - 1)]
    out: list[str] = []
    for t in interest_part + open_part:
        if t and t not in out:
            out.append(t)
    return out[:max(1, int(max_tags))]


class EventTagger:
    """基于通用模型的事件打标器（推送决策前的处理环节）。

    interest_provider：可选可调用对象，返回当前兴趣档案的全部 canonical id
    （seed/manual/submission/expanded）。提供时打标 prompt 加入有界兴趣上下文，
    并对模型返回与缓存命中统一执行确定性兴趣匹配；None 保持独立使用兼容。
    """

    def __init__(self, client: ModelClient, registry: TagRegistry, cache_path: str | Path,
                 max_tags: int = MAX_EVENT_TAGS, interest_provider=None):
        self.client = client
        self.registry = registry
        self.cache = _TagCache(cache_path)
        self.max_tags = max(1, int(max_tags))
        self.interest_provider = interest_provider

    def _interest_candidates(self) -> list[str]:
        """读取当前兴趣候选；provider 失败只记录并退化为无兴趣上下文（不阻断打标）。"""
        if self.interest_provider is None:
            return []
        try:
            raw = list(self.interest_provider() or [])
        except Exception:  # noqa: BLE001 - 兴趣上下文是增强能力，失败不丢打标
            log.exception("兴趣候选读取失败（本次打标不带兴趣上下文）")
            return []
        out: list[str] = []
        for item in raw:
            cid = normalize_tag(item)
            if cid and cid not in out:
                out.append(cid)
            if len(out) >= MAX_INTEREST_CANDIDATES:
                break
        return out

    def tag_texts(self, title: str, texts: list[str]) -> list[str]:
        """为事件打标，返回规范化 canonical id 列表（自动注册）。

        命中缓存不联网；缓存 key 含兴趣上下文签名（含 aliases），新增/修改
        兴趣后不会沿用旧缓存。缓存命中与模型返回都经过确定性兴趣匹配。
        模型不可用/失败抛 TagError，调用方降级（事件无标签，新闻照常处理，
        绝不因此丢新闻或历史）。
        """
        material = build_tag_material(title, texts)
        if not material.strip("标题：\n"):
            raise TagError("无可打标素材")
        model = ""
        try:
            model = self.client.config.resolved().model
        except ModelError:
            pass
        interest_entries, interest_text = build_interest_context(
            self.registry, self._interest_candidates())
        cache_key = _TagCache.make_key(model, material + "\n" + interest_text)
        cached = self.cache.get(cache_key)
        if cached is not None:
            return self._register_all(
                apply_interest_matches(cached, interest_entries, material, self.max_tags),
                origin="ai_cached")
        user_prompt = "请为以下新闻事件生成开放标签：\n\n" + material
        if interest_text:
            user_prompt = interest_text + "\n\n" + user_prompt
        try:
            content = self.client.chat(
                [{"role": "system", "content": _TAG_SYSTEM_PROMPT},
                 {"role": "user", "content": user_prompt}],
                json_mode=True, max_tokens=300, temperature=0.2)
        except ModelError as exc:
            raise TagError(f"模型调用失败：{exc}") from exc
        tags = parse_tag_list_output(content, self.max_tags)
        if not tags:
            raise TagError("模型未输出有效标签")
        self.cache.put(cache_key, tags)
        return self._register_all(
            apply_interest_matches(tags, interest_entries, material, self.max_tags),
            origin="ai")

    def _register_all(self, tags: list[str], origin: str) -> list[str]:
        # canonical id 已是规范形态；重新 register 以补齐 display/alias 审计信息。
        out = []
        for tag in tags:
            cid = self.registry.register(tag, origin=origin)
            if cid and cid not in out:
                out.append(cid)
        self.registry.save()
        return out


class InterestExpander:
    """初始兴趣域扩充：围绕用户种子标签提出候选（用户确认后生效）。"""

    def __init__(self, client: ModelClient, registry: TagRegistry,
                 max_tags: int = MAX_EXPANSION_TAGS):
        self.client = client
        self.registry = registry
        self.max_tags = max(1, int(max_tags))

    def expand(self, seed_tags: list[str]) -> list[str]:
        """返回候选扩充标签（canonical id，已注册 origin=ai）。

        只提出候选，不直接写入用户兴趣域；用户在向导中确认后才由偏好服务采用。
        """
        seeds = [normalize_tag(s) for s in (seed_tags or [])]
        seeds = [s for s in seeds if s]
        if not seeds:
            raise TagError("无种子标签，无法扩充")
        seed_text = "、".join(self.registry.display(s) for s in seeds)
        try:
            content = self.client.chat(
                [{"role": "system", "content": _EXPAND_SYSTEM_PROMPT},
                 {"role": "user", "content": f"用户兴趣标签：{seed_text}\n请提出候选扩充标签。"}],
                json_mode=True, max_tokens=400, temperature=0.3)
        except ModelError as exc:
            raise TagError(f"模型调用失败：{exc}") from exc
        tags = parse_tag_list_output(content, self.max_tags)
        # 排除与种子规范化后相同的项。
        seed_set = set(seeds)
        tags = [t for t in tags if t not in seed_set]
        if not tags:
            raise TagError("模型未提出有效扩充标签")
        out = []
        for tag in tags:
            cid = self.registry.register(tag, origin="ai")
            if cid and cid not in out:
                out.append(cid)
        self.registry.save()
        return out

"""偏好服务：兴趣档案、标签权重与显式反馈的确定性重算、个性化相关度。

设计原则（与个性化改造指导文档一致）：
- 偏好数据独立保存（preferences.json + sentinel.db 反馈表），与模型服务解耦；
  更换兼容模型不影响标签、权重与反馈。
- 用户种子标签与手动标签是兴趣中心（较高初始权重）；AI 扩充标签覆盖合理
  子主题与相邻方向（初始权重较温和）；旧固定领域迁移来的种子同等对待。
- 爱心/不感兴趣作用于新闻携带的全部标签；反馈按事件只保留当前值
  （切换/撤销不重复累计）；无操作即中性，不作负面推断。
- 权重不是增量累加的私有状态，而是“先验 × 反馈记录”的确定性重算结果：
  顺序无关、可审计、可随时重建；手动补投是较强正反馈。
- 个性化相关度 R 只影响个人相关与推送决策，不改变独立来源统计、核验状态、
  重要度 I 与出圈度 H；原有固定领域评分仅作兼容冷启动，不限制新领域。
- 多标签新闻的综合偏好考虑标签权重与匹配覆盖度，权重取头部若干标签的均值，
  避免仅因标签数量多就无限叠加优势。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path

log = logging.getLogger("news_sentinel.preferences")

# ---- 兴趣先验（角色 → 初始权重） ----
PRIOR_SEED = 1.0        # 用户首次明确填写的种子标签（含旧领域迁移）
PRIOR_MANUAL = 1.0      # 用户后续手动添加的标签（同等兴趣中心）
PRIOR_SUBMISSION = 0.9  # 用户手动补投新闻带来的标签（强兴趣信号）
PRIOR_EXPANDED = 0.8    # 用户认可的 AI 扩充标签（较温和）

# ---- 反馈乘数（对命中标签权重做有界乘法，重算顺序无关） ----
LIKE_FACTOR = 1.25       # 爱心
DISLIKE_FACTOR = 0.60    # 不感兴趣
LIKE_STRONG_FACTOR = 1.60  # 手动补投新闻（较强正反馈）
WEIGHT_MIN = 0.05        # 负反馈下限（不永久抹除，可被后续正样本恢复）
WEIGHT_MAX = 2.50        # 正反馈上限（防止无限叠加）
WEIGHT_REF = 1.0         # 个性化相关度归一参考权重

# ---- 个性化相关度参数 ----
R_TOP_TAGS = 3           # 头部标签数：只取最匹配的若干标签求均值
R_STRENGTH_CAP = 1.5     # 单标签强度上限（相对 WEIGHT_REF）
R_COVERAGE_LOW = 0.6     # 匹配强度基础系数
R_COVERAGE_HIGH = 0.4    # 匹配覆盖度系数（R = 100 * strength * (low + high*coverage)）


def clamp_weight(value: float) -> float:
    return max(WEIGHT_MIN, min(WEIGHT_MAX, float(value)))


class InterestProfile:
    """用户兴趣档案：按角色分组的标签（canonical id 列表）。

    同一标签只保留在最优先的角色中：seed > manual > submission > expanded。
    """

    ROLES = ("seed", "manual", "submission", "expanded")

    def __init__(self, seed_tags=None, manual_tags=None, submission_tags=None,
                 expanded_tags=None):
        self.seed_tags = [str(t) for t in (seed_tags or [])]
        self.manual_tags = [str(t) for t in (manual_tags or [])]
        self.submission_tags = [str(t) for t in (submission_tags or [])]
        self.expanded_tags = [str(t) for t in (expanded_tags or [])]

    def role_of(self, canonical: str) -> str | None:
        for role, tags in (("seed", self.seed_tags), ("manual", self.manual_tags),
                           ("submission", self.submission_tags),
                           ("expanded", self.expanded_tags)):
            if canonical in tags:
                return role
        return None

    def add(self, canonical: str, role: str) -> bool:
        """把标签加入指定角色；已在更高优先级角色时保持不变。返回是否变化。"""
        if not canonical:
            return False
        existing = self.role_of(canonical)
        order = {"seed": 0, "manual": 1, "submission": 2, "expanded": 3}
        if existing is not None:
            return False if order[existing] <= order[role] else self._demote(canonical, role)
        getattr(self, f"{role}_tags").append(canonical)
        return True

    def _demote(self, canonical: str, new_role: str) -> bool:
        """标签从低优先级角色转移到高优先级角色（如 seed 覆盖 expanded）。"""
        for role in self.ROLES:
            tags = getattr(self, f"{role}_tags")
            if canonical in tags and role != new_role:
                tags.remove(canonical)
        getattr(self, f"{new_role}_tags").append(canonical)
        return True

    def remove(self, canonical: str) -> bool:
        changed = False
        for role in self.ROLES:
            tags = getattr(self, f"{role}_tags")
            if canonical in tags:
                tags.remove(canonical)
                changed = True
        return changed

    def all_tags(self) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for role in self.ROLES:
            for t in getattr(self, f"{role}_tags"):
                if t not in seen:
                    seen.add(t)
                    out.append(t)
        return out


def profile_to_dict(profile: InterestProfile) -> dict:
    return {f"{role}_tags": list(getattr(profile, f"{role}_tags"))
            for role in InterestProfile.ROLES}


class ProfileStore:
    """兴趣档案 JSON 持久化（与模型服务、模型配置完全解耦）。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._profile = self._load()

    def _load(self) -> InterestProfile:
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return InterestProfile()
        if not isinstance(data, dict):
            return InterestProfile()

        def tags(key: str) -> list[str]:
            value = data.get(key)
            return [str(t) for t in value] if isinstance(value, list) else []

        return InterestProfile(seed_tags=tags("seed_tags"),
                               manual_tags=tags("manual_tags"),
                               submission_tags=tags("submission_tags"),
                               expanded_tags=tags("expanded_tags"))

    def load(self) -> InterestProfile:
        with self._lock:
            return self._profile

    def save(self, profile: InterestProfile) -> None:
        with self._lock:
            self._profile = profile
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_name(self.path.name + ".tmp")
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump({"version": 1, **profile_to_dict(profile)},
                              f, ensure_ascii=False, indent=1)
                os.replace(tmp, self.path)
            except OSError as exc:
                log.warning("兴趣档案写入失败（仅保留内存）: %s", exc)

    def merge_disk(self) -> InterestProfile:
        """读盘合并（多实例并发写时只增不删）；返回合并后的档案。"""
        with self._lock:
            disk = self._load()
            changed = False
            for role in InterestProfile.ROLES:
                mine = getattr(self._profile, f"{role}_tags")
                for t in getattr(disk, f"{role}_tags"):
                    if t not in mine:
                        mine.append(t)
                        changed = True
            if changed:
                self._persist_locked()
            return self._profile

    def _persist_locked(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"version": 1, **profile_to_dict(self._profile)},
                          f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
        except OSError as exc:
            log.warning("兴趣档案写入失败（仅保留内存）: %s", exc)


def compute_weights(prior_profile: InterestProfile,
                    feedback_rows: list[tuple[int, str, int, list[str], float]],
                    submission_rows: list[tuple]) -> dict[str, float]:
    """确定性权重重算：先验 × 反馈记录 × 补投记录。

    - feedback_rows: (rowid, event_id, value, tags, updated_at)，每事件仅当前值，
      切换/撤销天然不重复累计；反馈作用于事件全部标签，包括尚未入档的
      AI 新标签——未知标签先以 WEIGHT_REF 建立再乘系数（点赞 1.25、
      点踩 0.60），不再被忽略；
    - submission_rows: 漏推补投记录，全部标签统一乘 LIKE_STRONG_FACTOR；
      未入档案的补投标签先以 PRIOR_SUBMISSION 先验建立（首轮 1.44）。
      无论该标签是否已由 MissedSubmissionService 加入 submission 档案，
      同一份记录的计算结果一致；
    - 乘法交换律保证结果与记录顺序无关，可随时重建。
    """
    weights: dict[str, float] = {}
    for role, prior in (("seed", PRIOR_SEED), ("manual", PRIOR_MANUAL),
                        ("submission", PRIOR_SUBMISSION), ("expanded", PRIOR_EXPANDED)):
        for tag in getattr(prior_profile, f"{role}_tags"):
            weights.setdefault(tag, prior)
    for _rowid, _eid, value, tags, _ts in feedback_rows:
        factor = LIKE_FACTOR if value > 0 else DISLIKE_FACTOR
        for tag in tags:
            weights.setdefault(tag, WEIGHT_REF)
            weights[tag] = clamp_weight(weights[tag] * factor)
    for row in submission_rows:
        tags = row[8] if len(row) > 8 else []
        for tag in tags:
            weights.setdefault(tag, PRIOR_SUBMISSION)
            weights[tag] = clamp_weight(weights[tag] * LIKE_STRONG_FACTOR)
    return weights


class PreferenceService:
    """偏好门面：档案 + 权重确定性重算 + 反馈/补投记录读取。

    feedback_source / submissions_source 由调用方注入（返回对应记录列表的
    可调用对象），因此 UI 线程与后台工作线程可各用一份绑定各自 SQLite
    连接的服务实例，共享同一 preferences.json。权重每次重算（先验与反馈
    记录都很小），不存在跨线程缓存失效问题。
    """

    def __init__(self, profile_store: ProfileStore, feedback_source=None,
                 submissions_source=None):
        self.store = profile_store
        self._feedback_source = feedback_source or (lambda: [])
        self._submissions_source = submissions_source or (lambda: [])

    # ---- 档案 ----
    def profile(self) -> InterestProfile:
        return self.store.load()

    def save_profile(self, profile: InterestProfile) -> None:
        self.store.save(profile)

    def add_tags(self, canonical_list: list[str], role: str) -> InterestProfile:
        profile = self.profile()
        for tag in canonical_list:
            profile.add(tag, role)
        self.save_profile(profile)
        return profile

    def remove_tag(self, canonical: str) -> InterestProfile:
        profile = self.profile()
        profile.remove(canonical)
        self.save_profile(profile)
        return profile

    # ---- 权重 ----
    def invalidate(self) -> None:
        """兼容保留：权重无缓存，无需失效。"""

    def weights(self) -> dict[str, float]:
        return compute_weights(
            self.profile(), self._feedback_source(), self._submissions_source())

    # ---- 反馈 ----
    def record_feedback(self, set_feedback_fn, event_id: str, value: int | None,
                        tags: list[str], source: str = "") -> None:
        """经注入的写函数落库一条反馈（切换/撤销语义由存储层保证）。"""
        set_feedback_fn(event_id, value, tags, source)


class PersonalRelevance:
    """标签偏好 → 个性化相关度 R（只影响个人相关度，不改 H/I 与核验）。"""

    def __init__(self, service: PreferenceService):
        self.service = service

    def compute(self, event_tags: list[str], legacy_r: float,
                legacy_enabled: bool) -> tuple[float, dict]:
        """返回 (有效个人相关度, 可解释分量)。

        - 事件标签与个人权重存在任何匹配：effective = R_personal，不再与
          legacy 取优——已形成的个人明确反馈（哪怕多次点踩把权重压到下限）
          不被旧版固定领域 R 覆盖；
        - 完全没有任何个人标签匹配（含无标签事件）：effective 退回旧版固定
          领域评分（仅当对应领域仍在设置中启用时计入）——legacy 仅作冷启动/
          兼容回退，不限制新领域（新领域靠标签偏好独立达到门槛）；
        - R_personal = 100 * min(1, strength * (0.6 + 0.4*coverage))，
          strength 为最匹配头部标签的归一均值（上限 1.5），coverage 为命中标签
          占事件全部标签的比例；多标签优势受头部均值约束，不无限叠加。
        """
        weights = self.service.weights()
        components: dict = {"R_personal": 0.0}
        matched = [(t, weights[t]) for t in (event_tags or [])
                   if weights.get(t, 0.0) > 0]
        r_personal = 0.0
        if matched:
            matched.sort(key=lambda pair: (-pair[1], pair[0]))
            top = matched[:R_TOP_TAGS]
            strength = sum(min(w / WEIGHT_REF, R_STRENGTH_CAP) for _t, w in top) / len(top)
            coverage = len(matched) / max(1, len(event_tags or []))
            r_personal = 100.0 * min(1.0, strength * (R_COVERAGE_LOW + R_COVERAGE_HIGH * coverage))
            components.update({
                "R_personal": round(r_personal, 3),
                "R_matched": [(t, round(w, 3)) for t, w in matched[:6]],
                "R_strength": round(strength, 3),
                "R_coverage": round(coverage, 3),
            })
        legacy_part = float(legacy_r or 0.0) if legacy_enabled else 0.0
        effective = r_personal if matched else legacy_part
        components["R_legacy_used"] = bool(not matched and legacy_part > 0)
        return round(effective, 3), components

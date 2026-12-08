"""ノイズ判定の共通部品（形式に依存しない）。メール以外（PDF・CSV・Excel のブロック）でも使う。

入力は、行やブロックごとの「本文でない確率」（score = 1 - P(本文)）と予測ラベル。出力は 3 段階の判定:
  remove … 消す（確信度が高い）
  flag   … 残して印を付ける（確信度が中間。検索で重みを下げる・目視の対象にする）
  keep   … 残す
しきい値は、評価データで「本文の誤削除を 100 件あたり N 行まで」に抑える値として決める（threshold_for_budget）。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from itertools import groupby
from typing import Mapping, Sequence

REMOVE, FLAG, KEEP = "remove", "flag", "keep"


NO_REMOVE = 1.01
NOISE_LABELS = ("signature", "salutation", "boilerplate", "quote_header", "separator", "greeting", "password")


def checked_threshold(value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not (0 <= value <= 1 or value == NO_REMOVE):
        raise ValueError(f"invalid decision threshold: {value}")
    return value


def _groups(scores, noise):
    pairs = sorted(zip(scores, noise, strict=True), reverse=True)
    for score, group in groupby(pairs, key=lambda pair: pair[0]):
        if not 0 <= score <= 1:
            raise ValueError("invalid probability")
        outcomes = [y for _, y in group]
        yield score, outcomes.count(False), outcomes.count(True)


def _limit(n_docs, budget):
    if n_docs < 0 or not math.isfinite(budget) or budget < 0:
        raise ValueError("invalid body deletion budget")
    return math.floor(budget * n_docs / 100)


@dataclass(frozen=True)
class DecisionPolicy:
    remove_at: float = 0.9
    flag_at: float = 1.01                         # 既定は印を付けない（remove_at 未満はすべて keep）
    remove_at_by_label: Mapping[str, float] = field(default_factory=dict)   # 予測ラベルごとの上書き

    def __post_init__(self) -> None:
        for v in (self.remove_at, self.flag_at, *self.remove_at_by_label.values()):
            checked_threshold(v)

    def threshold(self, label: str) -> float:
        if self.remove_at == NO_REMOVE or label not in NOISE_LABELS:
            return NO_REMOVE
        if self.remove_at_by_label:
            return self.remove_at_by_label.get(label, NO_REMOVE)
        return self.remove_at

    def to_dict(self) -> dict:
        return {"remove_at": self.remove_at, "flag_at": self.flag_at, "remove_at_by_label": dict(self.remove_at_by_label)}

    @classmethod
    def from_dict(cls, d: Mapping | None) -> DecisionPolicy:
        if d is None:
            return cls(NO_REMOVE)
        if not isinstance(d, Mapping) or set(d) != {"remove_at", "flag_at", "remove_at_by_label"}:
            raise ValueError("invalid decision policy fields")
        overrides = d["remove_at_by_label"]
        if not isinstance(overrides, Mapping) or any(k not in NOISE_LABELS for k in overrides):
            raise ValueError("invalid decision policy labels")
        return cls(d["remove_at"], d["flag_at"], dict(overrides))


def decide(score: float, label: str, policy: DecisionPolicy) -> str:
    if not 0 <= score <= 1:
        raise ValueError("invalid probability")
    if score >= policy.threshold(label):
        return REMOVE
    if score >= min(policy.flag_at, policy.threshold(label)):
        return FLAG
    return KEEP


def recall_at_budget(scores: Sequence[float], is_noise: Sequence[bool], n_docs: int,
                     budgets: Sequence[float] = (10, 20)) -> dict[str, float]:
    """本文の誤削除を 100 件あたり b 行に抑えたときの再現率（しきい値を動かして最良の点）。"""
    groups = list(_groups(scores, is_noise))
    total = sum(tp for _, _, tp in groups)
    result = {}
    for budget in budgets:
        remaining = _limit(n_docs, budget)
        found = 0
        for _, fp, tp in groups:
            if fp > remaining:
                break
            remaining -= fp
            found += tp
        result[f"R@{budget:g}"] = found / max(total, 1)
    return result


def threshold_for_budget(scores, is_noise, n_docs, budget):
    groups = list(_groups(scores, is_noise))
    if not any(fp for _, fp, _ in groups):
        return NO_REMOVE
    remaining = _limit(n_docs, budget)
    for score, fp, _ in groups:
        if fp > remaining:
            return NO_REMOVE if score == 1 else math.nextafter(score, math.inf)
        remaining -= fp
    return 0.0


def allocate_label_thresholds(scores, labels, is_noise, n_docs, budget, *, min_support=200, floor=0.5):
    remaining = _limit(n_docs, budget)
    global_threshold = threshold_for_budget(scores, is_noise, n_docs, budget)
    if global_threshold == NO_REMOVE:
        return NO_REMOVE, {}
    rows = {}
    for score, label, noise in zip(scores, labels, is_noise, strict=True):
        rows.setdefault(label, []).append((score, noise))
    pools = {}
    membership = {}
    for label, items in rows.items():
        if label not in NOISE_LABELS or all(noise for _, noise in items):
            continue
        pool = label if len(items) >= min_support else "_pooled"
        membership[label] = pool
        pools.setdefault(pool, []).extend(items)
    pending = {}
    for pool, items in pools.items():
        groups = _groups(*zip(*items))
        pending[pool] = [(score, fp, tp) for score, fp, tp in groups if score >= floor]
    thresholds = dict.fromkeys(pools, NO_REMOVE)
    while True:
        choices = [(tp / max(1, fp), -fp, pool) for pool, groups in pending.items()
                   if groups for _, fp, tp in groups[:1] if fp <= remaining]
        if not choices:
            break
        _, _, pool = max(choices)
        score, fp, _ = pending[pool].pop(0)
        remaining -= fp
        thresholds[pool] = score
    return max(floor, global_threshold), {lab: thresholds[membership[lab]] if lab in membership else NO_REMOVE
                                          for lab in rows}


def conformal_body_threshold(body_scores: Sequence[float], alpha: float) -> float:
    if not 0 <= alpha <= 1 or any(not 0 <= s <= 1 for s in body_scores):
        raise ValueError("invalid conformal calibration input")
    values = sorted(body_scores)
    k = math.ceil((len(values) + 1) * (1 - alpha))
    if not values or k > len(values):
        return NO_REMOVE
    if k <= 0:
        return 0.0
    return NO_REMOVE if values[k-1] == 1 else math.nextafter(values[k-1], math.inf)

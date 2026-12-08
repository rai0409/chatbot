"""データに合わせて自動で調整する部品（形式に依存しない。メール・PDF・CSV のノイズ判定で共通に使う）。

1. 規則の自己点検（audit_rules）: 正解のある行で、強制規則ごとの適合率を測る。「適合率が目標を下回る」と
   統計的に言えるとき（Wilson の上側の限界が目標未満）だけ、その規則を止める。証拠が足りない規則は止めない。
2. ハイパーパラメータの探索（successive_halving）: 候補を無作為に選び、交差検証の分割を 1 つずつ足しながら
   評価して、下位を早めに捨てる。既定の設定を候補に含める。
3. 対象データでの校正（calibrate_scores）: 対象データのラベルから、本文誤削除の予算を目標とするしきい値を
   分割コンフォーマル方式（有限標本の補正つき）で求める。学習し直さずに、しきい値だけを対象に合わせる。
"""

from __future__ import annotations

import math
import random
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

try:
    from rag_core.noise_decision import (DecisionPolicy, allocate_label_thresholds, conformal_body_threshold,
                                         threshold_for_budget)
except ImportError:   # rag_core/ のスクリプトから読むとき
    from noise_decision import (DecisionPolicy, allocate_label_thresholds,  # type: ignore[no-redef]
                                conformal_body_threshold, threshold_for_budget)


# ---------------------------------------------------------------- 1. 規則の自己点検
def wilson_interval(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return 0.0, 1.0
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, c - h), min(1.0, c + h)


@dataclass(frozen=True)
class RuleAudit:
    rule: str
    hits: int
    correct: int
    precision: float
    lower: float
    upper: float
    enabled: bool

    def to_dict(self) -> dict:
        return {"hits": self.hits, "correct": self.correct, "precision": round(self.precision, 4),
                "lower": round(self.lower, 4), "upper": round(self.upper, 4), "enabled": self.enabled}


def audit_rules(hits: Sequence[str], is_noise: Sequence[bool], *, min_precision: float = 0.98,
                min_hits: int = 10, exempt: Sequence[str] = ()) -> dict[str, RuleAudit]:
    """hits: 行ごとに当たった強制規則の名前（当たらなければ空文字）。is_noise: その行が本当に消してよい行か。
    min_hits 件未満の規則は判断しない（正解のラベルの誤り 1 件で、良い規則を止めないため）。
    exempt: 点検しない規則（正解の付け方と関係なく消すと決めている、運用上の規則）。"""
    n: dict[str, int] = {}
    k: dict[str, int] = {}
    for rule, y in zip(hits, is_noise):
        if not rule or rule in exempt:
            continue
        n[rule] = n.get(rule, 0) + 1
        k[rule] = k.get(rule, 0) + int(bool(y))
    out = {}
    for rule in sorted(n):
        lo, hi = wilson_interval(k[rule], n[rule])
        out[rule] = RuleAudit(rule, n[rule], k[rule], k[rule] / n[rule], lo, hi,
                              enabled=n[rule] < min_hits or hi >= min_precision)
    return out


# ---------------------------------------------------------------- 2. ハイパーパラメータの探索
def sample_candidates(space: Mapping[str, Sequence[Any]], n: int, *, seed: int,
                      default: Mapping[str, Any] | None = None) -> list[dict]:
    rng = random.Random(seed)
    seen, out = set(), []
    if default is not None:
        out.append(dict(default))
        seen.add(tuple(sorted(default.items())))
    tries = 0
    while len(out) < n and tries < n * 50:
        tries += 1
        c = {k: rng.choice(list(v)) for k, v in space.items()}
        key = tuple(sorted(c.items()))
        if key not in seen:
            seen.add(key)
            out.append(c)
    return out


def successive_halving(candidates: Sequence[dict], score: Callable[[dict, int], float], n_folds: int, *,
                       keep: float = 0.5, time_budget: float | None = None, log: Callable[[str], None] | None = None
                       ) -> tuple[dict, list[dict]]:
    """score(候補, 分割の番号) は、その分割の検証の値（大きいほど良い）。分割を 1 つ評価するごとに、平均の上位
    keep の割合だけ残す。time_budget（秒）を超えたら、その時点の最良を返す。返り値: (最良の候補, 記録)"""
    t0 = time.time()
    alive = list(range(len(candidates)))
    totals = [0.0] * len(candidates)
    done = [0] * len(candidates)
    for f in range(n_folds):
        if f > 0 and time_budget is not None and time.time() - t0 > time_budget:
            break
        for i in alive:
            totals[i] += score(candidates[i], f)
            done[i] += 1
        alive.sort(key=lambda i: -totals[i] / done[i])
        if log:
            log(f"  探索: 分割 {f + 1}/{n_folds}・候補 {len(alive)}・最良 {totals[alive[0]] / done[alive[0]]:.4f}")
        if f + 1 < n_folds:
            alive = alive[:max(1, math.ceil(len(alive) * keep))]
    best = max(alive, key=lambda i: totals[i] / done[i])
    record = [{"params": candidates[i], "folds": done[i], "mean": round(totals[i] / done[i], 4) if done[i] else None}
              for i in range(len(candidates))]
    return candidates[best], record


# ---------------------------------------------------------------- 3. 対象データでの校正
def calibrate_scores(scores: Sequence[float], labels: Sequence[str], is_noise: Sequence[bool], n_docs: int, *,
                     budget: float, flag_budget: float, per_label: bool = False,
                     conformal: bool = False) -> DecisionPolicy:
    """しきい値の方針を決める。conformal=True は、少数の対象データ向け（本文の行の誤除去率の目標に基づき、
    有限標本の補正つきでしきい値を求める）。False は、学習データの交差検証の値向け（予算ちょうどまで使う）。"""
    if len(scores) != len(labels) or len(labels) != len(is_noise):
        raise ValueError("inconsistent calibration row counts")
    if not all(math.isfinite(b) and b >= 0 for b in (budget, flag_budget)) or n_docs < 0:
        raise ValueError("invalid calibration budget")
    if any(not 0 <= s <= 1 for s in scores):
        raise ValueError("invalid calibration probability")
    body = [s for s, y in zip(scores, is_noise) if not y]
    n_body = max(len(body), 1)
    if conformal:
        remove_at = conformal_body_threshold(body, alpha=min(1.0, budget * n_docs / 100 / n_body))
        flag_at = conformal_body_threshold(body, alpha=min(1.0, flag_budget * n_docs / 100 / n_body))
    else:
        remove_at = threshold_for_budget(scores, is_noise, n_docs, budget)
        flag_at = threshold_for_budget(scores, is_noise, n_docs, flag_budget)
    remove_at = max(remove_at, 0.5)
    if per_label and not conformal:
        default, by_label = allocate_label_thresholds(scores, labels, is_noise, n_docs, budget)
        lo = min([default, *by_label.values()])
        return DecisionPolicy(remove_at=default, flag_at=min(max(flag_at, 0.5), lo), remove_at_by_label=by_label)
    calibrated = {label: remove_at for label, y in zip(labels, is_noise) if not y}
    return DecisionPolicy(remove_at=remove_at, flag_at=min(max(flag_at, 0.5), remove_at),
                          remove_at_by_label=calibrated)

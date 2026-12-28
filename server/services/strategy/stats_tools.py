"""stats_tools.py - 统计工具（P1-⑤，2026-12-27）

为什么自己写
------------
多重检验校正要先有每个因子的 p 值。本仓没有 scipy（也不打算为此装第三方依赖），
所以这里实现两条标准公式：

· Student-t 双尾 p 值：p = I_{df/(df+t^2)}(df/2, 1/2)（正则化不完全 Beta 函数），
  用 Numerical Recipes 的连分式展开算。
· Benjamini-Hochberg FDR 校正：把 m 个 p 值升序排，i 位的 q 值 = min_{j>=i} (m/j * p_j)，
  q 值单调化后与 0.05 / 0.10 比较即得"在 FDR=5% 下显著"的因子集合。

**用途**：因子体检面板的"多重检验"板块。看了 14 个因子就按 14 个校正，
避免"总有一个因子看起来显著"的假阳性（这正是权重学习被下线那次的教训）。
"""
from __future__ import annotations

import math
from typing import Dict, List, Optional, Sequence

_BETA_EPS = 3.0e-7
_BETA_FPMIN = 1.0e-30


def _betacf(a: float, b: float, x: float) -> float:
    """不完全 Beta 函数的连分式展开（Numerical Recipes）。"""
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < _BETA_FPMIN:
        d = _BETA_FPMIN
    d = 1.0 / d
    h = d
    for m in range(1, 200):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < _BETA_FPMIN:
            d = _BETA_FPMIN
        c = 1.0 + aa / c
        if abs(c) < _BETA_FPMIN:
            c = _BETA_FPMIN
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < _BETA_FPMIN:
            d = _BETA_FPMIN
        c = 1.0 + aa / c
        if abs(c) < _BETA_FPMIN:
            c = _BETA_FPMIN
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < _BETA_EPS:
            break
    return h


def betai(a: float, b: float, x: float) -> float:
    """正则化不完全 Beta 函数 I_x(a, b)。"""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    lbeta = (math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
             + a * math.log(x) + b * math.log(1.0 - x))
    if x < (a + 1.0) / (a + b + 2.0):
        return math.exp(lbeta) * _betacf(a, b, x) / a
    return 1.0 - math.exp(lbeta) * _betacf(b, a, 1.0 - x) / b


def t_sf_two_sided(t: float, df: float) -> float:
    """t 分布双尾 p 值。df<=0 或 t 非数返回 None。"""
    try:
        tv = float(t)
        dv = float(df)
    except (TypeError, ValueError):
        return None
    if dv <= 0 or not math.isfinite(tv):
        return None
    x = dv / (dv + tv * tv)
    p = betai(dv / 2.0, 0.5, x)
    return max(0.0, min(1.0, p))


def mean_t_stat(ic_mean: float, ic_std: float, n: int) -> Optional[float]:
    """IC 均值的 t 统计：mean / (std / sqrt(n))。std=0 或 n<2 返回 None。"""
    try:
        m = float(ic_mean)
        s = float(ic_std)
        k = int(n)
    except (TypeError, ValueError):
        return None
    if k < 2 or s <= 0:
        return None
    return m / (s / math.sqrt(k))


def benjamini_hochberg(pvals: Dict[str, Optional[float]]) -> Dict[str, Optional[float]]:
    """BH-FDR 校正：输入 {名字: p}，返回 {名字: q}（q 已单调化，缺失的给 None）。"""
    items = [(k, v) for k, v in pvals.items() if v is not None]
    m = len(items)
    if m == 0:
        return {k: None for k in pvals}
    items.sort(key=lambda kv: kv[1])
    out: Dict[str, Optional[float]] = {k: None for k in pvals}
    prev = 1.0
    for i in range(m - 1, -1, -1):
        key, p = items[i]
        q = min(prev, p * m / float(i + 1))
        q = max(0.0, min(1.0, q))
        out[key] = round(q, 6)
        prev = q
    return out


def bonferroni_threshold(m: int, alpha: float = 0.05) -> float:
    """Bonferroni 阈值：alpha / m。"""
    return alpha / max(1, int(m))

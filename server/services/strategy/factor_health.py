"""factor_health.py - 因子评价体检面板后端（P0-③ 2026-12-27）

背景（2026-12-27 审计实证）：因子体系有四个“看不见的洞”：
  ① IC 覆盖率 10/13：13 个评分因子里只有 10 个在 strategy_predict_records 有列；
     rps / fundamental / smart_money 三个从来没落过库 → IC 引擎根本评不到它们，
     权重学习对它们只能记一句“非数据库因子”。
  ② 权重塔边：线上 13 行权重有 6 个钉在地板(0.3)/顶盖(2.0)，top3 占 49.6%，
     权重学习已经没有调节能力，但没有任何告警。
  ③ 没有因子相关性矩阵：高度相关的因子在加权合成里被重复计权。
  ④ 没有 IC decay：只看 1 日 IC，不知道一个因子到底管几天——短线系统里这一条最要命。

本模块**只读**：不改权重、不改评分、不改任何线上行为。
所有结论都带样本量与截面日数；样本不足时明确写“不可评”，不拿薄样本充数。
"""
from typing import Dict, List, Optional, Tuple

from services.strategy.factor_ic import (FACTOR_COLUMNS, IC_MIN_CROSS_SECTION,
                                         IC_MIN_DAYS, compute_factor_ic_stats,
                                         dedupe_by_anchor, spearman_corr)
from services.strategy.stats_tools import (benjamini_hochberg, bonferroni_threshold,
                                          mean_t_stat, t_sf_two_sided)
from services.support.quiet import swallow as _quiet_swallow

# 评分因子（13 个）→ 落库列。fundamental 拆两列（roe / yoy），体检面板按列展示。
FACTOR_OF_COLUMN = {
    'outer_ratio': 'outer_ratio',
    'volume_ratio': 'volume_ratio',
    'turnover_rate': 'turnover_rate',
    'change_percent': 'change_percent',
    'weibi': 'weibi',
    'avg_price_deviation': 'avg_price_deviation',
    'amplitude': 'amplitude',
    'position': 'position',
    'main_capital_inflow': 'main_capital_inflow',
    'holder_structure': 'holder_structure',
    'rps': 'rps',
    'fundamental_roe': 'fundamental',
    'fundamental_yoy': 'fundamental',
    'smart_money_net_amt': 'smart_money',
}

# 权重地板/顶盖（与 factor_ic.WEIGHT_MIN / WEIGHT_MAX 同口径）
WEIGHT_FLOOR = 0.3
WEIGHT_CEIL = 2.0

# IC decay 的前向周期（交易日）
DECAY_HORIZONS = (1, 3, 5, 10)


def _bare(symbol: str) -> str:
    s = (symbol or '').lower()
    return s[-6:] if len(s) > 6 else s


def _load_rows(days: int) -> List[Dict]:
    """读取窗口内已核验的预测行（已按锚定交易日 + symbol 去重）。"""
    from db.database import get_db_conn
    conn = get_db_conn()
    try:
        cursor = conn.cursor()
        cursor.execute(
            f"""SELECT predict_date, anchor_date, symbol, actual_change, market_change,
                       {', '.join(FACTOR_COLUMNS)}
                FROM strategy_predict_records
                WHERE verified = 1 AND COALESCE(anchor_date, predict_date) >= date('now', '-{int(days)} days')
                ORDER BY predict_date DESC"""
        )
        rows = [dict(r) for r in cursor.fetchall()]
    finally:
        conn.close()
    return dedupe_by_anchor(rows)


def _coverage(rows: List[Dict], ic_stats: Dict[str, Dict]) -> List[Dict]:
    """IC 覆盖率：每个因子列的落库情况 + 可评性。"""
    total = len(rows)
    out = []
    for col in FACTOR_COLUMNS:
        present = 0
        nonzero = 0
        for r in rows:
            v = r.get(col)
            if v is None or v == '':
                continue
            present += 1
            try:
                if float(v) != 0:
                    nonzero += 1
            except (TypeError, ValueError):
                _quiet_swallow('services.strategy.factor_health', '_coverage')
        st = ic_stats.get(col) or {}
        out.append({
            'column': col,
            'factor': FACTOR_OF_COLUMN.get(col, col),
            'samples': total,
            'stored': present,
            'storedRate': round(present / total * 100, 2) if total else 0.0,
            'nonZero': nonzero,
            'nonZeroRate': round(nonzero / total * 100, 2) if total else 0.0,
            'crossSections': st.get('n_days', 0),
            'icMean': st.get('ic_mean'),
            'icIr': st.get('ic_ir'),
            'icPositiveRatio': st.get('ic_positive_ratio'),
            'evaluable': bool(st),
            # 复查修正：不可评的门槛是“截面日数 < IC_MIN_DAYS（5 天）”，
            # 原来错把截面样本数 IC_MIN_CROSS_SECTION（10 只）当“天数”写进文案。
            'note': '' if st else '截面日不足（少于 %d 天）或无有效样本，不可评' % IC_MIN_DAYS,
        })
    return out


def _weight_collapse() -> Dict:
    """权重塔边告警。"""
    from db.database import load_strategy_factor_weights
    weights = load_strategy_factor_weights()
    items = []
    for name, data in weights.items():
        w = float(data.get('weight') or 0)
        if abs(w - WEIGHT_FLOOR) < 1e-9:
            state = 'floor'
        elif abs(w - WEIGHT_CEIL) < 1e-9:
            state = 'ceil'
        else:
            state = 'normal'
        items.append({
            'factor': name,
            'weight': round(w, 4),
            'state': state,
            'accuracy': data.get('accuracy'),
            'sampleCount': data.get('sample_count'),
            'correctCount': data.get('correct_count'),
        })
    items.sort(key=lambda x: -x['weight'])
    total = sum(x['weight'] for x in items) or 1.0
    top3 = sum(x['weight'] for x in items[:3]) / total * 100
    return {
        'items': items,
        'floorCount': sum(1 for x in items if x['state'] == 'floor'),
        'ceilCount': sum(1 for x in items if x['state'] == 'ceil'),
        'pinnedCount': sum(1 for x in items if x['state'] != 'normal'),
        'top3Share': round(top3, 2),
        'floor': WEIGHT_FLOOR,
        'ceil': WEIGHT_CEIL,
    }


def _correlation(rows: List[Dict], min_cross: int = IC_MIN_CROSS_SECTION) -> Dict:
    """因子相关性矩阵：按截面日逐日算 Spearman，再平均。"""
    by_date: Dict[str, List[Dict]] = {}
    for r in rows:
        d = r.get('anchor_date') or r.get('predict_date')
        if d:
            by_date.setdefault(d, []).append(r)
    days = sorted(by_date.keys())
    cols = [c for c in FACTOR_COLUMNS]
    pairs: Dict[Tuple[str, str], List[float]] = {}
    for d in days:
        g = by_date[d]
        if len(g) < min_cross:
            continue
        for i in range(len(cols)):
            for j in range(i + 1, len(cols)):
                a, b = cols[i], cols[j]
                xs, ys = [], []
                for r in g:
                    va, vb = r.get(a), r.get(b)
                    if va is None or vb is None:
                        continue
                    try:
                        xs.append(float(va))
                        ys.append(float(vb))
                    except (TypeError, ValueError):
                        continue
                if len(xs) < min_cross:
                    continue
                c = spearman_corr(xs, ys)
                if c is not None:
                    pairs.setdefault((a, b), []).append(c)
    matrix = {}
    high = []
    for (a, b), vals in pairs.items():
        avg = round(sum(vals) / len(vals), 4)
        matrix[f'{a}|{b}'] = {'corr': avg, 'days': len(vals)}
        if abs(avg) >= 0.6:
            high.append({'a': a, 'b': b, 'corr': avg, 'days': len(vals)})
    high.sort(key=lambda x: -abs(x['corr']))
    return {'matrix': matrix, 'highPairs': high[:20], 'crossSectionDays': len(days),
            'note': '只算截面日 ≥ %d 只的日子；|corr| ≥ 0.6 的对子被重复计权' % min_cross}


def _fwd_ret(series, d, h):
    """锚定日 d 起 h 根 bar 的前向收益（%）。纯函数，便于回归自测。

    复查修正（2026-12-27）：原 `_fwd` 里写的是 `if not series or d not in series: return None`，
    而 series 是 [(date, close), ...] 元组列表，`d not in series`（str in list[tuple]）恒为 True
    → `_fwd` 恒返回 None → `_forward_returns` 恒空 → IC decay 整个板块恒空。
    正确做法：逐项比对日期；找不到锚定日时退到“锚定日之前最后一根”做基准。
    """
    if not series:
        return None
    idx = None
    for i, (dd, _c) in enumerate(series):
        if dd == d:
            idx = i
            break
    if idx is None:
        after = [i for i, (dd, _c) in enumerate(series) if dd > d]
        if not after:
            return None
        idx = after[0] - 1
        if idx < 0:
            return None
    j = idx + h
    if j >= len(series):
        return None
    d0, c0 = series[idx]
    d1, c1 = series[j]
    if not c0:
        return None
    return (c1 / c0 - 1) * 100


def _forward_returns(rows: List[Dict], horizons=DECAY_HORIZONS) -> Dict:
    """用本地日K 算前向收盰（超额，剔除大盘 beta）。"""
    try:
        from services.data.kline_history import get_engine
        engine = get_engine()
        latest, closes = engine.load_recent_closes(60)
    except Exception:
        return {}
    if not closes:
        return {}
    # 指数上次收盘（用于剔 beta）
    bench: Dict[str, List[Tuple[str, float]]] = {}
    try:
        from db.database import get_db_conn
        conn = get_db_conn()
        try:
            cur = conn.cursor()
            cur.execute("SELECT date, close FROM index_daily WHERE symbol='sh000001' ORDER BY date")
            bench['sh000001'] = [(r[0], float(r[1])) for r in cur.fetchall() if r[1] is not None]
        finally:
            conn.close()
    except Exception:
        _quiet_swallow('services.strategy.factor_health', '_forward_returns')

    def _fwd(series, d, h):
        return _fwd_ret(series, d, h)

    out: Dict[str, List[float]] = {}
    for r in rows:
        d = r.get('anchor_date') or r.get('predict_date')
        sym = _bare(r.get('symbol') or '')
        series = closes.get(sym)
        if not series or not d:
            continue
        for h in horizons:
            f = _fwd(series, d, h)
            if f is None:
                continue
            b = _fwd(bench.get('sh000001') or [], d, h)
            exc = f - (b if b is not None else 0.0)
            out.setdefault(f'{d}|{sym}|{h}', []).append(exc)
    return out


def _ic_decay(rows: List[Dict], horizons=DECAY_HORIZONS, min_cross: int = IC_MIN_CROSS_SECTION) -> Dict:
    """IC decay：因子对 1/3/5/10 日前向超额收盰的 Rank IC。"""
    fwd = _forward_returns(rows, horizons)
    if not fwd:
        return {'items': [], 'note': '本地日K 不可用，IC decay 无法算'}
    by_date: Dict[str, List[Dict]] = {}
    for r in rows:
        d = r.get('anchor_date') or r.get('predict_date')
        sym = _bare(r.get('symbol') or '')
        if not d or not sym:
            continue
        by_date.setdefault(d, []).append(r)
    items = []
    for col in FACTOR_COLUMNS:
        per_h = {}
        for h in horizons:
            series = []
            for d, g in sorted(by_date.items()):
                xs, ys = [], []
                for r in g:
                    key = f'{d}|{_bare(r.get("symbol") or "")}|{h}'
                    vals = fwd.get(key)
                    if not vals:
                        continue
                    v = r.get(col)
                    if v is None:
                        continue
                    try:
                        xs.append(float(v))
                    except (TypeError, ValueError):
                        continue
                    ys.append(vals[0])
                if len(xs) < min_cross:
                    continue
                ic = spearman_corr(xs, ys)
                if ic is not None:
                    series.append(ic)
            if len(series) >= 3:
                n = len(series)
                mu = sum(series) / n
                sd = (sum((x - mu) ** 2 for x in series) / n) ** 0.5
                per_h[str(h)] = {
                    'icMean': round(mu, 4),
                    'icStd': round(sd, 4),
                    'icIr': round(mu / sd, 4) if sd > 0 else 0.0,
                    'days': n,
                }
            else:
                per_h[str(h)] = {'icMean': None, 'icStd': None, 'icIr': None, 'days': len(series),
                                 'note': '截面日不足 3 天，不可评'}
        items.append({'column': col, 'factor': FACTOR_OF_COLUMN.get(col, col), 'horizons': per_h})
    return {'items': items,
            'note': '前向超额收盰口径（剔除上证指数 beta），每日截面 ≥ %d 只才算' % min_cross}



def _multiple_testing(ic_stats: Dict[str, Dict], alpha: float = 0.05) -> Dict:
    """多重检验校正（P1-⑤，2026-12-27）：看了 N 个因子就按 N 校正。

    做法：每个因子用 IC 均值的 t 统计算双尾 p 值（df=截面日数），
    再用 Benjamini-Hochberg 做 FDR 校正得 q 值；Bonferroni 阈值只作参考对照。
    """
    tstats: Dict[str, Optional[float]] = {}
    pvals: Dict[str, Optional[float]] = {}
    for factor, st in (ic_stats or {}).items():
        t = mean_t_stat(st.get('ic_mean'), st.get('ic_std'), st.get('n_days'))
        tstats[factor] = t
        pvals[factor] = t_sf_two_sided(t, st.get('n_days')) if t is not None else None
    qvals = benjamini_hochberg(pvals)
    tested = len([v for v in pvals.values() if v is not None])
    items = []
    for factor in sorted(pvals):
        st = (ic_stats or {}).get(factor) or {}
        items.append({
            'factor': factor,
            'icMean': st.get('ic_mean'),
            'icStd': st.get('ic_std'),
            'nDays': st.get('n_days'),
            't': None if tstats.get(factor) is None else round(tstats[factor], 4),
            'p': pvals.get(factor),
            'q': qvals.get(factor),
        })
    survivors = [i['factor'] for i in items
                 if i.get('q') is not None and i['q'] <= alpha]
    bonf = bonferroni_threshold(tested, alpha)
    bonf_survivors = [i['factor'] for i in items
                      if i.get('p') is not None and i['p'] <= bonf]
    note = ('校正后没有任何因子通过 FDR=%.0f%%（m=%d）：**这些因子都不许单独动权重**'
            % (alpha * 100, tested)) if not survivors else (
           '通过 FDR=%.0f%% 校正的因子：%s（仍须再过前向样本与用户拍板才能动权重）'
           % (alpha * 100, '、'.join(survivors)))
    return {
        'items': items,
        'testedFactors': tested,
        'alpha': alpha,
        'bonferroniThreshold': round(bonf, 6),
        'survivorsFdr': survivors,
        'survivorsBonferroni': bonf_survivors,
        'note': note,
    }

def build_factor_health(days: int = 90) -> Dict:
    """因子评价体检面板（只读）。"""
    rows = _load_rows(days)
    ic_stats = compute_factor_ic_stats(rows) if rows else {}
    return {
        'windowDays': days,
        'rows': len(rows),
        'crossSectionDays': len({(r.get('anchor_date') or r.get('predict_date')) for r in rows}),
        'icCoverage': _coverage(rows, ic_stats),
        'weightCollapse': _weight_collapse(),
        'correlation': _correlation(rows),
        'icDecay': _ic_decay(rows),
        'multipleTesting': _multiple_testing(ic_stats),
        'generatedAt': __import__('datetime').datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
    }

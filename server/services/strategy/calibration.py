"""calibration.py - 分数→胜率校准（P1-①，2026-12-27）

为什么要有它
------------
2026-11-04 的分层回放已经给出结论：**分数没有区分度**（60~69 段 −1.03%、70~79 段 −0.92%，
统计上与零无差异）。既然"分高=更准"这件事没有被验证过，主链就不该让用户以为它成立。
本模块把"某个分数段到底赢多少"变成**可查的数字**，让分数与胜率之间第一次对上账。

口径（全部只读，不改任何评分/门槛/下单）
--------------------------------------
· 数据源：strategy_predict_records 里 **verified=1 且 actual_change 非空** 的行
  （扫描出来的全部打分样本，不只是推荐那 3 只，所以分数段覆盖更全）。
· 去重：按 (anchor_date, symbol) 只留一条（周末批次与周五那批是同一份收盘预测，
  不去重会把它们当成两个样本）。
· 胜率口径：actual_change > 0 记为"对"；均值口径用 actual_change（次日涨跌幅，%）。
· 分段：0-59 / 60-69 / 70-79 / 80-89 / 90-100，段内不足 MIN_BUCKET_N 只报数不报胜率。
· 单调性：段胜率是否随分数单调上升（严格单调记 True；只升不降记 weak）。

**它不做的事**：不改 score、不改阈值、不改推荐排序、不下单。
主链只用它给每条推荐挂一个**解释性字段**（该分数段的历史胜率与样本量），
由 RECOMMEND_CALIBRATION_ENABLED 控制（默认开，纯展示，失败只少一个字段）。
"""
from __future__ import annotations

import time
from typing import Dict, List, Optional, Tuple

from services.support.quiet import swallow as _quiet_swallow

# 分段边界（左闭右开，最后一段闭合）
BUCKETS: Tuple[Tuple[str, float, float], ...] = (
    ('0-59', 0.0, 60.0),
    ('60-69', 60.0, 70.0),
    ('70-79', 70.0, 80.0),
    ('80-89', 80.0, 90.0),
    ('90-100', 90.0, 100.01),
)

MIN_BUCKET_N = 20        # 段内样本不足 20 条不报胜率（只报 n）
MIN_TOTAL_N = 50         # 总样本不足 50 条整条曲线不报（避免拿 5 个样本讲胜率）
CACHE_TTL_SEC = 1800     # 曲线缓存 30 分钟

_CACHE: Dict[str, object] = {'at': 0.0, 'data': None, 'key': None}


def bucket_of(score) -> Optional[str]:
    """分数落在哪一段；不是数字返回 None。"""
    try:
        v = float(score)
    except (TypeError, ValueError):
        return None
    for label, lo, hi in BUCKETS:
        if lo <= v < hi:
            return label
    return None


def _dedupe(rows: List[Dict]) -> List[Dict]:
    """按 (anchor_date, symbol) 去重，保留 predict_date 最新的一条。"""
    best: Dict[Tuple[str, str], Dict] = {}
    for r in rows:
        key = (str(r.get('anchor_date') or r.get('predict_date') or ''),
               str(r.get('symbol') or '').lower())
        cur = best.get(key)
        if cur is None or str(r.get('predict_date') or '') > str(cur.get('predict_date') or ''):
            best[key] = r
    return list(best.values())


def calibration_curve(rows: List[Dict]) -> Dict:
    """纯函数：输入 [{score, actual_change, ...}]，输出分段胜率曲线。"""
    clean = []
    for r in rows or []:
        try:
            sc = float(r.get('score'))
            ac = float(r.get('actual_change'))
        except (TypeError, ValueError):
            continue
        clean.append((sc, ac))
    total = len(clean)
    out = {'total': total, 'buckets': [], 'winRate': None,
           'meanRet': None, 'monotonic': None, 'note': ''}
    if total == 0:
        out['note'] = '没有可用样本（verified=1 且 actual_change 非空）'
        return out
    if total < MIN_TOTAL_N:
        out['note'] = '总样本 %d < %d，只报数不报胜率' % (total, MIN_TOTAL_N)
    wins = sum(1 for _, ac in clean if ac > 0)
    out['winRate'] = round(wins * 100.0 / total, 2)
    out['meanRet'] = round(sum(ac for _, ac in clean) / total, 3)
    per = {label: [] for label, _, _ in BUCKETS}
    for sc, ac in clean:
        lb = bucket_of(sc)
        if lb:
            per[lb].append(ac)
    for label, _, _ in BUCKETS:
        vals = per[label]
        item = {'label': label, 'n': len(vals)}
        if len(vals) >= MIN_BUCKET_N:
            w = sum(1 for v in vals if v > 0)
            item['winRate'] = round(w * 100.0 / len(vals), 2)
            item['meanRet'] = round(sum(vals) / len(vals), 3)
        else:
            item['winRate'] = None
            item['meanRet'] = None
        out['buckets'].append(item)
    seq = [b['winRate'] for b in out['buckets'] if b.get('winRate') is not None]
    if len(seq) >= 2:
        strict = all(seq[i] < seq[i + 1] for i in range(len(seq) - 1))
        weak = all(seq[i] <= seq[i + 1] for i in range(len(seq) - 1))
        out['monotonic'] = True if strict else ('weak' if weak else False)
    if not out['note']:
        if out['monotonic'] is True:
            out['note'] = '分数越高胜率越高（严格单调）'
        elif out['monotonic'] == 'weak':
            out['note'] = '分数越高胜率越高（仅不降）'
        else:
            out['note'] = '分数与胜率不单调（与 11-04 分层回放一致）'
        # 复查修正（2026-12-27）：monotonic 只看胜率，不看均值。实测 180 天各段 meanRet
        # 全为负且越高分越负（-0.20% → -0.26% → -0.27%）——只写“分数越高胜率越高”
        # 会让读者以为高分能赚钱，必须把均值方向一并说清。
        _rets = [b['meanRet'] for b in out['buckets'] if b.get('meanRet') is not None]
        if _rets and all(r < 0 for r in _rets):
            out['note'] += '；但各段次日均值全为负（分越高亏得越多）——胜率≠赚钱，不能当作买入依据'
        elif len(_rets) >= 2 and _rets[-1] < _rets[0] and out['monotonic']:
            out['note'] += '；但各段次日均值随分数下降（胜率高≠赚得多），需结合均值看'
    return out


def _load_rows(days: int = 180, limit: int = 5000) -> List[Dict]:
    """只读取已核验行。取不到就返回空列表（上层按没数据处理）。"""
    try:
        from db.database import get_db_conn
        conn = get_db_conn()
        cur = conn.cursor()
        cur.execute(
            """SELECT predict_date, COALESCE(anchor_date, predict_date) AS anchor_date, symbol, score, actual_change
               FROM strategy_predict_records
               WHERE verified = 1 AND actual_change IS NOT NULL
                 AND COALESCE(anchor_date, predict_date) >= date('now', ?)
               ORDER BY predict_date DESC LIMIT ?""",
            ('-%d days' % int(days), int(limit)))
        rows = [dict(r) for r in cur.fetchall()]
        try:
            conn.close()
        except Exception:
            _quiet_swallow('services.strategy.calibration', 'close_conn')
        return rows
    except Exception:
        _quiet_swallow('services.strategy.calibration', '_load_rows')
        return []


def get_calibration(days: int = 180, force: bool = False) -> Dict:
    """取校准曲线（带 30 分钟缓存）。数据源只读。"""
    key = int(days)
    now = time.time()
    if (not force and _CACHE['key'] == key and _CACHE['data'] is not None
            and now - float(_CACHE['at']) < CACHE_TTL_SEC):
        return dict(_CACHE['data'])  # type: ignore[arg-type]
    rows = _dedupe(_load_rows(days=key))
    curve = calibration_curve(rows)
    curve['windowDays'] = key
    curve['asOf'] = time.strftime('%Y-%m-%d %H:%M:%S')
    _CACHE['at'] = now
    _CACHE['data'] = curve
    _CACHE['key'] = key
    return dict(curve)


def lookup(score, curve: Optional[Dict] = None) -> Dict:
    """查某个分数所在段的（胜率, 样本量, 段名）。查不到返回空字典。"""
    c = curve if curve is not None else get_calibration()
    label = bucket_of(score)
    if not label:
        return {}
    for b in (c.get('buckets') or []):
        if b.get('label') == label:
            return {'bucket': label, 'n': b.get('n'), 'winRate': b.get('winRate'),
                    'meanRet': b.get('meanRet')}
    return {}


def enrich_items(items: List[Dict], curve: Optional[Dict] = None) -> List[Dict]:
    """给推荐条目挂校准字段（纯解释性，不改 score / 排序 / 门槛）。

    挂了三个字段：calibBucket / calibWinRate / calibN。
    样本不足或查不到时不挂（缺字段 = 没数据，不编 0）。
    """
    c = curve if curve is not None else get_calibration()
    for it in items or []:
        info = lookup(it.get('score'), c)
        if not info or info.get('winRate') is None:
            continue
        it['calibBucket'] = info['bucket']
        it['calibWinRate'] = info['winRate']
        it['calibN'] = info['n']
    return items

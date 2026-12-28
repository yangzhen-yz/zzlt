"""weight_shadow.py - 权重学习影子：滞后一天 A/B 对照（P1-④，2026-12-27）

问题
----
权重学习这条回路从 2026-09-04 起就是"影子"（FACTOR_WEIGHT_LEARNING_ENABLED=False），
**注（2026-12-27 核清）**：这个开关**不是关的**——2026-11-24 用户拍板把
FACTOR_WEIGHT_LEARNING_ENABLED 翻成 True，auto_optimizer 从此持续改写线上 13 因子权重
（最近一次 2026-12-25 15:20:06）。现在的坏处是：**没人知道开着到底有没有用**——
学习结果只打一行日志，没有可比的前后对照，所以它能不能一直开着也没法判断。

本模块补上那个对照，做法是**滞后一天**：
  · 训练集 = anchor_date **严格早于** D 的已核验行（学到的东西不含 D 当天）
  · 候选权重 = 用训练集算 IC/IC_IR 后按既有规则调出来的权重（复用
    factor_ic.adjust_weights_by_ic_ir，不另造一套口径）
  · 评估集 = anchor_date == D 的行，**同一批行**分别用「表里现权重」和「候选权重」
    打一次分，比谁的方向命中率更高
  · 结果落 strategy_weight_learning_shadow 表（每天每因子一行）

**它是代理合成，不是线上打分器**：线上打分器吃的是 points 字典，而库里存的是
因子列，所以这里用"当日截面 z 分数 × 权重"做等价的**代理合成**来比高低。
这个代理只用于 A/B 两组之间的相对比较，不冒充线上总分。

**绝不写 strategy_factor_weights**：本模块只读权重表、只写自己的影子表。
"""
from __future__ import annotations

import copy
from typing import Dict, List, Optional

from services.strategy.factor_ic import (FACTOR_COLUMNS, compute_factor_ic_stats,
                                         dedupe_by_anchor)
from services.support.quiet import swallow as _quiet_swallow

SHADOW_TABLE = 'strategy_weight_learning_shadow'


def ensure_shadow_table(conn) -> None:
    """建影子表（幂等），并兼容 2026-12-27 前已建好的旧表结构。

    复查实测（2026-12-27）：生产库里的 `strategy_weight_learning_shadow` 是更早版本建的，
    当前权重列叫 `weight_frozen` / `acc_frozen`，没有 `weight_current` / `acc_current`；
    而 CREATE TABLE IF NOT EXISTS 不会改已有表 → write_shadow 的 INSERT 直接抛
    `no column named weight_current`，又被调用方的 try/except 静默吞掉 →
    影子表恒 0 行、日志里一个错都没有。这里幂等补列（旧列保留不动）。
    """
    conn.execute("""CREATE TABLE IF NOT EXISTS %s (
        anchor_date TEXT NOT NULL,
        factor TEXT NOT NULL,
        weight_current REAL,
        weight_candidate REAL,
        ic_mean REAL,
        ic_ir REAL,
        n_days INTEGER,
        eval_n INTEGER,
        acc_current REAL,
        acc_candidate REAL,
        delta_acc REAL,
        action TEXT,
        applied INTEGER DEFAULT 0,
        created_at TEXT,
        PRIMARY KEY (anchor_date, factor))""" % SHADOW_TABLE)
    cols = {r[1] for r in conn.execute('PRAGMA table_info(%s)' % SHADOW_TABLE).fetchall()}
    for col in ('weight_current', 'acc_current'):
        if col not in cols:
            conn.execute('ALTER TABLE %s ADD COLUMN %s REAL' % (SHADOW_TABLE, col))
    conn.commit()


def _zs(values: List[Optional[float]]) -> List[float]:
    """截面 z 分数；缺失填 0（全同值时也填 0，避免除零）。"""
    nums = [v for v in values if v is not None]
    if len(nums) < 2:
        return [0.0] * len(values)
    mean = sum(nums) / len(nums)
    var = sum((v - mean) ** 2 for v in nums) / len(nums)
    sd = var ** 0.5
    if sd <= 0:
        return [0.0] * len(values)
    return [0.0 if v is None else (v - mean) / sd for v in values]


def _num(v) -> Optional[float]:
    try:
        if v is None:
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def proxy_scores(rows: List[Dict], weights: Dict) -> List[float]:
    """代理合成：按当日截面 z 分数 × 权重求和。权重形如 {factor: {'weight': w}}。"""
    if not rows:
        return []
    cols = [c for c in FACTOR_COLUMNS
            if c in rows[0] and any(_num(r.get(c)) is not None for r in rows)]
    zs: Dict[str, List[float]] = {}
    for c in cols:
        zs[c] = _zs([_num(r.get(c)) for r in rows])
    out = []
    for i in range(len(rows)):
        s = 0.0
        for c in cols:
            w = 0.0
            meta = weights.get(c) if isinstance(weights, dict) else None
            if isinstance(meta, dict):
                w = float(meta.get('weight') or 0.0)
            elif isinstance(meta, (int, float)):
                w = float(meta)
            s += w * zs[c][i]
        out.append(s)
    return out


def _accuracy(scores: List[float], rows: List[Dict]) -> Dict:
    hit = 0
    n = 0
    total = 0.0
    for sc, r in zip(scores, rows):
        ac = _num(r.get('actual_change'))
        if ac is None:
            continue
        n += 1
        total += ac
        if (sc >= 0 and ac > 0) or (sc < 0 and ac <= 0):
            hit += 1
    return {'n': n, 'acc': (round(hit * 100.0 / n, 2) if n else None),
            'meanRet': (round(total / n, 4) if n else None)}



def load_rows(days: int = 60, limit: int = 5000) -> List[Dict]:
    """读已核验行（含因子列 + anchor_date + actual_change），供 A/B 对照用。"""
    try:
        from db.database import get_db_conn
        conn = get_db_conn()
        cur = conn.cursor()
        cols = ', '.join(FACTOR_COLUMNS)
        cur.execute(
            """SELECT predict_date, COALESCE(anchor_date, predict_date) AS anchor_date, symbol, actual_change, %s
               FROM strategy_predict_records
               WHERE verified = 1 AND actual_change IS NOT NULL
                 AND COALESCE(anchor_date, predict_date) >= date('now', ?)
               ORDER BY predict_date DESC LIMIT ?""" % cols,
            ('-%d days' % int(days), int(limit)))
        rows = [dict(r) for r in cur.fetchall()]
        try:
            conn.close()
        except Exception:
            _quiet_swallow('services.strategy.weight_shadow', 'close_conn')
        try:
            rows = dedupe_by_anchor(rows)
        except Exception:
            _quiet_swallow('services.strategy.weight_shadow', 'dedupe_by_anchor')
        return rows
    except Exception:
        _quiet_swallow('services.strategy.weight_shadow', 'load_rows')
        return []

def lag1_compare(rows: List[Dict], anchor_date: str,
                 current_weights: Dict, lookback_days: int = 30) -> Dict:
    """滞后一天 A/B：训练集 < D，评估集 = D。返回可直接落表的结构。"""
    train: List[Dict] = []
    ev: List[Dict] = []
    for r in rows or []:
        ad = str(r.get('anchor_date') or r.get('predict_date') or '')
        if ad < str(anchor_date):
            train.append(r)
        elif ad == str(anchor_date):
            ev.append(r)
    result = {
        'anchorDate': str(anchor_date),
        'trainRows': len(train),
        'evalRows': len(ev),
        'factors': [],
        'current': {'n': 0, 'acc': None, 'meanRet': None},
        'candidate': {'n': 0, 'acc': None, 'meanRet': None},
        'deltaAcc': None,
        'note': '',
    }
    if len(ev) < 5:
        result['note'] = '评估样本不足 5 条，不做对照'
        return result
    try:
        ic_stats = compute_factor_ic_stats(train) if train else {}
    except Exception:
        _quiet_swallow('services.strategy.weight_shadow', 'compute_factor_ic_stats')
        ic_stats = {}
    candidate = copy.deepcopy(current_weights) if isinstance(current_weights, dict) else {}
    try:
        from services.strategy.factor_ic import adjust_weights_by_ic_ir
        adjustments = adjust_weights_by_ic_ir(candidate, ic_stats) if ic_stats else []
    except Exception:
        _quiet_swallow('services.strategy.weight_shadow', 'adjust_weights_by_ic_ir')
        adjustments = []
    current_acc = _accuracy(proxy_scores(ev, current_weights), ev)
    cand_acc = _accuracy(proxy_scores(ev, candidate), ev)
    result['current'] = current_acc
    result['candidate'] = cand_acc
    if current_acc['acc'] is not None and cand_acc['acc'] is not None:
        result['deltaAcc'] = round(cand_acc['acc'] - current_acc['acc'], 2)
    for adj in adjustments or []:
        f = adj.get('factor')
        st = (ic_stats or {}).get(f) or {}
        fw = (current_weights or {}).get(f) or {}
        result['factors'].append({
            'factor': f,
            'weightCurrent': fw.get('weight') if isinstance(fw, dict) else None,
            'weightCandidate': adj.get('new_weight'),
            'icMean': st.get('ic_mean'),
            'icIr': st.get('ic_ir'),
            'nDays': st.get('n_days'),
            'action': adj.get('action'),
            'reason': adj.get('reason'),
        })
    if not result['factors']:
        result['note'] = '训练集算不出 IC 统计（样本不足），本次不产出对照'
    else:
        d = result['deltaAcc']
        result['note'] = ('候选权重在滞后一天样本上命中率 %+.2fpp（现值 %.2f%% → 候选 %.2f%%）'
                          % (d if d is not None else 0.0,
                             current_acc['acc'] or 0.0, cand_acc['acc'] or 0.0))
    return result


def write_shadow(conn, result: Dict) -> int:
    """把对照结果落表（只写影子表，不碰 strategy_factor_weights）。

    旧表（weight_frozen/acc_frozen）与新表（weight_current/acc_current）列名不同：
    两套列存在时写同一值，旧查询/旧面板仍可读，新查询也能读到。
    """
    if not result or not result.get('factors'):
        return 0
    ensure_shadow_table(conn)
    existing = {r[1] for r in conn.execute('PRAGMA table_info(%s)' % SHADOW_TABLE).fetchall()}
    cols = ['anchor_date', 'factor', 'weight_current', 'weight_candidate', 'ic_mean', 'ic_ir',
            'n_days', 'eval_n', 'acc_current', 'acc_candidate', 'delta_acc', 'action',
            'applied', 'created_at']
    if 'weight_frozen' in existing:
        cols.append('weight_frozen')
    if 'acc_frozen' in existing:
        cols.append('acc_frozen')
    rows = []
    now = __import__('datetime').datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    cur_acc = (result.get('current') or {}).get('acc')
    for f in result['factors']:
        wc = f.get('weightCurrent')
        row = [result['anchorDate'], f.get('factor'), wc, f.get('weightCandidate'),
               f.get('icMean'), f.get('icIr'), f.get('nDays'), result.get('evalRows'),
               cur_acc, (result.get('candidate') or {}).get('acc'),
               result.get('deltaAcc'), f.get('action'), 0, now]
        if 'weight_frozen' in existing:
            row.append(wc)
        if 'acc_frozen' in existing:
            row.append(cur_acc)
        rows.append(tuple(row))
    conn.executemany(
        """INSERT OR REPLACE INTO %s (%s) VALUES (%s)"""
        % (SHADOW_TABLE, ', '.join(cols), ','.join('?' * len(cols))), rows)
    conn.commit()
    return len(rows)

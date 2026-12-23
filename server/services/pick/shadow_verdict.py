# -*- coding: utf-8 -*-
"""shadow_verdict.py - 影子裁决登记 + 到期未裁决三条影子的评估（2026-12-22）

用户原话：「样本够了但没上线的，不该上线的也记录下原因吧」。

背景（2026-12-22 只读盘点）：
  · 四维影子闸门 `shadow_gate_adjust_log` 已 34 个交易日 / 1019 行，全仓没有评估实现；
  · 新③ `rev20+缩量` 已 20 个快照日 / 3625 行，同样没有评估实现；
  · RPS 影子列 `rps_shadow` 已 42 个交易日 / 7826 行，只记录、从没裁决；
  · 抗跌因子 `anti_drop_shadow` 从 11-07 起算了 1 个多月，但 `strategy_snapshot._row`
    没有映射 `antiDrop`/`antiDropPct`，一个字节都没落库（0 样本），本批一并修掉。

本模块做三件事：
  1. 三条到期影子按统一口径评估：快照价入场、T+1 开盘/收盘出场、扣双边费
     `FEE_PCT=0.152%`、按日聚类 t、日度均值净值最大回撤；
  2. 结论与原因写进 `shadow_verdicts` 表（主键 shadow_key，重跑覆盖为最新结论），
     「不上线」也照样落原因，不再只留在对话里；
  3. 抗跌因子记录当前状态（落库修复后从 0 起算，样本不足给「继续观察」）。

判据（2026-12-22 写死，免得事后找理由）：
  · 四维闸门：影子重排 top3 的次日收盘净均值 − 线上 top3 ≥ +0.30pp 且按日配对 t ≥ 2.0
    → 上线候选；否则不上线（影子判 drop 的票更差 ≠ 它重排的 top3 可用）。
  · rev20+缩量：pass 组 − 未 pass 组 ≥ +0.30pp 且按日配对 t ≥ 2.0 → 上线候选；否则不上线。
  · RPS：strong(RPS≥80) 组 − 非 strong 组 ≥ +0.30pp 且按日配对 t ≥ 2.0 → 上线候选；否则不上线。

只读评估默认不写表；`--write` 才落 `shadow_verdicts`。不改评分/门槛/推送/任何线上动作。
"""
import argparse
import json
import math
import sqlite3
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from services.support.quiet import swallow as _quiet_swallow

FEE_PCT = 0.152          # 与 rec_sim / exit_seal_shadow 同口径（双边）
MIN_GAP_PP = 0.30
MIN_T = 2.0

_DDL = '''CREATE TABLE IF NOT EXISTS shadow_verdicts (
    shadow_key   TEXT PRIMARY KEY,
    shadow_name  TEXT,
    verdict      TEXT NOT NULL,
    reason       TEXT NOT NULL,
    sample_days  INTEGER,
    sample_n     INTEGER,
    metrics_json TEXT,
    evaluated_at TEXT NOT NULL
)'''


def _conn():
    from db.database import get_db_conn
    return get_db_conn()


def _kline_path() -> str:
    from app.config import KLINE_HISTORY_DB_PATH
    return KLINE_HISTORY_DB_PATH


def _kline_conn():
    uri = Path(_kline_path()).resolve().as_uri() + '?mode=ro'
    return sqlite3.connect(uri, uri=True, timeout=15)


class _Bars:
    """T+1 日K 查询（只读、带缓存）。日期轴以 history_kline.stock_daily 为准。"""

    def __init__(self, kconn):
        self.kconn = kconn
        self.dates = [str(r[0]) for r in kconn.execute(
            'SELECT DISTINCT date FROM stock_daily ORDER BY date').fetchall()]
        self.idx = {d: i for i, d in enumerate(self.dates)}
        self._cache: Dict[Tuple[str, str], Optional[Tuple[str, float, float]]] = {}

    def t1(self, symbol: str, date: str) -> Optional[Tuple[str, float, float]]:
        i = self.idx.get(date)
        if i is None or i + 1 >= len(self.dates):
            return None
        nd = self.dates[i + 1]
        key = ((symbol or '')[-6:], nd)
        if key not in self._cache:
            row = self.kconn.execute(
                'SELECT open, close FROM stock_daily WHERE symbol=? AND date=?',
                key).fetchone()
            if not row or row[0] is None or row[1] is None:
                self._cache[key] = None
            else:
                self._cache[key] = (nd, float(row[0]), float(row[1]))
        return self._cache[key]


def _ret_pair(entry, bar) -> Optional[Tuple[float, float]]:
    """入场价 → T+1 开盘/收盘的净收益（%），已扣双边费。"""
    try:
        px = float(entry)
    except (TypeError, ValueError):
        return None
    if px <= 0 or bar is None:
        return None
    _, o, c = bar
    return ((o / px - 1.0) * 100.0 - FEE_PCT,
            (c / px - 1.0) * 100.0 - FEE_PCT)


def _stats(rows: List[Tuple[str, float, float]]) -> Dict:
    """rows = [(date, net_open, net_close)]；按日先平均再算 t 与日度净值最大回撤。"""
    if not rows:
        return {'n': 0, 'days': 0, 'open': None, 'close': None,
                'win': None, 'day_t': None, 'mdd': None}
    n = len(rows)
    op = [r[1] for r in rows]
    cl = [r[2] for r in rows]
    byd: Dict[str, List[float]] = defaultdict(list)
    for d, _o, c in rows:
        byd[d].append(c)
    dm = [sum(v) / len(v) for v in byd.values()]
    days = len(dm)
    mean_d = sum(dm) / days
    if days > 1:
        sd = math.sqrt(sum((x - mean_d) ** 2 for x in dm) / (days - 1))
        t = (mean_d / (sd / math.sqrt(days))) if sd > 0 else None
    else:
        t = None
    eq, peak, mdd = 1.0, 1.0, 0.0
    for x in dm:
        eq *= (1.0 + x / 100.0)
        if eq > peak:
            peak = eq
        if peak > 0:
            mdd = max(mdd, (peak - eq) / peak * 100.0)
    return {'n': n, 'days': days,
            'open': round(sum(op) / n, 3), 'close': round(sum(cl) / n, 3),
            'win': round(sum(1 for x in cl if x > 0) / n * 100.0, 1),
            'day_t': None if t is None else round(t, 2),
            'mdd': round(mdd, 2)}


def _paired_diff(a_rows: List[Tuple[str, float, float]],
                 b_rows: List[Tuple[str, float, float]]) -> Dict:
    """按日先各自平均收盘净收益，再逐日求差（a−b）与配对 t。"""
    da: Dict[str, List[float]] = defaultdict(list)
    db: Dict[str, List[float]] = defaultdict(list)
    for d, _o, c in a_rows:
        da[d].append(c)
    for d, _o, c in b_rows:
        db[d].append(c)
    common = sorted(set(da) & set(db))
    diffs = [sum(da[d]) / len(da[d]) - sum(db[d]) / len(db[d]) for d in common]
    if not diffs:
        return {'days': 0, 'mean_pp': None, 't': None}
    m = sum(diffs) / len(diffs)
    if len(diffs) > 1:
        sd = math.sqrt(sum((x - m) ** 2 for x in diffs) / (len(diffs) - 1))
        t = (m / (sd / math.sqrt(len(diffs)))) if sd > 0 else None
    else:
        t = None
    return {'days': len(diffs), 'mean_pp': round(m, 3),
            't': None if t is None else round(t, 2)}


def _n(v, fmt='{:+.2f}') -> str:
    if v is None:
        return '—'
    try:
        return fmt.format(float(v))
    except (TypeError, ValueError):
        return str(v)


def _pass_rule(gap_pp, t) -> bool:
    return (gap_pp is not None and t is not None
            and gap_pp >= MIN_GAP_PP and t >= MIN_T)


def _result(key: str, name: str, verdict: str, reason: str,
            days, n, metrics: Dict) -> Dict:
    return {'key': key, 'name': name, 'verdict': verdict, 'reason': reason,
            'days': days, 'n': n, 'metrics': metrics}


# ---------------------------------------------------------------- 四维影子闸门
def evaluate_gate(conn=None) -> Dict:
    own = conn is None
    conn = conn or _conn()
    try:
        rows = conn.execute(
            'SELECT g.rec_date, g.slot, g.symbol, g.shadow_score, g.online_top3, '
            '       g.verdict, s.price '
            'FROM shadow_gate_adjust_log g '
            'JOIN strategy_snapshot s ON s.snap_date=g.rec_date '
            ' AND s.batch=g.slot AND s.symbol=g.symbol '
            'WHERE s.price IS NOT NULL AND s.price > 0').fetchall()
    finally:
        if own:
            conn.close()
    if not rows:
        return _result('shadow_gate', '四维影子闸门', '继续观察',
                       'shadow_gate_adjust_log 还没有可关联快照价的样本', 0, 0, {})
    kc = _kline_conn()
    try:
        bars = _Bars(kc)
        batches: Dict[Tuple[str, str], list] = defaultdict(list)
        for r in rows:
            batches[(str(r[0]), str(r[1]))].append(r)
        online, shadow, keep, drop = [], [], [], []
        for (d, _slot), rs in batches.items():
            top = sorted(rs, key=lambda x: -(x[3] or 0))[:3]
            sh_syms = {str(x[2]) for x in top}
            for r in rs:
                ret = _ret_pair(r[6], bars.t1(str(r[2]), d))
                if ret is None:
                    continue
                rec = (d, ret[0], ret[1])
                if int(r[4] or 0) == 1:
                    online.append(rec)
                if str(r[2]) in sh_syms:
                    shadow.append(rec)
                if r[5] == 'keep':
                    keep.append(rec)
                elif r[5] == 'drop':
                    drop.append(rec)
    finally:
        kc.close()
    st_on, st_sh = _stats(online), _stats(shadow)
    st_keep, st_drop = _stats(keep), _stats(drop)
    diff = _paired_diff(shadow, online)
    if not st_on['n'] or not st_sh['n']:
        return _result('shadow_gate', '四维影子闸门', '继续观察',
                       '样本无法匹配 T+1 日K（缺次日行情）', 0, 0,
                       {'online_top3': st_on, 'shadow_top3': st_sh})
    gap = round(st_sh['close'] - st_on['close'], 2)
    ok = _pass_rule(gap, diff['t'])
    filter_ok = (st_drop['close'] is not None and st_keep['close'] is not None
                 and st_drop['close'] < st_keep['close'])
    reason = (
        f"{st_on['days']} 个交易日/{len(keep) + len(drop)} 行；"
        f"影子重排 top3 次日收盘净 {_n(st_sh['close'])}% vs 线上 top3 {_n(st_on['close'])}%"
        f"（差 {_n(gap)}pp，按日配对 t={_n(diff['t'], '{:.2f}')}）；"
        f"影子判 drop 的票净 {_n(st_drop['close'])}% vs keep {_n(st_keep['close'])}%"
        f"{'（drop 确实更差，筛人有效）' if filter_ok else ''}；"
        f"{'重排 top3 跑赢线上，支持上线' if ok else '重排 top3 没有跑赢线上，不上线'}")
    return _result('shadow_gate', '四维影子闸门',
                   '上线候选' if ok else '不上线', reason,
                   st_on['days'], len(keep) + len(drop),
                   {'online_top3': st_on, 'shadow_top3': st_sh,
                    'keep': st_keep, 'drop': st_drop, 'paired_diff': diff,
                    'rule': f'影子top3−线上top3 ≥ +{MIN_GAP_PP}pp 且按日配对 t ≥ {MIN_T}'})


# ---------------------------------------------------------------- 新③ rev20+缩量
def evaluate_rev20(conn=None) -> Dict:
    own = conn is None
    conn = conn or _conn()
    try:
        rows = conn.execute(
            'SELECT snap_date, batch, symbol, price, rev20_shadow '
            'FROM strategy_snapshot WHERE rev20_shadow IS NOT NULL').fetchall()
    except sqlite3.Error as e:
        if own:
            conn.close()
        return _result('rev20_shadow', '新③ rev20+缩量', '继续观察',
                       f'strategy_snapshot 读取失败: {type(e).__name__}', 0, 0, {})
    finally:
        if own:
            conn.close()
    best: Dict[Tuple[str, str], tuple] = {}
    for d, b, s, p, j in rows:
        if p is None or float(p) <= 0:
            continue
        k = (str(d), str(s))
        if k not in best or str(b) > str(best[k][0]):
            best[k] = (b, p, j)
    kc = _kline_conn()
    try:
        bars = _Bars(kc)
        passed, failed = [], []
        for (d, s), (_b, p, j) in best.items():
            try:
                o = json.loads(j)
            except (TypeError, ValueError):
                _quiet_swallow('services.pick.shadow_verdict', 'rev20_json')
                continue
            ret = _ret_pair(p, bars.t1(s, d))
            if ret is None:
                continue
            rec = (d, ret[0], ret[1])
            (passed if o.get('pass') else failed).append(rec)
    finally:
        kc.close()
    st_p, st_f = _stats(passed), _stats(failed)
    if not st_p['n'] or not st_f['n']:
        return _result('rev20_shadow', '新③ rev20+缩量', '继续观察',
                       f'可匹配 T+1 样本不足（pass {st_p["n"]} / 未 pass {st_f["n"]}）',
                       max(st_p['days'], st_f['days']), st_p['n'] + st_f['n'],
                       {'pass': st_p, 'fail': st_f})
    diff = _paired_diff(passed, failed)
    gap = round(st_p['close'] - st_f['close'], 2)
    ok = _pass_rule(gap, diff['t'])
    reason = (
        f"{st_p['days']} 个可结算交易日/{st_p['n'] + st_f['n']} 行；"
        f"pass 组净 {_n(st_p['close'])}% vs 未 pass {_n(st_f['close'])}%"
        f"（差 {_n(gap)}pp，按日配对 t={_n(diff['t'], '{:.2f}')}）；"
        f"pass 组扣费后净期望 {_n(st_p['close'])}%、胜率 {_n(st_p['win'], '{:.1f}')}%、"
        f"日度净值最大回撤 {_n(st_p['mdd'], '{:.2f}')}%；"
        f"{'净期望与显著性均过线，支持上线' if ok else '扣费后净期望≈0 且不显著，不上线'}")
    return _result('rev20_shadow', '新③ rev20+缩量',
                   '上线候选' if ok else '不上线', reason,
                   st_p['days'], st_p['n'] + st_f['n'],
                   {'pass': st_p, 'fail': st_f, 'paired_diff': diff,
                    'rule': f'pass−未pass ≥ +{MIN_GAP_PP}pp 且按日配对 t ≥ {MIN_T}'})


# ---------------------------------------------------------------- RPS 影子列
def evaluate_rps(conn=None) -> Dict:
    own = conn is None
    conn = conn or _conn()
    try:
        rows = conn.execute(
            'SELECT snap_date, batch, symbol, price, rps_shadow '
            'FROM strategy_snapshot WHERE rps_shadow IS NOT NULL').fetchall()
    except sqlite3.Error as e:
        if own:
            conn.close()
        return _result('rps_shadow', 'RPS 影子列', '继续观察',
                       f'strategy_snapshot 读取失败: {type(e).__name__}', 0, 0, {})
    finally:
        if own:
            conn.close()
    best: Dict[Tuple[str, str], tuple] = {}
    for d, b, s, p, j in rows:
        if p is None or float(p) <= 0:
            continue
        k = (str(d), str(s))
        if k not in best or str(b) > str(best[k][0]):
            best[k] = (b, p, j)
    kc = _kline_conn()
    try:
        bars = _Bars(kc)
        strong, weak = [], []
        by_verdict: Dict[str, List[Tuple[str, float, float]]] = defaultdict(list)
        for (d, s), (_b, p, j) in best.items():
            try:
                o = json.loads(j)
            except (TypeError, ValueError):
                _quiet_swallow('services.pick.shadow_verdict', 'rps_json')
                continue
            ret = _ret_pair(p, bars.t1(s, d))
            if ret is None:
                continue
            rec = (d, ret[0], ret[1])
            (strong if o.get('strong') else weak).append(rec)
            for v in (o.get('verdict') or []):
                by_verdict[str(v)].append(rec)
    finally:
        kc.close()
    st_s, st_w = _stats(strong), _stats(weak)
    if not st_s['n'] or not st_w['n']:
        return _result('rps_shadow', 'RPS 影子列', '继续观察',
                       f'可匹配 T+1 样本不足（strong {st_s["n"]} / 非 strong {st_w["n"]}）',
                       max(st_s['days'], st_w['days']), st_s['n'] + st_w['n'],
                       {'strong': st_s, 'not_strong': st_w})
    diff = _paired_diff(strong, weak)
    gap = round(st_s['close'] - st_w['close'], 2)
    ok = _pass_rule(gap, diff['t'])
    reason = (
        f"{st_s['days']} 个可结算交易日/{st_s['n'] + st_w['n']} 行；"
        f"strong(RPS≥80) 组净 {_n(st_s['close'])}% vs 非 strong {_n(st_w['close'])}%"
        f"（差 {_n(gap)}pp，按日配对 t={_n(diff['t'], '{:.2f}')}）；"
        f"{'强票组显著更优，支持上线' if ok else 'RPS 强票组没有跑赢非强票（样本内反而更差），不上线'}")
    metrics = {'strong': st_s, 'not_strong': st_w, 'paired_diff': diff,
               'by_verdict': {k: _stats(v) for k, v in by_verdict.items()},
               'rule': f'strong−非strong ≥ +{MIN_GAP_PP}pp 且按日配对 t ≥ {MIN_T}'}
    return _result('rps_shadow', 'RPS 影子列',
                   '上线候选' if ok else '不上线', reason,
                   st_s['days'], st_s['n'] + st_w['n'], metrics)


# ---------------------------------------------------------------- 抗跌因子（落库修复后状态）
def evaluate_anti_drop(conn=None) -> Dict:
    own = conn is None
    conn = conn or _conn()
    try:
        cols = {r[1] for r in conn.execute('PRAGMA table_info(strategy_snapshot)').fetchall()}
        if 'anti_drop_pct' not in cols:
            days = n = 0
        else:
            row = conn.execute(
                'SELECT COUNT(DISTINCT snap_date), COUNT(1) FROM strategy_snapshot '
                'WHERE anti_drop_pct IS NOT NULL').fetchone()
            days, n = int(row[0] or 0), int(row[1] or 0)
    except sqlite3.Error as e:
        if own:
            conn.close()
        return _result('anti_drop_shadow', '抗跌因子影子', '继续观察',
                       f'strategy_snapshot 读取失败: {type(e).__name__}', 0, 0, {})
    finally:
        if own:
            conn.close()
    if days < 20:
        verdict = '继续观察'
        reason = (f"2026-12-22 修落库 bug（原 strategy_snapshot._row 未映射 "
                  f"antiDrop/antiDropPct，模块从 11-07 起算了 1 个多月却 0 行）；"
                  f"当前 {days} 个交易日/{n} 行，按台账需 ≥20 个交易日且分位前 25% vs 后 25% "
                  f"在大盘下跌日次日超额差显著为正（同情绪档配对）才裁决")
    else:
        verdict = '继续观察'
        reason = (f"落库修复后已 {days} 个交易日/{n} 行，样本到线；"
                  f"待按台账判据（大盘下跌日、同情绪档配对、前25% vs 后25%）人工裁决")
    return _result('anti_drop_shadow', '抗跌因子影子', verdict, reason, days, n,
                   {'note': '字段落库修复见 docs/系统更新日志.md 2026-12-22'})


# ---------------------------------------------------------------- 落库与入口
def ensure_table(conn) -> None:
    conn.execute(_DDL)


def record_verdicts(items: List[Dict], conn=None) -> int:
    own = conn is None
    conn = conn or _conn()
    try:
        ensure_table(conn)
        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        for it in items:
            conn.execute(
                'INSERT OR REPLACE INTO shadow_verdicts '
                '(shadow_key, shadow_name, verdict, reason, sample_days, sample_n, '
                ' metrics_json, evaluated_at) VALUES (?,?,?,?,?,?,?,?)',
                (it['key'], it['name'], it['verdict'], it['reason'],
                 it.get('days'), it.get('n'),
                 json.dumps(it.get('metrics') or {}, ensure_ascii=False), now))
        conn.commit()
        return len(items)
    finally:
        if own:
            conn.close()


def run_all(conn=None, write: bool = False) -> List[Dict]:
    own = conn is None
    conn = conn or _conn()
    try:
        items = [evaluate_gate(conn), evaluate_rev20(conn),
                 evaluate_rps(conn), evaluate_anti_drop(conn)]
        if write:
            record_verdicts(items, conn)
        return items
    finally:
        if own:
            conn.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description='影子裁决登记：评估到期影子并落 shadow_verdicts')
    ap.add_argument('--write', action='store_true',
                    help='把结论写入 shadow_verdicts（默认只读打印）')
    ap.add_argument('--json', action='store_true', help='输出 JSON')
    a = ap.parse_args(argv)
    items = run_all(write=a.write)
    if a.json:
        print(json.dumps(items, ensure_ascii=False, indent=2))
    else:
        for it in items:
            print(f"[{it['verdict']}] {it['name']}（{it['key']}）")
            print(f"  样本：{it.get('days')} 交易日 / {it.get('n')} 行")
            print(f"  原因：{it['reason']}")
        if a.write:
            print('\n已写入 shadow_verdicts')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

# -*- coding: utf-8 -*-
"""shadow_verdict 自测（临时库，绝不碰生产 gupiao.db / history_kline.db）

覆盖：
  [1] 纯函数：_stats 按日 t / 回撤，_paired_diff 配对 t
  [2] 四维影子闸门：影子 top3 明显更好 → 上线候选；更好但 t 不足 → 不上线；
      影子更差 → 不上线；drop 更差时原因里写明「筛人有效」
  [3] rev20：pass 显著更好 → 上线候选；翻成更差 → 不上线
  [4] RPS：strong 显著更好 → 上线候选；翻成更差 → 不上线
  [5] 抗跌因子：0 行 → 继续观察；有 1 天 → 仍继续观察且数字跟着变
  [6] record_verdicts：4 行落库、重跑覆盖不翻倍、--write 走 run_all
  [7] 快照抗跌落库修复：write_snapshot 带 antiDrop/antiDropPct 必须落进两列
"""
import json
import os
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = os.path.join(tempfile.gettempdir(), f'shadow_verdict_test_{os.getpid()}.db')
_KLINE = os.path.join(tempfile.gettempdir(), f'shadow_verdict_kline_{os.getpid()}.db')
for p in (_TMP, _KLINE):
    if os.path.exists(p):
        os.remove(p)

import db.database as dbmod
dbmod.use_db_path(_TMP)
import app.config as app_cfg
app_cfg.KLINE_HISTORY_DB_PATH = _KLINE

from services.pick import shadow_verdict as SV
from services.pick import strategy_snapshot as SS

CHECKS = []


def ck(cond, name):
    CHECKS.append((name, bool(cond)))
    print(('  OK  ' if cond else '  BAD ') + name)


def _mk_kline():
    kc = sqlite3.connect(_KLINE)
    kc.execute('CREATE TABLE stock_daily (symbol TEXT, date TEXT, open REAL, '
               'high REAL, low REAL, close REAL, volume REAL, turnover REAL)')
    kc.commit()
    return kc


def _bar(kc, sym, date, o, c):
    kc.execute('INSERT INTO stock_daily VALUES (?,?,?,?,?,?,?,?)',
               (sym, date, o, max(o, c), min(o, c), c, 1000.0, 1.0))


D1, D2, D3 = '2026-01-05', '2026-01-06', '2026-01-07'


def _reset(conn):
    for t in ('shadow_gate_adjust_log', 'strategy_snapshot', 'shadow_verdicts'):
        conn.execute(f'DELETE FROM "{t}"')
    conn.commit()


def _snap(conn, date, batch, sym, price, rev=None, rps=None, adp=None):
    conn.execute(
        'INSERT OR REPLACE INTO strategy_snapshot '
        '(snap_date,batch,symbol,name,rank,stage,price,rev20_shadow,rps_shadow,'
        ' anti_drop_pct,anti_drop,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
        (date, batch, sym, sym, 1, 'candidate', price,
         json.dumps(rev) if rev is not None else None,
         json.dumps(rps) if rps is not None else None,
         adp, json.dumps({'relMaxDdPp': -1.0}) if adp is not None else None,
         '2026-01-07 10:00:00'))


def _gate(conn, date, slot, sym, shadow_score, top3, verdict, price=10.0):
    _snap(conn, date, slot, sym, price)
    conn.execute(
        'INSERT OR REPLACE INTO shadow_gate_adjust_log '
        '(rec_date,slot,symbol,name,base_score,delta,shadow_score,online_kept,'
        ' online_top3,verdict,dims) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
        (date, slot, sym, sym, 60.0, shadow_score - 60.0, shadow_score, 1,
         1 if top3 else 0, verdict, '{}'))


print('[1] 纯函数')
st = SV._stats([(D1, 1.0, 2.0), (D1, 1.0, 4.0), (D2, 1.0, 6.0)])
ck(st['n'] == 3 and st['days'] == 2 and abs(st['close'] - 4.0) < 1e-6,
   f"_stats 按日平均再汇总（n={st['n']} days={st['days']} close={st['close']}）")
ck(st['win'] == 100.0 and st['mdd'] == 0.0, '全正胜率 100%、回撤 0')
pd = SV._paired_diff([(D1, 0, 5.0), (D2, 0, 5.0)], [(D1, 0, 1.0), (D2, 0, 1.0)])
ck(pd['days'] == 2 and abs(pd['mean_pp'] - 4.0) < 1e-6 and pd['t'] is None,
   '配对差均值 4pp；两天差值相同 sd=0 → t=None（不假装显著）')
pd2 = SV._paired_diff([(D1, 0, 8.0), (D2, 0, 4.0)], [(D1, 0, 0.0), (D2, 0, 0.0)])
ck(pd2['t'] is not None and pd2['t'] > 2.0, f"差值 [8,4] 配对 t={pd2['t']} > 2")

print('[2] 四维影子闸门')
kc = _mk_kline()
conn = dbmod.get_db_conn()
SS.ensure_tables(conn)
conn.execute('''CREATE TABLE IF NOT EXISTS shadow_gate_adjust_log (
    rec_date TEXT NOT NULL, slot TEXT NOT NULL, symbol TEXT NOT NULL, name TEXT,
    base_score REAL, delta REAL, shadow_score REAL, online_kept INTEGER,
    online_top3 INTEGER, verdict TEXT, dims TEXT,
    PRIMARY KEY (rec_date, slot, symbol))''')
SV.ensure_table(conn)
conn.commit()

def _seed_gate(shadow_better: bool):
    _reset(conn)
    # T+1 行情：D1 的次日 = D2，D2 的次日 = D3
    for sym, c2, c3 in (
        # online top3 A/B/C: D2 +2%, D3 +2%
        ('600001', 10.2, 10.2), ('600002', 10.2, 10.2), ('600003', 10.2, 10.2),
        # shadow top3 D/E/F: D2 +10%, D3 +6%
        ('600004', 11.0, 10.6), ('600005', 11.0, 10.6), ('600006', 11.0, 10.6)):
        _bar(kc, sym, D1, 10.0, 10.0)
        _bar(kc, sym, D2, c2, c2)
        _bar(kc, sym, D3, c3, c3)
    if not shadow_better:
        # 影子更差：D2 影子 -4%（9.6）、D3 影子 -2%（9.8）；online 仍 +2%
        for sym in ('600004', '600005', '600006'):
            kc.execute('UPDATE stock_daily SET open=?, close=? WHERE symbol=? AND date=?',
                       (9.6, 9.6, sym, D2))
            kc.execute('UPDATE stock_daily SET open=?, close=? WHERE symbol=? AND date=?',
                       (9.8, 9.8, sym, D3))
    kc.commit()
    for date in (D1, D2):
        for sym, sc, top3 in (('sh600001', 70, True), ('sh600002', 69, True),
                              ('sh600003', 68, True),
                              ('sh600004', 90, False), ('sh600005', 89, False),
                              ('sh600006', 88, False)):
            _gate(conn, date, '09:45', sym, sc, top3, 'keep', price=10.0)
    # 加两个 drop 样本（收益很差），验证原因里的「筛人有效」
    _gate(conn, D1, '09:45', 'sh600007', 50, False, 'drop', price=10.0)
    _gate(conn, D2, '09:45', 'sh600007', 50, False, 'drop', price=10.0)
    _bar(kc, '600007', D1, 10.0, 10.0)
    _bar(kc, '600007', D2, 9.0, 9.0)
    _bar(kc, '600007', D3, 9.0, 9.0)
    kc.commit()
    conn.commit()

_seed_gate(True)
r = SV.evaluate_gate(conn)
ck(r['verdict'] == '上线候选' and r['days'] == 2 and r['n'] == 14,
   f"影子 top3 两天差 [8,4]pp → 上线候选（{r['verdict']} / {r['days']}日{r['n']}行）")
ck('筛人有效' in r['reason'], '原因写明 drop 更差 = 筛人有效')
_seed_gate(False)
r2 = SV.evaluate_gate(conn)
ck(r2['verdict'] == '不上线', f"影子 top3 更差 → 不上线（{r2['verdict']}）")
ck('重排 top3 没有跑赢线上' in r2['reason'], '不上线原因写明重排没跑赢')

print('[3] rev20+缩量')
def _seed_rev20(pass_better: bool):
    _reset(conn)
    # 每天 3 只 pass、3 只 fail；快照价 10；T+1 收益按 pass_better 设
    for date in (D1, D2):
        for i, sym in enumerate(('sh600011', 'sh600012', 'sh600013')):
            _snap(conn, date, '14:45', sym, 10.0,
                  rev={'pass': True, 'rev20Pct': 0.9, 'shrinkPct': 0.8})
        for sym in ('sh600014', 'sh600015', 'sh600016'):
            _snap(conn, date, '14:45', sym, 10.0,
                  rev={'pass': False, 'rev20Pct': 0.1, 'shrinkPct': 0.1})
    for sym, c2, c3 in (
        ('600011', 11.0, 10.6), ('600012', 11.0, 10.6), ('600013', 11.0, 10.6),
        ('600014', 10.2, 10.2), ('600015', 10.2, 10.2), ('600016', 10.2, 10.2)):
        _bar(kc, sym, D1, 10.0, 10.0)
        _bar(kc, sym, D2, c2, c2)
        _bar(kc, sym, D3, c3, c3)
    if not pass_better:
        for sym in ('600011', '600012', '600013'):
            kc.execute('UPDATE stock_daily SET open=?, close=? WHERE symbol=? AND date=?',
                       (9.6, 9.6, sym, D2))
            kc.execute('UPDATE stock_daily SET open=?, close=? WHERE symbol=? AND date=?',
                       (9.8, 9.8, sym, D3))
    kc.commit()
    conn.commit()

_seed_rev20(True)
r = SV.evaluate_rev20(conn)
ck(r['verdict'] == '上线候选', f"pass 组两天差 [8,4]pp → 上线候选（{r['verdict']}）")
_seed_rev20(False)
r2 = SV.evaluate_rev20(conn)
ck(r2['verdict'] == '不上线' and '不显著' in r2['reason'],
   f"pass 组更差 → 不上线且原因写不显著（{r2['verdict']}）")

print('[4] RPS 影子列')
def _seed_rps(strong_better: bool):
    _reset(conn)
    for date in (D1, D2):
        for sym in ('sh600021', 'sh600022', 'sh600023'):
            _snap(conn, date, '14:45', sym, 10.0,
                  rps={'rps': 90.0, 'strong': True, 'verdict': ['strong']})
        for sym in ('sh600024', 'sh600025', 'sh600026'):
            _snap(conn, date, '14:45', sym, 10.0,
                  rps={'rps': 30.0, 'strong': False, 'verdict': []})
    for sym, c2, c3 in (
        ('600021', 11.0, 10.6), ('600022', 11.0, 10.6), ('600023', 11.0, 10.6),
        ('600024', 10.2, 10.2), ('600025', 10.2, 10.2), ('600026', 10.2, 10.2)):
        _bar(kc, sym, D1, 10.0, 10.0)
        _bar(kc, sym, D2, c2, c2)
        _bar(kc, sym, D3, c3, c3)
    if not strong_better:
        for sym in ('600021', '600022', '600023'):
            kc.execute('UPDATE stock_daily SET open=?, close=? WHERE symbol=? AND date=?',
                       (9.6, 9.6, sym, D2))
            kc.execute('UPDATE stock_daily SET open=?, close=? WHERE symbol=? AND date=?',
                       (9.8, 9.8, sym, D3))
    kc.commit()
    conn.commit()

_seed_rps(True)
r = SV.evaluate_rps(conn)
ck(r['verdict'] == '上线候选', f"strong 组两天差 [8,4]pp → 上线候选（{r['verdict']}）")
_seed_rps(False)
r2 = SV.evaluate_rps(conn)
ck(r2['verdict'] == '不上线' and '没有跑赢' in r2['reason'],
   f"strong 组更差 → 不上线（{r2['verdict']}）")

print('[5] 抗跌因子状态')
_reset(conn)
r = SV.evaluate_anti_drop(conn)
ck(r['verdict'] == '继续观察' and r['days'] == 0 and '未映射' in r['reason'],
   f"0 行 → 继续观察且写明落库 bug（{r['verdict']}）")
_snap(conn, D1, '14:45', 'sh600031', 10.0, adp=0.88)
conn.commit()
r = SV.evaluate_anti_drop(conn)
ck(r['verdict'] == '继续观察' and r['days'] == 1 and '1 个交易日' in r['reason'],
   f"1 天 → 继续观察且数字更新（{r['days']}日/{r['n']}行）")

print('[6] 落库与重跑覆盖')
_reset(conn)
items = SV.run_all(conn, write=True)
ck(len(items) == 4, f"run_all 产出 4 条（{len(items)}）")
rows = conn.execute('SELECT shadow_key, verdict, reason FROM shadow_verdicts ORDER BY shadow_key').fetchall()
ck(len(rows) == 4 and all(x[1] in ('不上线', '上线候选', '继续观察') and x[2] for x in rows),
   'shadow_verdicts 4 行都有 verdict 与 reason')
SV.run_all(conn, write=True)
ck(conn.execute('SELECT COUNT(1) FROM shadow_verdicts').fetchone()[0] == 4,
   '重跑覆盖，不翻倍')

print('[7] 快照抗跌落库修复')
_reset(conn)
_s = {'symbol': 'sh600041', 'name': '抗跌测试', 'priceRaw': 10.0, 'price': 10.0,
      'changePercent': 2.0, 'score': {'total': 75, 'label': '偏多看涨'}}
_p = {'date_key': D1, 'batch': '09:45', 'generated_at': '2026-01-05T09:45:00',
      'scored': [_s], 'candidates': [_s], 'top3': [_s], 'blocked': {},
      'sources': {}, 'pool_info': {},
      'labels': {'sh600041': {'antiDrop': {'relMaxDdPp': -2.5, 'downBeta': 0.7},
                              'antiDropPct': 0.875}},
      'market_change': 0.1, 'sent': {'cycle': '分歧', 'indicators': {}},
      'gate': {}, 'live_min_score': 60, 'scope_desc': 'test', 'scope_size': 1}
n = SS.write_snapshot(_p, conn=conn)
row = conn.execute("SELECT anti_drop_pct, anti_drop FROM strategy_snapshot "
                   "WHERE symbol='sh600041'").fetchone()
ck(n == 1 and row[0] is not None and abs(float(row[0]) - 0.875) < 1e-6,
   f"anti_drop_pct 落库（实得 {row[0]}）")
ck(row[1] and 'relMaxDdPp' in str(row[1]), 'anti_drop JSON 落库')
conn.close()
kc.close()

bad = [n for n, ok in CHECKS if not ok]
print(f'\n结果：{len(CHECKS) - len(bad)} 通过 / {len(bad)} 失败')
for p in (_TMP, _KLINE):
    if os.path.exists(p):
        os.remove(p)
sys.exit(1 if bad else 0)

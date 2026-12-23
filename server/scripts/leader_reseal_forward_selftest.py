"""leader_reseal_forward_selftest.py - 龙头「分歧转一致」前向台账回归（2026-12-19）

覆盖：
  [1] 纯函数：跌停价、入场→次日 OHLC 毛收益、T+1 一字跌停标记、entry<=0 不编数
  [2] 回填端到端（临时主库 + 临时日K库）：done/pending、收益数值、幂等重跑不翻倍
  [3] 老表补列：leader_reseal_log 缺 seal_kind 时 _ensure_table 自动 ALTER
  [4] summary：all / by_trigger / by_seal_kind / by_pushed 分组与净收益扣费
  [5] 开关关闭不写库

不联网、不写真库（业务表走临时库，日K走临时库）。
用法：
    python scripts/leader_reseal_forward_selftest.py
"""
import os
import sqlite3
import sys
import tempfile
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import db.database as D
import services.pick.leader_reseal_forward as LRF

OK = 0
BAD = []


def ck(cond, name):
    global OK
    if cond:
        OK += 1
    else:
        BAD.append(name)
        print(f'  FAIL: {name}')


_TMP_MAIN = os.path.join(tempfile.gettempdir(), 'gupiao_leader_forward_selftest.db')
_TMP_HIS = os.path.join(tempfile.gettempdir(), 'gupiao_leader_forward_his.db')
for _p in (_TMP_MAIN, _TMP_HIS):
    try:
        os.remove(_p)
    except OSError:
        pass
D.use_db_path(_TMP_MAIN)
LRF.KLINE_HISTORY_DB_PATH = _TMP_HIS

# ---------------- [1] 纯函数 ----------------
ck(LRF._limit_down(5.79) == 5.21, '跌停价 5.79×0.9 → 5.21')
ck(LRF._limit_down(10.0) == 9.0, '跌停价 10.0×0.9 → 9.0')
r1 = LRF._calc_returns(5.79, {'date': '2026-12-15', 'open': 6.00, 'high': 6.37, 'low': 5.90,
                              'close': 6.20, 'prev_close': 5.79})
ck(abs(r1['ret_open_pct'] - 3.627) < 0.002 and abs(r1['ret_close_pct'] - 7.081) < 0.002
   and abs(r1['ret_high_pct'] - 10.017) < 0.002 and abs(r1['ret_low_pct'] - 1.900) < 0.002,
   '毛收益：开盘/收盘/最高/最低相对入场价')
ck(r1['t1_yizi_down'] == 0, 'T+1 非一字跌停标记 0')
r2 = LRF._calc_returns(10.0, {'date': '2026-12-18', 'open': 9.0, 'high': 9.0, 'low': 9.0,
                              'close': 9.0, 'prev_close': 10.0})
ck(r2['ret_open_pct'] == -10.0 and r2['t1_yizi_down'] == 1, 'T+1 一字跌停：收益 −10% 且标记 1')
r0 = LRF._calc_returns(0, {'date': '2026-12-18', 'open': 9.0, 'high': 9.0, 'low': 9.0,
                           'close': 9.0, 'prev_close': 10.0})
ck(r0['ret_open_pct'] is None and r0['t1_yizi_down'] == 0, '入场价≤0 不编收益')

# ---------------- 造临时日K库 ----------------
_hconn = sqlite3.connect(_TMP_HIS)
_hconn.execute('CREATE TABLE stock_daily (symbol TEXT, date TEXT, open REAL, high REAL, '
               'low REAL, close REAL, volume REAL, turnover REAL)')
_hconn.executemany('INSERT INTO stock_daily VALUES (?,?,?,?,?,?,?,?)', [
    ('002467', '2026-12-14', 5.26, 5.79, 5.26, 5.79, 1, 1),
    ('002467', '2026-12-15', 6.00, 6.37, 5.90, 6.20, 1, 1),
    ('002268', '2026-12-17', 23.65, 26.02, 23.60, 26.02, 1, 1),
    ('002268', '2026-12-18', 26.50, 27.00, 25.80, 26.80, 1, 1),
    ('002268', '2026-12-21', 27.00, 27.50, 26.50, 27.20, 1, 1),
    ('000818', '2026-12-17', 10.00, 10.00, 9.50, 10.00, 1, 1),
    ('000818', '2026-12-18', 9.00, 9.00, 9.00, 9.00, 1, 1),
    ('603040', '2026-12-18', 27.00, 30.00, 26.80, 30.00, 1, 1),
])
_hconn.commit()
_hconn.close()

# ---------------- 造临时主库 + 触发记录 ----------------
conn = D.get_db_conn()
LRF._ensure_table(conn)
conn.executemany(
    'INSERT INTO leader_reseal_log(push_date,symbol,name,trigger_type,seal_kind,pushed,reason,'
    'price,leader_height,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
    [('2026-12-14', 'sz002467', '二六三', 'reseal', 'reseal', 1, 'pushed', 5.79, 3, 'x'),
     ('2026-12-17', 'sz002268', '电科网安', 'reseal', 'tboard', 1, 'pushed', 26.02, 5, 'x'),
     ('2026-12-17', 'sz000818', '航锦科技', 'reseal', 'reseal', 1, 'pushed', 10.0, 2, 'x'),
     ('2026-12-18', 'sz002268', '电科网安', 'reseal', 'reseal', 0, 'pushed_other', 26.80, 5, 'x'),
     ('2026-12-18', 'sh603040', '新坐标', 'reseal', 'reseal', 0, 'quota', 30.0, 2, 'x')])
conn.commit()
conn.close()

# ---------------- [2] 回填端到端 ----------------
res = LRF.backfill(day='2026-12-18', now=datetime(2026, 12, 18, 20, 56, 0))
ck(res['ok'] and res['scanned'] == 5 and res['filled'] == 4 and res['pending'] == 1,
   f"回填：4 条完成 / 1 条待补（实际 {res}）")
conn = D.get_db_conn()
rows = {r[0] + '|' + r[1]: r for r in conn.execute(
    'SELECT push_date, symbol, status, next_date, ret_open_pct, ret_close_pct, ret_high_pct, '
    'ret_low_pct, t1_yizi_down, entry_price FROM leader_reseal_forward').fetchall()}
conn.close()
r2467 = rows['2026-12-14|sz002467']
ck(r2467[2] == 'done' and r2467[3] == '2026-12-15' and abs(r2467[4] - 3.627) < 0.002
   and abs(r2467[5] - 7.081) < 0.002 and r2467[8] == 0, '二六三：12-15 开盘 +3.627% / 收盘 +7.081%')
r0818 = rows['2026-12-17|sz000818']
ck(r0818[2] == 'done' and r0818[4] == -10.0 and r0818[8] == 1, '航锦科技：T+1 一字跌停标记 1')
r603 = rows['2026-12-18|sh603040']
ck(r603[2] == 'pending' and r603[3] is None and r603[4] is None, '无 T+1 日K 的行保持 pending')
ck(rows['2026-12-18|sz002268'][2] == 'done' and rows['2026-12-18|sz002268'][7] is not None,
   '12-18 触发的电科网安已用 12-21 日K回填')

# 幂等重跑
res2 = LRF.backfill(day='2026-12-21', now=datetime(2026, 12, 21, 20, 56, 0))
ck(res2['filled'] == 0 and res2['skipped'] == 4 and res2['pending'] == 1,
   '幂等重跑：不重复回填（filled=0, skipped=4）')
conn = D.get_db_conn()
n_rows = conn.execute('SELECT COUNT(1) FROM leader_reseal_forward').fetchone()[0]
conn.close()
ck(n_rows == 5, '幂等重跑：表行数不变（5 行）')

# ---------------- [3] 老表补列 ----------------
conn = D.get_db_conn()
conn.execute('DROP TABLE IF EXISTS leader_reseal_log')
conn.execute("CREATE TABLE leader_reseal_log (push_date TEXT NOT NULL, symbol TEXT NOT NULL, "
             "name TEXT, trigger_type TEXT NOT NULL, price REAL, change_pct REAL, "
             "volume_ratio REAL, leader_height INTEGER, diverge_date TEXT, diverge_kind TEXT, "
             "diverge_chg REAL, window_high REAL, pushed INTEGER NOT NULL DEFAULT 0, "
             "reason TEXT, created_at TEXT, PRIMARY KEY (push_date, symbol))")
LRF._ensure_table(conn)
cols = {r[1] for r in conn.execute('PRAGMA table_info(leader_reseal_log)').fetchall()}
conn.commit()
conn.close()
ck('seal_kind' in cols, '老库 leader_reseal_log 缺 seal_kind 时自动补列')
# 重建完整日志表供 summary 用
conn = D.get_db_conn()
conn.execute('DROP TABLE leader_reseal_log')
conn.execute('DROP TABLE leader_reseal_forward')
conn.close()
conn = D.get_db_conn()
LRF._ensure_table(conn)
conn.executemany(
    'INSERT INTO leader_reseal_log(push_date,symbol,name,trigger_type,seal_kind,pushed,reason,'
    'price,leader_height,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
    [('2026-12-14', 'sz002467', '二六三', 'reseal', 'reseal', 1, 'pushed', 5.79, 3, 'x'),
     ('2026-12-17', 'sz002268', '电科网安', 'reseal', 'tboard', 1, 'pushed', 26.02, 5, 'x'),
     ('2026-12-17', 'sz000818', '航锦科技', 'reseal', 'reseal', 1, 'pushed', 10.0, 2, 'x'),
     ('2026-12-18', 'sz002268', '电科网安', 'reseal', 'reseal', 0, 'pushed_other', 26.80, 5, 'x'),
     ('2026-12-18', 'sh603040', '新坐标', 'reseal', 'reseal', 0, 'quota', 30.0, 2, 'x')])
conn.commit()
conn.close()
LRF.backfill(day='2026-12-18', now=datetime(2026, 12, 18, 20, 56, 0))

# ---------------- [4] summary ----------------
s = LRF.summary(days=30, as_of='2026-12-21')
ck(s['all']['n'] == 4 and s['pending'] == 1, 'summary：4 条已回填 / 1 条待补')
ck(s['all']['win_open_pct'] == 75.0, f"summary：次日开盘胜率 75%（实际 {s['all']['win_open_pct']}）")
ck(abs(s['all']['avg_open_gross'] - (-0.946)) < 0.01, f"summary：开盘毛均值约 −0.946（实际 {s['all']['avg_open_gross']}）")
ck(abs(s['all']['avg_open_net'] - (-1.098)) < 0.01, 'summary：净收益 = 毛 − 0.152%')
ck(s['all']['t1_yizi_down'] == 1, 'summary：T+1 一字跌停计数 1')
ck(s['by_trigger'].get('reseal', {}).get('n') == 4, 'summary：按触发类型分组 reseal n=4')
ck(s['by_seal_kind'].get('tboard', {}).get('n') == 1, 'summary：按封板形态分组 tboard n=1')
ck(s['by_pushed'].get('pushed', {}).get('n') == 3 and s['by_pushed'].get('blocked', {}).get('n') == 1,
   'summary：按是否推送分组 pushed n=3 / blocked n=1')

# ---------------- [5] 开关关闭 ----------------
LRF.LEADER_RESEAL_FORWARD_ENABLED = False
r_off = LRF.run_daily(day='2026-12-21')
LRF.LEADER_RESEAL_FORWARD_ENABLED = True
ck(r_off == {'ok': False, 'reason': 'disabled'}, '开关关闭时不回填')

print(f'\n结果：{OK} 通过 / {len(BAD)} 失败')
if BAD:
    for b in BAD:
        print('  -', b)
    sys.exit(1)
print('全部通过')

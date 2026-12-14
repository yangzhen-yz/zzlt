"""universe_sync_scope_selftest.py - 数据范围与选票范围解耦 + 市值本地化（2026-12-14）

守的不变量（用户「西安饮食这类票你发现不了吗」）：
  1. `sync_symbols()` = 主板 + 非ST，**不看市值**；`eligible_symbols()` 仍然含市值。
     这是 B 方案：市值是"能不能买"，不是"要不要存数据"。原行为下市值跌破下限就冻结
     增量同步，涨回来既没新日K也算不出新市值 —— 西安饮食 10-16 断档、12-07 涨停时
     总市值已 35.8 亿仍进不来（同日实测 50 只同类）。
  2. 日K同步 / 覆盖率分母 / 收盘快照 / 流动性统计四处都跟 `sync_symbols()` 走，
     不再各用一套分母（否则同步 3053 只、分母 2329 只，覆盖率能算出 >100%）。
  3. `market_cap.cap_map()` 用「总股本 × 最近收盘价」本地重算（C 方案），零外部请求；
     取不到总股本或近期收盘价的票退回表内旧值（宁旧不空）。
  4. `gap_symbols()` 能点出断档票（实测 728 只），供 `--gaps-only` 补齐。
  5. 开关关掉时逐字节回到旧行为。

全程临时库（tempfile）：不碰生产库、不写任何线上表。
"""
import os
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

PASS, FAIL = [], []


def ck(cond, msg):
    (PASS if cond else FAIL).append(msg)


# ---- 临时日K库：主板大市值 / 主板小市值 / 创业板 / 断档票 ----
tmp = tempfile.mkdtemp(prefix='syncscope_')
KL = os.path.join(tmp, 'k.db')
conn = sqlite3.connect(KL)
conn.executescript('''
CREATE TABLE stock_daily (id INTEGER PRIMARY KEY, symbol TEXT, date TEXT,
                          open REAL, high REAL, low REAL, close REAL,
                          volume REAL, turnover REAL);
CREATE TABLE stock_market_cap (symbol TEXT PRIMARY KEY, name TEXT,
                               total_cap REAL, float_cap REAL,
                               total_shares REAL, updated_date TEXT);
''')
LATEST = '2026-12-11'
rows = [
    # 大市值主板，日K到最新
    ('600001', '2026-12-11', 30.0), ('600001', '2026-12-10', 29.0),
    # 小市值主板（表内 20 亿 < 35 亿），日K也到最新 → 旧口径会被剔除
    ('000001', '2026-12-11', 10.0), ('000001', '2026-12-10', 9.8),
    # 小市值主板 + 断档（停在 10-15）
    ('000002', '2026-10-15', 5.95),
    # 创业板（任何口径都不该进）
    ('300001', '2026-12-11', 20.0),
]
for sym, d, c in rows:
    conn.execute('INSERT INTO stock_daily(symbol,date,open,high,low,close,volume,turnover) '
                 'VALUES(?,?,?,?,?,?,?,?)', (sym, d, c, c, c, c, 1e6, 1e8))
caps = [
    ('600001', '大市值股', 60e9, 50e9, 2e9, '2026-11-29'),    # 30 元 × 20 亿股 = 600 亿
    ('000001', '小市值股', 2e9, 1.8e9, 1e8, '2026-11-29'),    # 10 元 × 1 亿股 = 10 亿
    ('000002', '断档股', 3.4e9, 3e9, 5.7e8, '2026-12-06'),    # 无近期收盘价 → 用旧值
]
for r in caps:
    conn.execute('INSERT INTO stock_market_cap VALUES(?,?,?,?,?,?)', r)
conn.commit()
conn.close()

from services.data import market_cap as M  # noqa: E402
from services.data import universe as U  # noqa: E402
from services.data.kline_history import HistoryKlineEngine  # noqa: E402

M.KLINE_HISTORY_DB_PATH = KL
U.KLINE_HISTORY_DB_PATH = KL
U._DB_SYMBOLS_CACHE.update(fp='', value=[])
U._SYNC_CACHE.update(ts=0.0, value=[])
U._SCOPE_CACHE.update(ts=0.0, value=[])
M._CAP_CACHE = None
M._CAP_LOCAL_FP = ''

# ---- 1. 两个范围的口径差异 ----
sync = set(U.sync_symbols())
elig = set(U.eligible_symbols())
ck('000001' in sync, '数据范围含小市值主板票 000001（不含市值过滤）')
ck('000001' not in elig, '选票范围剔除小市值 000001（市值 10 亿 < 35 亿）')
ck('600001' in elig, '大市值主板 600001 两个范围都在')
ck('300001' not in sync and '300001' not in elig, '创业板 300001 两个范围都不在（主板条件仍生效）')
ck(len(sync) >= len(elig), f'数据范围 ≥ 选票范围（{len(sync)} vs {len(elig)}）')

# ---- 2. 市值本地化：总股本 × 最近收盘价 ----
cm = M.cap_map()
ck(abs(cm.get('000001', 0) - 1e9) < 1.0,
   f'000001 市值本地重算 = 1e8 股 × 10 元 = 10 亿（实际 {cm.get("000001", 0)/1e8:.2f} 亿）')
ck(abs(cm.get('600001', 0) - 6e10) < 1.0,
   f'600001 市值本地重算 = 2e9 股 × 30 元 = 600 亿（实际 {cm.get("600001", 0)/1e8:.2f} 亿）')
ck(abs(cm.get('000002', 0) - 3.4e9) < 1.0,
   f'000002 断档（无近期收盘价）退回表内旧值 34 亿（实际 {cm.get("000002", 0)/1e8:.2f} 亿）')

# 关掉本地化 → 逐字节回到只读 total_cap
M.local_compute_enabled = lambda: False
M._CAP_CACHE = None
cm_old = M.cap_map()
ck(abs(cm_old.get('000001', 0) - 2e9) < 1.0,
   f'开关关掉时 000001 回到表内旧值 20 亿（实际 {cm_old.get("000001", 0)/1e8:.2f} 亿）')
M.local_compute_enabled = lambda: True
M._CAP_CACHE = None

# ---- 3. 断档票清单 ----
eng = HistoryKlineEngine(KL)
gaps = eng.gap_symbols()
eng.close()
ck('000002' in gaps, '断档票清单含停在 10-15 的 000002')
ck('600001' not in gaps, '日K到最新的 600001 不在断档清单里')

# ---- 4. 源码接线守卫：四处范围口径都改过来了 ----
ROOT = os.path.join(os.path.dirname(__file__), '..')
src_eod = open(os.path.join(ROOT, 'services', 'data', 'eod_snapshot.py'), encoding='utf-8').read()
src_liq = open(os.path.join(ROOT, 'services', 'data', 'liquidity.py'), encoding='utf-8').read()
src_kh = open(os.path.join(ROOT, 'services', 'data', 'kline_history.py'), encoding='utf-8').read()
src_uni = open(os.path.join(ROOT, 'services', 'data', 'universe.py'), encoding='utf-8').read()
ck('universe.sync_symbols()' in src_eod, '收盘快照清单走 sync_symbols（不再跟市值层）')
ck('universe.sync_symbols()' in src_liq, '流动性统计范围走 sync_symbols')
ck(src_kh.count('universe.sync_symbols()') >= 1, '覆盖率分母走 sync_symbols')
ck('KLINE_SYNC_IGNORE_CAP' in src_kh, '同步清单受 KLINE_SYNC_IGNORE_CAP 开关控制（可回退）')
ck('def sync_symbols()' in src_uni and 'def eligible_symbols(' in src_uni,
   '两个范围函数同时存在（数据范围 / 选票范围）')

# ---- 5. 开关默认值 ----
from app.cfg_universe import KLINE_SYNC_IGNORE_CAP, MARKET_CAP_LOCAL_COMPUTE  # noqa: E402
ck(KLINE_SYNC_IGNORE_CAP is True, 'KLINE_SYNC_IGNORE_CAP 默认 True（同步不看市值）')
ck(MARKET_CAP_LOCAL_COMPUTE is True, 'MARKET_CAP_LOCAL_COMPUTE 默认 True（市值本地重算）')

print(f'===== 结果：{len(PASS)} 通过 / {len(FAIL)} 失败 =====')
for b in FAIL:
    print('  [X]', b)
if FAIL:
    sys.exit(1)
print('全部通过')

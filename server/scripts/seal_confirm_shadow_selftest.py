"""seal_confirm_shadow_selftest.py - 封板确认腿影子的回归自测（2026-12-14，P0-1）

守的不变量：
  ① 三态判定必须边界精确——涨停价按前收精确算（主板 10% / 创业 20%）、触板看最高价、封死看收盘价、
     **缺数据一律 None 不许当 0**（把"没数据"算成"未触板"会把整条腿的分子分母都改错）；
  ② 涨停池代理（first_seal/zhaban/seal_fund）取不到就留空，**绝不填 0**（0 会被读成"零炸板/零封单"）；
  ③ 隔夜腿＝推荐价→次日开盘，用涨幅比值算（不碰复权混算），无 T+1 留 NULL；
  ④ 重跑幂等（rec_date+symbol），**不碰已回填的隔夜腿与缺口**（COALESCE 不抹哨兵）；
  ⑤ 开关关掉 → 不建表不写行，逐字节等于改造前；
  ⑥ 判据预注册三条（配对日数 / 差值 / 按日 t），单日样本再好、零方差 t 算不出都不许放行；
     **封死组买不到，只描述不进判据**（把它算进期望就是被否掉的"封板幻觉"）；
  ⑦ 影子绝不接进动作链：推荐/推送源码里不许出现 seal_confirm。

全程临时库（use_db_path）+ 临时日K库，真库只读打开做泄漏检查，一个字节都没写。
"""
import os
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

_TMP = os.path.join(tempfile.gettempdir(), f'seal_confirm_{os.getpid()}.db')
_KLINE = os.path.join(tempfile.gettempdir(), f'seal_confirm_kline_{os.getpid()}.db')


def _cleanup_tmp():
    """自测建的临时库每个约 0.5MB，跑完就删（失败退出也删），不在 %TEMP% 里越攒越多。"""
    for _p in (_TMP, _KLINE):
        for _suf in ('', '-wal', '-shm'):
            try:
                os.remove(_p + _suf)
            except OSError:
                pass


_cleanup_tmp()
import atexit                                        # noqa: E402
atexit.register(_cleanup_tmp)

import db.database as dbmod                            # noqa: E402
_ORIG = dbmod.SQLITE_DB_PATH
dbmod.use_db_path(_TMP)
dbmod.init_db()

import app.config as cfg                               # noqa: E402
cfg.KLINE_HISTORY_DB_PATH = _KLINE
from services.pick import seal_confirm_shadow as scs   # noqa: E402
from services.support import app_settings              # noqa: E402

PASS, FAIL = [], []


def ck(cond, msg):
    (PASS if cond else FAIL).append(msg)
    print(f"  [{'OK' if cond else 'XX'}] {msg}")


def near(a, b, tol=1e-6):
    return a is not None and b is not None and abs(a - b) <= tol


# ── 造数：主库三张表 + 日K ───────────────────────────────────────────────────
_REC = '2026-12-01'
c = sqlite3.connect(_TMP)
c.execute('''CREATE TABLE IF NOT EXISTS limit_pool_daily (
    trade_date TEXT, pool TEXT, symbol TEXT, name TEXT, change_pct REAL, price REAL,
    seal_fund REAL, turnover REAL, lianban INTEGER, first_seal TEXT, last_seal TEXT,
    zhaban INTEGER, raw TEXT, created_at TEXT)''')
# init_db() 在临时库里不建 strategy_snapshot（真库由迁移建），这里按用到的列补一张
c.execute('''CREATE TABLE IF NOT EXISTS strategy_snapshot (
    snap_date TEXT, batch TEXT, symbol TEXT, name TEXT, rank INTEGER, stage TEXT,
    blocked_by TEXT, score REAL, intraday_score REAL, trend_score REAL, label TEXT,
    change_percent REAL)''')
# 推荐票：600001 封死 / 600002 炸板 / 600003 未触板 / 600004 当日无日K / 300001 创业板封死
for sym, name, px, chg, score in (('sh600001', '甲', 11.0, 9.9, 72.0),
                                  ('sh600002', '乙', 21.6, 8.0, 68.0),
                                  ('sh600003', '丙', 5.15, 3.0, 61.0),
                                  ('sh600004', '丁', 8.0, 4.0, 60.0),
                                  ('sz300001', '戊', 12.0, 19.8, 75.0)):
    c.execute('''INSERT INTO daily_recommendations
        (rec_date, symbol, name, price, change_percent, score, sort_order, buy_timing, batch_ref)
        VALUES (?,?,?,?,?,?,?,?,?)''',
        (_REC, sym, name, px, chg, score, 0, '{"action":"buy"}', 'B1'))
# 当时可见的最后一批快照（14:45）
for sym, batch, chg in (('sh600001', '14:45', 9.95), ('sh600002', '14:45', 6.0),
                        ('sh600003', '14:45', 3.2), ('sz300001', '14:45', 19.9)):
    c.execute('INSERT INTO strategy_snapshot (snap_date, batch, symbol, name, change_percent) '
              'VALUES (?,?,?,?,?)', (_REC, batch, sym, 'x', chg))
# 涨停池代理：只给封死的两只，炸板票不在池里（代理必须留空，不许填 0）
c.execute("INSERT INTO limit_pool_daily (trade_date,pool,symbol,first_seal,zhaban,seal_fund) "
          "VALUES (?,?,?,?,?,?)", (_REC, 'zt', '600001', '093012', 0, 1.2e8))
c.execute("INSERT INTO limit_pool_daily (trade_date,pool,symbol,first_seal,zhaban,seal_fund) "
          "VALUES (?,?,?,?,?,?)", (_REC, 'zt', '300001', '100500', 2, 3.0e7))
c.commit()
c.close()

kc = sqlite3.connect(_KLINE)
kc.execute('CREATE TABLE stock_daily (symbol TEXT, date TEXT, open REAL, high REAL, low REAL, '
           'close REAL, PRIMARY KEY(symbol, date))')
kc.executemany('INSERT INTO stock_daily VALUES (?,?,?,?,?,?)', [
    # 600001：前收 10.00 → 涨停 11.00；当日封死；次日开 11.5
    ('600001', '2026-11-30', 9.9, 10.0, 9.8, 10.0),
    ('600001', '2026-12-01', 10.2, 11.0, 10.1, 11.0),
    ('600001', '2026-12-02', 11.5, 11.8, 11.2, 11.6),
    # 600002：前收 20.00 → 涨停 22.00；触板但收 21.20（炸板）；次日开 20.9
    ('600002', '2026-11-30', 19.9, 20.0, 19.8, 20.0),
    ('600002', '2026-12-01', 20.5, 22.0, 20.3, 21.2),
    ('600002', '2026-12-02', 20.9, 21.1, 20.5, 20.6),
    # 600003：前收 5.00 → 涨停 5.50；全天最高 5.30（未触板）
    ('600003', '2026-11-30', 4.95, 5.0, 4.9, 5.0),
    ('600003', '2026-12-01', 5.05, 5.30, 5.0, 5.20),
    ('600003', '2026-12-02', 5.25, 5.4, 5.2, 5.3),
    # 300001：前收 10.00 → 创业板涨停 12.00；当日封死
    ('300001', '2026-11-30', 9.9, 10.0, 9.8, 10.0),
    ('300001', '2026-12-01', 10.5, 12.0, 10.4, 12.0),
    ('300001', '2026-12-02', 12.3, 12.9, 12.1, 12.5),
    # 600005：只有当日一根（无昨收）→ 前收缺，判定必须 None
    ('600005', '2026-12-01', 8.0, 8.3, 7.9, 8.1),
])
kc.commit()
kc.close()

# ========== [1] 纯函数边界 ==========
print('[1] 涨停价 / 触板 / 封死 / 三态 边界；缺数据一律 None 不当 0')
ck(near(scs.limit_price(10.0, 'sh600001'), 11.0) and near(scs.limit_price(10.0, 'sz300001'), 12.0),
   '涨停价按前收精确算：主板 10.00→11.00、创业板 10.00→12.00')
ck(scs.limit_price(None, 'sh600001') is None and scs.limit_price(0, 'sh600001') is None,
   '缺前收 → None（不当 0）')
ck(scs.touched_limit(11.0, 10.0, 'sh600001') == 1 and scs.touched_limit(10.99, 10.0, 'sh600001') == 0,
   '触板看最高价：11.00 达涨停=1、10.99=0')
ck(scs.touched_limit(None, 10.0, 'sh600001') is None and scs.touched_limit(11.0, None, 'sh600001') is None,
   '缺最高价/缺前收 → None（把"没数据"当"未触板"会把整条腿算错）')
ck(scs.sealed_at_close(11.0, 10.0, 'sh600001') == 1 and scs.sealed_at_close(10.99, 10.0, 'sh600001') == 0,
   '封死看收盘价：11.00=1、10.99=0')
ck(scs.state_of(1, 1) == 'sealed' and scs.state_of(1, 0) == 'zhaban'
   and scs.state_of(0, 0) == 'none' and scs.state_of(0, 1) == 'sealed'
   and scs.state_of(None, 1) is None,
   '三态：封死 / 炸板 / 未触板；任一缺值 → None')
ck(near(scs.gap_pct(11.5, 11.0), 4.545454, 1e-4) and scs.gap_pct(None, 11.0) is None
   and scs.gap_pct(11.5, 0) is None,
   '隔夜缺口＝次日开盘/当日收盘−1；缺数据/除零 → None')

# ========== [2] build_rows 纯计算 ==========
print('[2] build_rows：三态、当时可见、代理留空、缺日K')
c = sqlite3.connect(_TMP)
_recs = scs._read_recs(c, _REC)
_batch = scs._read_seal_batch(c, _REC)
_pool = scs._read_pool(c, _REC)
c.close()
_bars = scs._read_bars(sorted({str(x['symbol'])[-6:] for x in _recs}))
_rows = scs.build_rows(_REC, _recs, _batch, _pool, _bars)
_by = {r['symbol']: r for r in _rows}
ck(_by['sh600001']['state'] == 'sealed' and _by['sh600001']['touched'] == 1
   and _by['sh600001']['seal_close'] == 1, '甲 600001 → sealed（最高与收盘都在涨停价）')
ck(_by['sh600002']['state'] == 'zhaban' and _by['sh600002']['touched'] == 1
   and _by['sh600002']['seal_close'] == 0, '乙 600002 → zhaban（触板但没封住）')
ck(_by['sh600003']['state'] == 'none' and _by['sh600003']['touched'] == 0, '丙 600003 → none（未触板）')
ck(_by['sz300001']['state'] == 'sealed', '戊 300001 → sealed（创业板按 20% 板幅算，不是 10%）')
ck(_by['sh600001']['seal_last_batch'] == 1 and _by['sh600002']['seal_last_batch'] == 0,
   '当时可见：最后一批涨幅达涨停才记 1（甲 9.95% / 乙 6.0%）')
ck(_by['sh600001']['first_seal'] == '093012' and _by['sh600001']['zhaban'] == 0
   and _by['sh600002']['first_seal'] == '' and _by['sh600002']['zhaban'] is None
   and _by['sh600002']['seal_fund'] is None,
   '代理取不到就留空，**不填 0**（乙是炸板票、不在涨停池里）')
ck(near(_by['sh600002']['close_ret_pct'], -1.851851, 1e-4),
   f'推荐价→当日收盘 用涨幅比值算（乙 8.0%→6.0% = −1.852%），实得 {_by["sh600002"]["close_ret_pct"]}')
ck('未同步' in _by['sh600004']['note'] and _by['sh600004']['state'] == ''
   and _by['sh600004']['touched'] is None,
   '丁 当日无日K → note 标明、三态留空（不当"未触板"）')

# ========== [3] build_heals 纯计算 ==========
print('[3] build_heals：隔夜腿与缺口；无 T+1 留 NULL')
_pending = [(_REC, 'sh600001', 9.9, None, None),
            (_REC, 'sh600002', 8.0, None, None),
            (_REC, 'sh600005', 4.0, None, None)]
_heals = {(h['rec_date'], h['symbol']): h for h in scs.build_heals(_pending, _bars)}
_h1 = _heals.get((_REC, 'sh600001'))
ck(_h1 is not None and near(_h1['gap_pct'], 4.545454, 1e-4) and _h1['next_open_date'] == '2026-12-02',
   f'甲 次日缺口 4.545% 且带 T+1 日期，实得 {_h1}')
_he2 = _heals.get((_REC, 'sh600002'))
ck(_he2 is not None and _he2['next_open_ret_pct'] is not None,
   f'乙 隔夜腿能算（推荐价→次日开盘），实得 {_he2 and _he2["next_open_ret_pct"]}')
ck((_REC, 'sh600005') not in _heals, '无 T+1 的票不进回补（继续留 NULL，不填 0）')

# ========== [4] run_daily 端到端 + 幂等 + COALESCE ==========
print('[4] run_daily：落库 / 幂等重跑 / COALESCE 不抹哨兵')
r4 = scs.run_daily(rec_date=_REC)
ck(r4.get('symbols') == 5 and r4.get('written') == 5, f'落 5 只（写 5 行），实得 {r4}')
c = sqlite3.connect(_TMP)
n4 = c.execute('SELECT COUNT(*) FROM seal_confirm_shadow').fetchone()[0]
st4 = dict(c.execute('SELECT state, COUNT(*) FROM seal_confirm_shadow GROUP BY state').fetchall())
c.close()
ck(n4 == 5, f'表里 5 行（幂等键 rec_date+symbol），实得 {n4}')
ck(st4.get('sealed') == 2 and st4.get('zhaban') == 1 and st4.get('none') == 1,
   f'三态分布对得上（封死 2 / 炸板 1 / 未触板 1 / 缺日K 1），实得 {st4}')
r4b = scs.run_daily(rec_date=_REC)
c = sqlite3.connect(_TMP)
n4b = c.execute('SELECT COUNT(*) FROM seal_confirm_shadow').fetchone()[0]
c.execute("UPDATE seal_confirm_shadow SET next_open_ret_pct=999.0 WHERE symbol='sh600001'")
c.commit()
c.close()
ck(n4b == 5, f'重跑不翻倍，实得 {n4b}')
scs.run_daily(rec_date=_REC)
c = sqlite3.connect(_TMP)
sent = c.execute("SELECT next_open_ret_pct FROM seal_confirm_shadow WHERE symbol='sh600001'").fetchone()[0]
c.close()
ck(sent == 999.0, f'重跑不碰已回填的隔夜腿（哨兵 999 还在），实得 {sent}')

# ========== [5] 开关关掉 = 改造前 ==========
print('[5] SEAL_CONFIRM_SHADOW_ENABLED=False → 不建表、不写行')
c = sqlite3.connect(_TMP)
c.execute('DROP TABLE seal_confirm_shadow')
c.commit()
c.close()
cfg.SEAL_CONFIRM_SHADOW_ENABLED = False
r5 = scs.run_daily(rec_date=_REC)
c = sqlite3.connect(_TMP)
tbl5 = c.execute("SELECT name FROM sqlite_master WHERE name='seal_confirm_shadow'").fetchone()
c.close()
ck(r5.get('enabled') is False and r5.get('written') == 0, f'认开关，实得 {r5}')
ck(tbl5 is None, '表都没建（不是建了空表），逐字节等于改造前')
cfg.SEAL_CONFIRM_SHADOW_ENABLED = True
scs.run_daily(rec_date=_REC)   # 第一轮写行（隔夜腿留 NULL）
scs.run_daily(rec_date=_REC)   # 第二轮自愈回补（pending 才看得到刚写的行）

# ========== [6] evaluate 判据 ==========
print('[6] evaluate：配对日不足不放行；封死组不进判据；20 配对日+差值+t 才放行；零方差反证')


def _ins(date, symbol, state, nxt, gap=None):
    c = sqlite3.connect(_TMP)
    c.execute('''INSERT INTO seal_confirm_shadow
        (rec_date,symbol,name,state,next_open_ret_pct,gap_pct,created_at,updated_at)
        VALUES (?,?,?,?,?,?,?,?)''',
        (date, symbol, '合成', state, nxt, gap, '2026-12-14 00:00:00', '2026-12-14 00:00:00'))
    c.commit()
    c.close()


ev = scs.evaluate()
ck(ev['ready'] is False and ev['pass'] is False and ev['paired_days'] == 1,
   f'真实样本只 1 个配对日 → ready=False/pass=False，实得 paired_days={ev["paired_days"]}')
ck('sealed' in ev['states'] and ev['states']['sealed']['n'] >= 1,
   f'封死组只作描述（states 里有它），实得 {ev["states"].get("sealed")}')
ck('sealed_gap' in ev and ev['sealed_gap'].get('n', 0) >= 1
   and '买不到' in ev['sealed_gap'].get('note', ''),
   f'封死组的隔夜缺口单列且注明"买不到"，实得 {ev["sealed_gap"]}')
# 反证：只塞封死票的日子不能当配对日
_ins('2026-12-03', '999901', 'sealed', 5.0, 3.0)
_ins('2026-12-03', '999902', 'sealed', 4.0, 2.0)
ev2 = scs.evaluate()
ck(ev2['paired_days'] == ev['paired_days'],
   f'只有封死票的一天不算配对日（买不到的不进判据），实得 {ev2["paired_days"]}')
# 20 个配对日：剔除炸板后更好（每天 炸板 −3.0 / 未触板 +1.0 → 差 2.0）
for i in range(20):
    d = f'2027-03-{i + 1:02d}'
    _ins(d, f'9996{i * 2 + 1:02d}', 'none', 1.0 + (i % 3) * 0.1)
    _ins(d, f'9996{i * 2 + 2:02d}', 'zhaban', -3.0)
evp = scs.evaluate(forward_from='2027-03-01')
ck(evp['paired_days'] == 20 and evp['ready'] is True,
   f'20 配对日 → ready=True，实得 {evp["paired_days"]}')
ck(evp['pass'] is True and evp['checks']['gap_ok'] is True and evp['checks']['t_ok'] is True,
   f'剔除炸板后净均值−现状 ≥0.30pp 且按日 t≥2 → pass=True，实得 {evp["checks"]} / '
   f'gap={evp["paired"]["gap_mean_pp"]}')
# 零方差 20 日：天数/差值都够但 t 算不出 → 不放行（反证）
for i in range(20):
    d = f'2027-04-{i + 1:02d}'
    _ins(d, f'9995{i * 2 + 1:02d}', 'none', 1.0)
    _ins(d, f'9995{i * 2 + 2:02d}', 'zhaban', 0.0)
evz = scs.evaluate(forward_from='2027-04-01')
ck(evz['paired_days'] == 20 and evz['checks']['days_ok'] is True
   and evz['checks']['gap_ok'] is True and evz['checks']['t_ok'] is False and evz['pass'] is False,
   f'零方差 20 日：天数/差值都够但 t 算不出 → 不放行（反证），实得 {evz["checks"]}')
evf = scs.evaluate(forward_from='2027-05-01')
ck(evf['paired_days'] == 0 and evf['ready'] is False and evf['rows'] == 0,
   f'forward_from 之后无数据 → 空钟，实得 {evf["paired_days"]}')
ck('0.3' in ev['rule'] and '20' in ev['rule'] and 'forward_from' in ev['clockRule'],
   f'判据原文带预注册数字与前向起点要求，实得 {ev["rule"]}')

# ========== [7] SPEC / cfg / 调度 / 源码守卫 ==========
print('[7] SPEC 注册、cfg 默认、调度接线、影子没接进动作链')
spec = {s['key']: s for s in app_settings.SPEC}
s = spec.get('seal_confirm_shadow_enabled')
ck(s is not None and s.get('cfg') == 'SEAL_CONFIRM_SHADOW_ENABLED'
   and s.get('kind') == 'bool' and s.get('live') is True,
   f'配置页能热改这个开关，实得 {s and {k: s.get(k) for k in ("cfg", "kind", "live")}}')
ck(getattr(cfg, 'SEAL_CONFIRM_SHADOW_ENABLED', None) is True, 'cfg 默认开（只记录类影子惯例）')
ck(getattr(cfg, 'SEAL_CONFIRM_SHADOW_TIME', None) == '20:55', '落库时刻 20:55（龙头回填之后）')
ck(app_settings.value('seal_confirm_shadow_enabled') is True, 'value() 现读默认值对')
_sched_src = open(os.path.join(os.path.dirname(__file__), '..', 'core', 'scheduler.py'),
                  encoding='utf-8').read()
ck('_warp_trading_only(job_seal_confirm_shadow)' in _sched_src
   and 'SEAL_CONFIRM_SHADOW_TIME' in _sched_src,
   '调度已注册且走交易日门控（非交易日不跑）')
for _f in ('recommend.py',):
    _src = open(os.path.join(os.path.dirname(__file__), '..', 'services', 'pick', _f),
                encoding='utf-8').read()
    ck('seal_confirm' not in _src, f'{_f} 全文不含 seal_confirm（影子没接进推荐链）')
_push_src = open(os.path.join(os.path.dirname(__file__), '..', 'services', 'support', 'push.py'),
                 encoding='utf-8').read()
ck('seal_confirm' not in _push_src, 'push.py 全文不含 seal_confirm（影子没接进推送链）')

# ========== [8] 真库泄漏反证 ==========
print('[8] 真库只读检查：自测假票一个字节都没漏进去')
prod = sqlite3.connect(f'file:{_ORIG}?mode=ro', uri=True)
try:
    has_tbl = prod.execute("SELECT 1 FROM sqlite_master WHERE name='seal_confirm_shadow'").fetchone()
    if has_tbl:
        leak = prod.execute("SELECT COUNT(*) FROM seal_confirm_shadow WHERE symbol LIKE '9999%' "
                            "OR symbol LIKE '9998%' OR symbol LIKE '9997%' "
                            "OR symbol LIKE '9996%' OR symbol LIKE '9995%'").fetchone()[0]
        ck(leak == 0, f'生产表里无假票（真影子行允许存在），实得泄漏 {leak}')
    else:
        ck(True, '生产库还没建这张表（首次产数前）——自测全程在临时库，符合预期')
finally:
    prod.close()

print(f'\n结果：{len(PASS)} 通过 / {len(FAIL)} 失败')
if FAIL:
    for m in FAIL:
        print(f'  [XX] {m}')
    sys.exit(1)
print('全部通过')

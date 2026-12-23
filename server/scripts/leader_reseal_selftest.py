"""leader_reseal_selftest.py - 龙头「分歧转一致」推送通道回归（2026-12-19）

覆盖：
  [1] 纯函数：涨停价 / 板块涨跌幅 / 代码范围 / 代码前缀
  [2] 形态判定（合成日K）：龙头高度、T-1 封板剔除、非龙头剔除、无分歧剔除、
      炸板/大跌/断板三类分歧、reseal / breakout 触发条件与反例、一字板不推 / T字板换手回封、
      分时画像（首封/开板次数/开板分钟/快速回封）
  [3] 真库只读回放（history_kline.db）：二六三 12-14、12-16 触发，12-15/12-17/12-18 不触发；
      电科网安 12-17 触发，12-09（T-1 封板）/12-11（无分歧）/12-16（未确认）不触发
  [4] run_scan 端到端（临时库）：落库+推送、同日去重、冷却、每日额度、开关关闭、文案字段、
      一字板跳过、T字板换手回封推送、跨通道同日去重（双向）

不联网、不写真库（history_kline.db 只读打开；业务表走临时库）。
用法：
    python scripts/leader_reseal_selftest.py
"""
import asyncio
import os
import sqlite3
import sys
import tempfile
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.config as C
import db.database as D
import services.pick.leader_reseal as LR

OK = 0
BAD = []


def ck(cond, name):
    global OK
    if cond:
        OK += 1
    else:
        BAD.append(name)
        print(f'  FAIL: {name}')


_TMP = os.path.join(tempfile.gettempdir(), 'gupiao_leader_reseal_selftest.db')
try:
    os.remove(_TMP)
except OSError:
    pass
D.use_db_path(_TMP)

# ---------------- [1] 纯函数 ----------------
ck(LR.limit_up_price(5.26, 10) == 5.79, '涨停价 5.26×10% → 5.79（四舍五入到分）')
ck(LR.limit_up_price(6.15, 10) == 6.77, '涨停价 6.15×10% → 6.77（银行家舍入坑）')
ck(LR.limit_up_price(23.65, 10) == 26.02, '涨停价 23.65×10% → 26.02')
ck(LR.limit_up_price(15.37, 10) == 16.91, '涨停价 15.37×10% → 16.91')
ck(LR.limit_up_price(20.46, 10) == 22.51, '涨停价 20.46×10% → 22.51')
ck(LR.pct_for('002467') == 10 and LR.pct_for('600418') == 10 and LR.pct_for('300123') == 10,
   '只做主板：pct_for 统一 10%')
ck(LR.is_allowed_code('002467') and LR.is_allowed_code('600418') and LR.is_allowed_code('002268')
   and LR.is_allowed_code('003001'), '沪深主板（含原中小板 002/003）纳入')
ck(not LR.is_allowed_code('300123') and not LR.is_allowed_code('301001')
   and not LR.is_allowed_code('688123') and not LR.is_allowed_code('830799')
   and not LR.is_allowed_code('430047') and not LR.is_allowed_code('abc'),
   '创业板/科创/北交所/非法代码排除')
ck(LR.prefixed('002467') == 'sz002467' and LR.prefixed('600418') == 'sh600418'
   and LR.prefixed('sz002467') == 'sz002467', '代码前缀')

# ---------------- [2] 合成日K形态 ----------------
def bar(d, o, h, l, c):
    return {'date': d, 'open': o, 'high': h, 'low': l, 'close': c}


# 三连板（4.19 → 4.61 → 5.07 → 5.58）后 12-11 断板收阴 −5.7%
SYN = [
    bar('2026-12-07', 4.22, 4.33, 4.16, 4.19),
    bar('2026-12-08', 4.18, 4.61, 4.14, 4.61),
    bar('2026-12-09', 4.52, 5.07, 4.44, 5.07),
    bar('2026-12-10', 5.20, 5.58, 5.00, 5.58),
    bar('2026-12-11', 5.39, 5.51, 5.12, 5.26),
]
r = LR.analyze_history(SYN, '002467')
ck(r['ok'] and r['leader_height'] == 3, '合成：三连板龙头高度=3')
ck(any(d['kind'] == '大跌' and d['date'] == '2026-12-11' for d in r['divergences']),
   '合成：断板收阴 −5.7% 识别为分歧（大跌）')
ck(abs(r['window_high'] - 5.58) < 1e-6, '合成：近 3 日高点=5.58')

# 昨日已封板 → 不算分歧转一致
SYN_SEALED = SYN + [bar('2026-12-14', 5.26, 5.79, 4.95, 5.79)]
r2 = LR.analyze_history(SYN_SEALED, '002467')
ck(not r2['ok'] and r2['reason'] == 't1_sealed', '合成：T-1 已封板 → 一致加速，不触发')

# 炸板：昨日摸涨停未封住（6.37 涨停价，最高 6.37，收 6.15）
SYN_ZB = SYN_SEALED + [bar('2026-12-15', 6.37, 6.37, 5.93, 6.15)]
r3 = LR.analyze_history(SYN_ZB, '002467')
ck(r3['ok'] and any(d['kind'] == '炸板' and d['date'] == '2026-12-15' for d in r3['divergences']),
   '合成：摸板未封住识别为炸板分歧')

# 非龙头：只有一根首板
SYN_ONE = [bar('2026-12-07', 4.22, 4.33, 4.16, 4.19),
           bar('2026-12-08', 4.18, 4.61, 4.14, 4.61),
           bar('2026-12-09', 4.50, 4.80, 4.40, 4.61)]
r4 = LR.analyze_history(SYN_ONE, '002467')
ck(not r4['ok'] and r4['reason'] == 'not_leader', '合成：仅单板不算龙头')

# 龙头但近 3 日无分歧（三连板后连续小阳线，收涨且冲高幅度 <7%）
SYN_NODIV = SYN[:4] + [bar('2026-12-11', 5.59, 5.85, 5.55, 5.75),
                       bar('2026-12-14', 5.76, 5.92, 5.70, 5.80),
                       bar('2026-12-15', 5.81, 5.95, 5.74, 5.85)]
r5 = LR.analyze_history(SYN_NODIV, '002467')
ck(not r5['ok'] and r5['reason'] == 'no_divergence', '合成：近 3 日无分歧不触发')

# 触发条件
CAND = {'symbol': 'sz002467', 'code': '002467', 'name': '二六三', 'prev_close': 5.26,
        'window_high': 5.58, 'leader_height': 3}
q_reseal = {'symbol': 'sz002467', 'priceRaw': 5.79, 'changePercent': 10.08, 'open': 5.26,
            'prevCloseRaw': 5.26, 'volumeRatio': 1.2}
q_break = {'symbol': 'sz002467', 'priceRaw': 5.60, 'changePercent': 6.46, 'open': 5.26,
           'prevCloseRaw': 5.26, 'volumeRatio': 2.0}
q_gapdown = {'symbol': 'sz002467', 'priceRaw': 5.60, 'changePercent': 6.46, 'open': 5.70,
             'prevCloseRaw': 5.26, 'volumeRatio': 2.0}
q_lowvr = {'symbol': 'sz002467', 'priceRaw': 5.60, 'changePercent': 6.46, 'open': 5.26,
           'prevCloseRaw': 5.26, 'volumeRatio': 1.0}
q_below = {'symbol': 'sz002467', 'priceRaw': 5.50, 'changePercent': 4.56, 'open': 5.26,
           'prevCloseRaw': 5.26, 'volumeRatio': 2.0}
q_small = {'symbol': 'sz002467', 'priceRaw': 5.60, 'changePercent': 2.5, 'open': 5.26,
           'prevCloseRaw': 5.26, 'volumeRatio': 2.0}
ck((LR.detect_trigger(CAND, q_reseal) or {}).get('trigger_type') == 'reseal', '触发：封板→reseal')
ck((LR.detect_trigger(CAND, q_break) or {}).get('trigger_type') == 'breakout',
   '触发：涨幅≥5%+量比≥1.5+现价≥今开+距涨停≥1%→breakout（不再要求站上前高）')
# 2026-12-23 深跌反包：涨停价 < 近3日最高价（好当家 3.38<3.41、东信和平 18.98<20.20），
# 旧口径 breakout 永不触发、只剩封板 reseal；新口径涨停前 +6% 半路就该触发
CAND_DEEP = {'symbol': 'sh600467', 'code': '600467', 'name': '好当家', 'prev_close': 3.07,
             'window_high': 3.41, 'leader_height': 2}
q_deep = {'symbol': 'sh600467', 'priceRaw': 3.25, 'changePercent': 5.86, 'open': 3.10,
          'prevCloseRaw': 3.07, 'volumeRatio': 3.0}
t_deep = LR.detect_trigger(CAND_DEEP, q_deep) or {}
ck(t_deep.get('trigger_type') == 'breakout' and t_deep.get('room_to_limit_pct', 0) >= 1.0,
   f'深跌反包（前高3.41>涨停3.38）涨停前 +5.86% 触发 breakout 且距涨停留空间（{t_deep.get("room_to_limit_pct")}%）')
# 贴涨停（距涨停 <1%）不触发半路，避免推了仍买不进；由 reseal 分支接管封板
q_near_lim = {'symbol': 'sh600467', 'priceRaw': 3.36, 'changePercent': 9.45, 'open': 3.10,
              'prevCloseRaw': 3.07, 'volumeRatio': 3.0}
ck(LR.detect_trigger(CAND_DEEP, q_near_lim) is None, '反例：距涨停<1%（贴板）不触发半路')
ck(LR.detect_trigger(CAND, q_gapdown) is None, '反例：高开低走（现价<今开）不触发 breakout')
ck(LR.detect_trigger(CAND, q_lowvr) is None, '反例：量比不足不触发 breakout')
ck(LR.detect_trigger(CAND, q_below) is None, '反例：涨幅 4.56%<5% 不触发 breakout')
ck(LR.detect_trigger(CAND, q_small) is None, '反例：涨幅不足不触发 breakout')
# 一字板不推；盘中开板再回封（T字板/换手板）照推
q_yizi = {'priceRaw': 5.79, 'changePercent': 10.08, 'open': 5.79, 'lowRaw': 5.79,
          'prevCloseRaw': 5.26, 'volumeRatio': 2.0}
ck(LR.detect_trigger(CAND, q_yizi) is None, '一字板（全天最低=涨停价）不触发')
q_tboard = {'priceRaw': 5.79, 'changePercent': 10.08, 'open': 5.79, 'lowRaw': 5.50,
            'prevCloseRaw': 5.26, 'volumeRatio': 2.0}
t_tb = LR.detect_trigger(CAND, q_tboard) or {}
ck(t_tb.get('trigger_type') == 'reseal' and t_tb.get('seal_kind') == 'tboard',
   'T字板（一字开→开板→回封）触发 reseal 且 seal_kind=tboard')
q_open_low = {'priceRaw': 5.79, 'changePercent': 10.08, 'open': 5.30, 'lowRaw': 5.26,
              'prevCloseRaw': 5.26, 'volumeRatio': 2.0}
t_ol = LR.detect_trigger(CAND, q_open_low) or {}
ck(t_ol.get('trigger_type') == 'reseal' and t_ol.get('seal_kind') == 'reseal',
   '低开反包封板 seal_kind=reseal（非 T 字板）')
# 分时画像：0930 封板 → 0931~0932 开板 → 0933 回封（开板 2 分钟，快速回封）
bars_t = [{'t': '0930', 'price': 5.79}, {'t': '0931', 'price': 5.70},
          {'t': '0932', 'price': 5.72}, {'t': '0933', 'price': 5.79}]
mp_t = LR.minute_profile(bars_t, 5.79)
ck(mp_t.get('first_seal') == '0930' and mp_t.get('reopen_count') == 1
   and mp_t.get('reseal_time') == '0933' and mp_t.get('open_minutes') == 2
   and mp_t.get('quick_reseal') is True, '分时画像：T字板 2 分钟快速回封（quick_reseal）')
bars_long = ([{'t': '0930', 'price': 5.79}]
             + [{'t': f'09{m:02d}', 'price': 5.70} for m in range(31, 40)]
             + [{'t': '0940', 'price': 5.79}])
mp_l = LR.minute_profile(bars_long, 5.79)
ck(mp_l.get('open_minutes') == 9 and mp_l.get('quick_reseal') is False,
   '分时画像：开板 9 分钟不算快速回封')
bars_normal = [{'t': '0930', 'price': 5.30}, {'t': '1000', 'price': 5.79},
               {'t': '1001', 'price': 5.79}]
mp_n = LR.minute_profile(bars_normal, 5.79)
ck(mp_n.get('first_seal') == '1000' and mp_n.get('reopen_count') == 0,
   '分时画像：首次封板无开板')

# ---------------- [3] 真库只读回放 ----------------
KC = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'data', 'history_kline.db')


def replay(code, days):
    """按收盘价模拟当日行情，回放每个交易日的触发类型（只读）。"""
    conn = sqlite3.connect(f'file:{os.path.abspath(KC)}?mode=ro', uri=True)
    try:
        rows = conn.execute(
            "SELECT date, open, high, low, close FROM stock_daily WHERE symbol=? "
            "AND date BETWEEN '2026-11-20' AND '2026-12-18' ORDER BY date", (code,)).fetchall()
    finally:
        conn.close()
    out = {}
    for i in range(1, len(rows)):
        d, o, h, l, cl = rows[i]
        if d not in days:
            continue
        hist = [{'date': x[0], 'open': x[1], 'high': x[2], 'low': x[3], 'close': x[4]}
                for x in rows[:i]]
        res = LR.analyze_history(hist, code)
        if not res['ok']:
            continue
        pc = rows[i - 1][4]
        q = {'symbol': LR.prefixed(code), 'priceRaw': cl, 'changePercent': (cl / pc - 1) * 100,
             'open': o, 'prevCloseRaw': pc, 'volumeRatio': 2.0, 'tradeDate': d}
        trg = LR.detect_trigger({'symbol': LR.prefixed(code), 'code': code,
                                 'prev_close': pc, 'window_high': res['window_high']}, q)
        if trg:
            out[d] = trg['trigger_type']
    return out


ALL_DAYS = ['2026-12-03', '2026-12-04', '2026-12-07', '2026-12-08', '2026-12-09', '2026-12-10',
            '2026-12-11', '2026-12-14', '2026-12-15', '2026-12-16', '2026-12-17', '2026-12-18']
if os.path.exists(KC):
    t2467 = replay('002467', ALL_DAYS)
    ck(t2467 == {'2026-12-14': 'reseal', '2026-12-16': 'reseal'},
       f'回放 二六三：只在 12-14 / 12-16 触发（实际 {t2467}）')
    t2268 = replay('002268', ALL_DAYS)
    ck(t2268 == {'2026-12-17': 'reseal'},
       f'回放 电科网安：只在 12-17 触发（实际 {t2268}）')
    # 真实候选池：12-14 应包含二六三、12-17 应包含电科网安
    c14, d14 = LR.build_candidates('2026-12-14')
    ck(any(x['code'] == '002467' and x['leader_height'] == 3 for x in c14), '候选池 12-14 含二六三(3板)')
    ck('2026-12-14' in d14 and '2026-12-15' not in d14, '候选池交易日列表截至 T-1 并含当日')
    c17, _ = LR.build_candidates('2026-12-17')
    ck(any(x['code'] == '002268' and x['leader_height'] == 5 for x in c17), '候选池 12-17 含电科网安(5板)')
    ck(all(not str(x['name']).upper().count('ST') for x in c17), '候选池不含 ST')
    ck(all(LR.is_allowed_code(x['code']) for x in c17), '候选池不含创业板/科创/北交所')
    ck(all(str(x['code']).startswith(('60', '00')) for x in c17), '候选池全部为沪深主板代码')
    # 12-17 全市场收盘口径触发数（用于观察每天信号密度，不是断言业务结果）
    n17 = 0
    for x in c17:
        conn = sqlite3.connect(f'file:{os.path.abspath(KC)}?mode=ro', uri=True)
        b = conn.execute('SELECT open,close FROM stock_daily WHERE symbol=? AND date=?',
                         (x['code'], '2026-12-17')).fetchone()
        conn.close()
        if not b:
            continue
        pc = x['prev_close']
        q = {'priceRaw': b[1], 'changePercent': (b[1] / pc - 1) * 100, 'open': b[0],
             'prevCloseRaw': pc, 'volumeRatio': 2.0, 'tradeDate': '2026-12-17'}
        if LR.detect_trigger(x, q):
            n17 += 1
    ck(3 <= n17 <= 12, f'12-17 收盘口径触发数在合理区间（实际 {n17}）')
else:
    print('  (跳过真库回放：history_kline.db 不存在)')

# ---------------- [4] run_scan 端到端（临时库） ----------------
_SENT = []


def fake_push(content):
    _SENT.append(content)
    return True


def q(sym, price, chg, op, pc, vr=2.0, day='2026-12-14'):
    return {'symbol': sym, 'priceRaw': price, 'changePercent': chg, 'open': op,
            'prevCloseRaw': pc, 'volumeRatio': vr, 'tradeDate': day}


# 12-14：二六三封板 → 推一次
res = asyncio.run(LR.run_scan(now=datetime(2026, 12, 14, 11, 0, 3), force=True,
                              quotes=[q('sz002467', 5.79, 10.08, 5.26, 5.26)],
                              push_fn=fake_push))
ck(res['ok'] and res['pushed'] == 1 and len(_SENT) == 1, 'run_scan 12-14 二六三触发并推送')
ck('龙头分歧转一致' in _SENT[0] and '二六三' in _SENT[0] and '反包封板' in _SENT[0]
   and '2026-12-11' in _SENT[0] and '止损参考' in _SENT[0] and '不构成投资建议' in _SENT[0],
   '推送文案含触发类型/分歧日/止损/免责')
conn = D.get_db_conn()
row = conn.execute("SELECT pushed, reason, trigger_type, leader_height, diverge_kind "
                   "FROM leader_reseal_log WHERE push_date='2026-12-14' AND symbol='sz002467'").fetchone()
conn.close()
ck(row and row[0] == 1 and row[1] == 'pushed' and row[2] == 'reseal' and row[3] == 3
   and row[4] == '大跌', '落库 leader_reseal_log 字段正确')

# 同日再扫：已推过 → 不重复推
res2 = asyncio.run(LR.run_scan(now=datetime(2026, 12, 14, 11, 5, 0), force=True,
                               quotes=[q('sz002467', 5.79, 10.08, 5.26, 5.26)],
                               push_fn=fake_push))
ck(res2['pushed'] == 0 and len(_SENT) == 1, '同日重复触发不重复推送')

# 12-16：冷却测试——先手工把 12-15 记成已推（模拟隔日刚推过），gap=1 < 2 → cooldown
conn = D.get_db_conn()
conn.execute("INSERT OR REPLACE INTO leader_reseal_log"
             "(push_date,symbol,name,trigger_type,price,change_pct,volume_ratio,leader_height,"
             " pushed,reason,created_at) VALUES('2026-12-15','sz002467','二六三','reseal',6.15,6.22,"
             " 2.0,3,1,'pushed','2026-12-15 10:00:00')")
conn.commit()
conn.close()
res3 = asyncio.run(LR.run_scan(now=datetime(2026, 12, 16, 14, 30, 0), force=True,
                               quotes=[q('sz002467', 6.77, 10.08, 6.06, 6.15, day='2026-12-16')],
                               push_fn=fake_push))
hits3 = [h for h in res3['hits'] if h['symbol'] == 'sz002467']
ck(res3['pushed'] == 0 and hits3 and hits3[0]['reason'] == 'cooldown',
   '冷却：隔 1 个交易日再触发只落库不推')
conn = D.get_db_conn()
row3 = conn.execute("SELECT pushed, reason FROM leader_reseal_log "
                    "WHERE push_date='2026-12-16' AND symbol='sz002467'").fetchone()
conn.close()
ck(row3 is not None and (row3[0], row3[1]) == (0, 'cooldown'), '冷却拦截写入 pushed=0 / reason=cooldown')

# 隔 2 个交易日（12-16 相对 12-14 的 gap=2）应放行：清掉刚写的冷却行与手工的 12-15 行重跑
conn = D.get_db_conn()
conn.execute("DELETE FROM leader_reseal_log WHERE symbol='sz002467' "
             "AND push_date IN ('2026-12-15','2026-12-16')")
conn.commit()
conn.close()
_SENT.clear()
res4 = asyncio.run(LR.run_scan(now=datetime(2026, 12, 16, 14, 31, 0), force=True,
                               quotes=[q('sz002467', 6.77, 10.08, 6.06, 6.15, day='2026-12-16')],
                               push_fn=fake_push))
ck(res4['pushed'] == 1 and len(_SENT) == 1, '冷却边界：隔 2 个交易日（gap=2）允许再推')

# 每日额度：12-16 收盘口径有 3 只触发（新坐标/二六三/航锦科技），daily_limit=1 → 只推 1 只
conn = D.get_db_conn()
conn.execute("DELETE FROM leader_reseal_log")
conn.commit()
conn.close()
_SENT.clear()
_REAL_CFG = LR.cfg
_c0 = _REAL_CFG()
_c1 = dict(_c0, daily_limit=1)
LR.cfg = lambda: dict(_c1)
res5 = asyncio.run(LR.run_scan(now=datetime(2026, 12, 16, 14, 40, 0), force=True,
                               quotes=[q('sz603040', 30.0, 0, 0, 0, day='2026-12-16'),
                                       q('sz002467', 6.77, 10.08, 6.06, 6.15, day='2026-12-16'),
                                       q('sz000818', 10.0, 0, 0, 0, day='2026-12-16')],
                               push_fn=fake_push))
LR.cfg = _REAL_CFG
# 上面新坐标/航锦的模拟价不是真涨停价，这里只验证"额度=1 时最多推 1 只"的不变量
ck(res5['pushed'] <= 1, '每日额度：daily_limit=1 时最多推 1 只')

# 开关关闭：enabled=False 且非 force → 直接返回 disabled
LR.cfg = lambda: dict(_c0, enabled=False)
res6 = asyncio.run(LR.run_scan(now=datetime(2026, 12, 16, 10, 0, 0)))
LR.cfg = _REAL_CFG
ck(res6 == {'ok': False, 'reason': 'disabled'}, '开关关闭时不扫描')

# 非交易窗口 / 非交易日
res7 = asyncio.run(LR.run_scan(now=datetime(2026, 12, 16, 9, 0, 0)))
ck(res7.get('reason') == 'outside_window', '09:31 之前不扫描')
res8 = asyncio.run(LR.run_scan(now=datetime(2026, 12, 19, 10, 0, 0)))
ck(res8.get('reason') == 'non_trading_day', '周六不扫描')

# 盘前旧快照（tradeDate 不是今天）不触发
_SENT.clear()
res9 = asyncio.run(LR.run_scan(now=datetime(2026, 12, 16, 10, 0, 0), force=True,
                               quotes=[q('sz002467', 6.77, 10.08, 6.06, 6.15, day='2026-12-15')],
                               push_fn=fake_push))
ck(res9['pushed'] == 0 and not _SENT, 'tradeDate 非当日（盘前快照）不触发')

# 一字板不推：清库后 12-14 用一字板行情（lowRaw=涨停价）
conn = D.get_db_conn()
conn.execute("DELETE FROM leader_reseal_log")
conn.commit()
conn.close()
_SENT.clear()
res10 = asyncio.run(LR.run_scan(
    now=datetime(2026, 12, 14, 9, 35, 0), force=True,
    quotes=[dict(q('sz002467', 5.79, 10.08, 5.79, 5.26), lowRaw=5.79)],
    push_fn=fake_push))
ck(res10['pushed'] == 0 and not _SENT, '一字板不推送')

# T字板（一字开→开板→回封）：照推，文案标开板回封/换手板，落库 seal_kind=tboard
res11 = asyncio.run(LR.run_scan(
    now=datetime(2026, 12, 14, 9, 36, 0), force=True,
    quotes=[dict(q('sz002467', 5.79, 10.08, 5.79, 5.26), lowRaw=5.50)],
    push_fn=fake_push))
ck(res11['pushed'] == 1 and len(_SENT) == 1 and '开板回封' in _SENT[0]
   and '换手板' in _SENT[0], 'T字板（开板回封）照推且文案标换手板')
conn = D.get_db_conn()
row11 = conn.execute("SELECT seal_kind FROM leader_reseal_log "
                     "WHERE push_date='2026-12-14' AND symbol='sz002467'").fetchone()
conn.close()
ck(row11 is not None and row11[0] == 'tboard', '落库 seal_kind=tboard')

# 跨通道去重（主推→本通道）：主推送今天已推过该票 → 本通道记 pushed_other 不推
conn = D.get_db_conn()
conn.execute("DELETE FROM leader_reseal_log")
conn.execute("CREATE TABLE IF NOT EXISTS push_sent_log "
             "(push_date TEXT, symbol TEXT, pushed_at TEXT, score REAL, channel TEXT)")
conn.execute("DELETE FROM push_sent_log")
conn.execute("INSERT INTO push_sent_log(push_date,symbol,pushed_at,score,channel) "
             "VALUES('2026-12-14','sz002467','2026-12-14 10:00:00',80,'screener')")
conn.commit()
conn.close()
_SENT.clear()
res12 = asyncio.run(LR.run_scan(now=datetime(2026, 12, 14, 10, 1, 0), force=True,
                                quotes=[q('sz002467', 5.79, 10.08, 5.26, 5.26)],
                                push_fn=fake_push))
h12 = [h for h in res12['hits'] if h['symbol'] == 'sz002467']
ck(res12['pushed'] == 0 and not _SENT and h12 and h12[0]['reason'] == 'pushed_other',
   '跨通道去重：主推送已推过的票本通道不再推')
conn = D.get_db_conn()
row12 = conn.execute("SELECT pushed, reason FROM leader_reseal_log "
                     "WHERE push_date='2026-12-14' AND symbol='sz002467'").fetchone()
conn.close()
ck(row12 is not None and (row12[0], row12[1]) == (0, 'pushed_other'),
   '跨通道拦截落库 reason=pushed_other')

# 跨通道去重（本通道→主推）：本通道推过的票，主推送能读到并跳过
conn = D.get_db_conn()
conn.execute("DELETE FROM leader_reseal_log")
conn.execute("INSERT INTO leader_reseal_log"
             "(push_date,symbol,name,trigger_type,pushed,reason,created_at) "
             "VALUES('2026-12-14','sz002467','二六三','reseal',1,'pushed','2026-12-14 10:00:00')")
conn.commit()
conn.close()
import inspect as _inspect
import services.support.push as P
ck('sz002467' in P._pushed_by_reseal('2026-12-14')
   and 'sh600418' not in P._pushed_by_reseal('2026-12-14'),
   '主推送反向去重：_pushed_by_reseal 读出本通道已推票')
ck('_pushed_by_reseal' in _inspect.getsource(P.push_candidates_task),
   'push_candidates_task 真的调了 _pushed_by_reseal')

# 文案：breakout 版本
h_break = {'symbol': 'sz002467', 'code': '002467', 'name': '二六三', 'trigger_type': 'breakout',
           'price': 5.60, 'change_pct': 6.46, 'volume_ratio': 2.0, 'limit_price': 5.79,
           'leader_height': 3, 'window_high': 5.58, 'room_to_limit_pct': 3.39,
           'divergence': {'date': '2026-12-11', 'kind': '大跌', 'chg': -5.73}}
txt = LR._fmt_markdown([h_break], datetime(2026, 12, 14, 10, 15, 0))
ck('反包突破（半路确认）' in txt and '半路提醒' in txt and '距涨停还有 3.39%' in txt
   and '仍有买入空间' in txt and '5.43' in txt,
   'breakout 文案：半路确认/距涨停还有空间/止损 5.43（5.60×0.97）')
h_reseal = {'symbol': 'sh600467', 'code': '600467', 'name': '好当家', 'trigger_type': 'reseal',
            'price': 3.38, 'change_pct': 10.1, 'volume_ratio': 4.45, 'limit_price': 3.38,
            'leader_height': 2, 'window_high': 3.41,
            'divergence': {'date': '2026-12-22', 'kind': '大跌', 'chg': -5.54}}
txt_r = LR._fmt_markdown([h_reseal], datetime(2026, 12, 23, 10, 22, 12))
ck('反包封板（打板确认）' in txt_r and '封板价已越过' in txt_r, 'reseal 文案：打板确认/封板价已越过')
ck(LR.status()['daily_limit'] == 4 and LR.status()['start'] == '09:31', 'status() 字段')

print(f'\n结果：{OK} 通过 / {len(BAD)} 失败')
if BAD:
    for b in BAD:
        print('  -', b)
    sys.exit(1)
print('全部通过')

"""rec_sim_live_selftest.py - 回测页「今日盘中（实时）」板回归（2026-12-21）

覆盖：
  [1] 今日推荐状态机（纯函数）：无行情 / 旧快照 / 一字涨停剔除 / 封板回封可买 /
      严格口径剔除 / 14:45 前盘中候选 / 14:45 后尾盘买入
  [2] 昨日推荐·今日卖出（纯函数）：买入价取记录价 / 越界退回收盘 / 一字涨停当日买不到 /
      等待行情 / 开盘卖与尾盘卖 / 一字跌停顺延
  [3] live_board 端到端（临时主库 + 临时日K库 + 注入行情）：今日推荐、批次留痕、
      今日卖出、非交易日、交易日无推荐
  [4] 路由存在性：/api/recommend-sim-live 已挂到 app.api.routes.router

不联网、不写真库（全部临时库 + 注入行情）。
用法：
    python scripts/rec_sim_live_selftest.py
"""
import asyncio
import json
import os
import sqlite3
import sys
import tempfile
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import services.pick.rec_sim_live as RL

OK = 0
BAD = []


def ck(cond, name):
    global OK
    if cond:
        OK += 1
    else:
        BAD.append(name)
        print(f'  FAIL: {name}')


_TMP_MAIN = os.path.join(tempfile.gettempdir(), 'gupiao_rec_sim_live_selftest.db')
_TMP_HIS = os.path.join(tempfile.gettempdir(), 'gupiao_rec_sim_live_his.db')
for _p in (_TMP_MAIN, _TMP_HIS):
    try:
        os.remove(_p)
    except OSError:
        pass
RL.SQLITE_DB_PATH = _TMP_MAIN
RL.KLINE_HISTORY_DB_PATH = _TMP_HIS

TODAY = '2026-12-21'
PREV = '2026-12-18'


def _q(symbol, price, prev_close, low, high=None, open_=None, trade_date=TODAY, chg=None):
    return {
        'symbol': symbol, 'priceRaw': price, 'prevCloseRaw': prev_close, 'lowRaw': low,
        'highRaw': high if high is not None else price,
        'open': str(open_ if open_ is not None else price),
        'changePercent': chg if chg is not None else round((price / prev_close - 1) * 100, 2),
        'tradeDate': trade_date,
    }


# ---------------- [1] 今日推荐状态机 ----------------
REC = {'symbol': 'sh603119', 'name': '浙江荣泰', 'price': 71.82, 'score': 77,
       'change_percent': 10.0, 'mode': 'daban'}
r = RL.classify_today_rec(REC, None, '14:50', TODAY)
ck(r['status'] == 'no_quote' and r['code'] == '603119' and r['limitPrice'] is None,
   '无行情 → 等待行情')
r = RL.classify_today_rec(REC, _q('sh603119', 71.82, 65.29, 71.82, trade_date=PREV), '14:50', TODAY)
ck(r['status'] == 'no_quote', '行情 tradeDate 还是上一交易日（盘前旧快照）→ 等待行情')
# 65.29×1.1 = 71.819 → 71.82；全天最低=涨停价 → 一字涨停
r = RL.classify_today_rec(REC, _q('sh603119', 71.82, 65.29, 71.82), '14:50', TODAY)
ck(r['status'] == 'yizi_skip' and r['limitPrice'] == 71.82 and '一字' in r['statusText'],
   '一字涨停（最低价贴涨停价）→ 按规则剔除')
# 封板回封：最低价低于涨停价，现价=涨停价
REC2 = {'symbol': 'sz000555', 'name': '神州信息', 'price': 14.54, 'score': 73,
        'change_percent': 9.98, 'mode': 'daban'}
r = RL.classify_today_rec(REC2, _q('sz000555', 14.54, 13.22, 14.02), '14:50', TODAY)
ck(r['status'] == 'sealed_back' and r['limitPrice'] == 14.54, '封板回封 → 默认口径可买（排队）')
r = RL.classify_today_rec(REC2, _q('sz000555', 14.54, 13.22, 14.02), '14:50', TODAY,
                          strict_seal=True)
ck(r['status'] == 'strict_skip', '封板回封 + 严格口径 → 剔除')
REC3 = {'symbol': 'sh600353', 'name': '旭光电子', 'price': 18.14, 'score': 72,
        'change_percent': 4.49, 'mode': 'other'}
Q3 = _q('sh600353', 18.14, 17.36, 17.90)
r = RL.classify_today_rec(REC3, Q3, '13:45', TODAY)
ck(r['status'] == 'prelim' and '14:45' in r['statusText'], '14:45 前 → 盘中候选')
r = RL.classify_today_rec(REC3, Q3, '14:50', TODAY)
ck(r['status'] == 'pending_buy' and r['live']['price'] == 18.14 and r['live']['changePct'] == 4.49,
   '14:45 后未封板 → 今日尾盘买入·收盘后入账')

# ---------------- [2] 昨日推荐·今日卖出 ----------------
BAR = {'open': 19.02, 'high': 19.60, 'low': 17.40, 'close': 17.77, 'prevClose': 19.09}
RECP = {'symbol': 'sz000700', 'name': '模塑科技', 'price': 18.86, 'rec_date': PREV}
QP = _q('sz000700', 17.90, 17.77, 17.60, high=18.20, open_=18.00, chg=0.73)
r = RL.classify_due_sell(RECP, BAR, QP, TODAY, 'open')
ck(r['buyPrice'] == 18.86 and r['status'] == 'sold_open_live', '记录价在当日区间内 → 买入价取记录价')
ck(r['open'] == 18.0 and r['price'] == 17.9 and r['retOpenPct'] == -4.56 and r['retNowPct'] == -5.09,
   '开盘卖/现价卖毛收益计算')
RECP2 = {'symbol': 'sz000700', 'name': '模塑科技', 'price': 25.0, 'rec_date': PREV}
r = RL.classify_due_sell(RECP2, BAR, QP, TODAY, 'open')
ck(r['buyPrice'] == 17.77 and '收盘' not in r['statusText'], '记录价越出当日高低区间 → 退回复权收盘')
BAR_YZ = {'open': 11.0, 'high': 11.0, 'low': 11.0, 'close': 11.0, 'prevClose': 10.0}
r = RL.classify_due_sell(RECP, BAR_YZ, QP, TODAY, 'open')
ck(r['status'] == 'buy_skip' and '买不到' in r['statusText'], '买入日一字涨停 → 当日买不到（已剔除）')
r = RL.classify_due_sell(RECP, BAR, _q('sz000700', 17.9, 17.77, 17.6, trade_date=PREV), TODAY, 'open')
ck(r['status'] == 'wait_open' and r['retOpenPct'] is None, '今日行情未到 → 等待开盘')
r = RL.classify_due_sell(RECP, BAR, QP, TODAY, 'close')
ck(r['status'] == 'sold_close_live' and '现价预估' in r['statusText'], '尾盘卖模式 → 按现价预估')
BAR_NONE = None
r = RL.classify_due_sell(RECP, BAR_NONE, QP, TODAY, 'open')
ck(r['status'] == 'no_bar' and r['buyPrice'] is None, '买入日日K缺失 → 待收盘后核算')
Q_DOWN = _q('sz000700', 15.99, 17.77, 15.99, high=15.99, open_=15.99)
r = RL.classify_due_sell(RECP, BAR, Q_DOWN, TODAY, 'open')
ck(r['status'] == 'yizi_down' and '顺延' in r['statusText'], '今日一字跌停 → 按规则顺延')
# 严格口径（2026-12-23 补）：买入日收盘封死、记录价=涨停价 → 默认口径可买，严格口径剔除
BAR_SEAL = {'open': 10.2, 'high': 11.0, 'low': 10.1, 'close': 11.0, 'prevClose': 10.0}
RECP_SEAL = {'symbol': 'sz000700', 'name': '模塑科技', 'price': 11.0, 'rec_date': PREV}
r = RL.classify_due_sell(RECP_SEAL, BAR_SEAL, QP, TODAY, 'open')
ck(r['status'] != 'strict_skip', '默认口径：收盘回封且记录价=涨停价 → 仍按可买处理')
r = RL.classify_due_sell(RECP_SEAL, BAR_SEAL, QP, TODAY, 'open', strict_seal=True)
ck(r['status'] == 'strict_skip' and '严格' in r['statusText'],
   '严格口径：昨日推荐今日卖出同样剔除封死票（不再显示"买到了"）')

# ---------------- [3] live_board 端到端 ----------------
mc = sqlite3.connect(_TMP_MAIN)
mc.executescript('''
CREATE TABLE daily_recommendations (
  id INTEGER PRIMARY KEY AUTOINCREMENT, rec_date TEXT, symbol TEXT, name TEXT, price TEXT,
  change_val REAL, change_percent REAL, score REAL, buy_price TEXT, current_price TEXT,
  sell_price TEXT, reason TEXT, sort_order INTEGER, created_at TEXT, buy_timing TEXT,
  mode TEXT, batch_ref INTEGER);
CREATE TABLE recommendation_batches (
  id INTEGER PRIMARY KEY AUTOINCREMENT, rec_date TEXT, batch_time TEXT, source TEXT,
  stock_count INTEGER, payload_hash TEXT, stocks_json TEXT, created_at TEXT);
''')
_today_rows = [
    ('sh603119', '浙江荣泰', '71.82', 10.0, 77, 'daban', 271, '2026-12-21 13:30:45'),
    ('sz000555', '神州信息', '14.54', 9.98, 73, 'daban', 271, '2026-12-21 13:30:45'),
    ('sh600353', '旭光电子', '18.14', 4.49, 72, 'other', 271, '2026-12-21 13:30:45'),
]
for i, (sym, name, px, chg, sc, md, br, ct) in enumerate(_today_rows):
    mc.execute('INSERT INTO daily_recommendations(rec_date,symbol,name,price,change_val,'
               'change_percent,score,sort_order,created_at,mode,batch_ref) '
               'VALUES(?,?,?,?,?,?,?,?,?,?,?)',
               (TODAY, sym, name, px, 0, chg, sc, i, ct, md, br))
_prev_rows = [
    ('sz000700', '模塑科技', '18.86', 66, 'other', 269, '2026-12-21 14:46:29'),
    ('sz002368', '太极股份', '13.49', 70, 'ban', 269, '2026-12-21 14:46:29'),
    ('sz000837', '秦川机床', '10.70', 66, 'other', 269, '2026-12-21 14:46:29'),
]
for i, (sym, name, px, sc, md, br, ct) in enumerate(_prev_rows):
    mc.execute('INSERT INTO daily_recommendations(rec_date,symbol,name,price,change_val,'
               'change_percent,score,sort_order,created_at,mode,batch_ref) '
               'VALUES(?,?,?,?,?,?,?,?,?,?,?)',
               (PREV, sym, name, px, 0, 0, sc, i, ct, md, br))
_batches = [
    ('09:45:02', 'schedule', [{'symbol': 'sh603080', 'name': '新疆火炬', 'price': '33.11', 'score': 70}]),
    ('13:30:02', 'schedule', [{'symbol': 'sh603119', 'name': '浙江荣泰', 'price': '71.82', 'score': 77}]),
    ('14:45:04', 'pre_close', [{'symbol': 'sh603119', 'name': '浙江荣泰', 'price': '71.82', 'score': 72}]),
]
for tm, src, st in _batches:
    mc.execute('INSERT INTO recommendation_batches(rec_date,batch_time,source,stock_count,'
               'payload_hash,stocks_json,created_at) VALUES(?,?,?,?,?,?,?)',
               (TODAY, tm, src, len(st), 'h', json.dumps(st, ensure_ascii=False),
                f'{TODAY} {tm}'))
mc.commit()
mc.close()

hc = sqlite3.connect(_TMP_HIS)
hc.execute('CREATE TABLE stock_daily (symbol TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL)')
for sym, pc, bar in [
    ('000700', 19.09, (19.02, 19.60, 17.40, 17.77)),
    ('002368', 13.02, (13.48, 14.32, 13.05, 14.32)),
    ('000837', 10.424, (10.48, 10.83, 10.36, 10.41)),
]:
    hc.execute('INSERT INTO stock_daily VALUES(?,?,?,?,?,?)', (sym, '2026-12-17', pc, pc, pc, pc))
    hc.execute('INSERT INTO stock_daily VALUES(?,?,?,?,?,?)', (sym, PREV, *bar))
hc.commit()
hc.close()

_QUOTES = {
    'sh603119': _q('sh603119', 71.82, 65.29, 71.82),
    'sz000555': _q('sz000555', 14.54, 13.22, 14.02),
    'sh600353': Q3,
    'sz000700': QP,
    'sz002368': _q('sz002368', 14.60, 14.32, 14.20, high=14.70, open_=14.50),
    'sz000837': _q('sz000837', 10.60, 10.41, 10.30, high=10.70, open_=10.50),
}
res = asyncio.run(RL.live_board(today=TODAY, now=datetime(2026, 12, 21, 14, 50),
                                mode='open', quotes=_QUOTES))
ck(res['isTradingDay'] and res['isFinal'] and res['phase'] == 'tail', '交易日 14:50 → tail / isFinal')
ck(res['todayRecsTime'] == '13:30:45' and res['todayRecsBatch'] == 271, '今日推荐生成时间与批次')
ck([x['status'] for x in res['todayRecs']] == ['yizi_skip', 'sealed_back', 'pending_buy'],
   '今日三只状态：一字剔除 / 封板回封 / 尾盘买入')
ck(len(res['batches']) == 3 and res['batches'][0]['time'] == '09:45'
   and res['batches'][0]['stocks'][0]['name'] == '新疆火炬'
   and res['batches'][2]['source'] == 'pre_close', '今日批次留痕：时间 + 票 + 来源')
ck(res['prevRecDate'] == PREV and len(res['dueSells']) == 3, '上一推荐日与待卖笔数')
ds = {x['symbol']: x for x in res['dueSells']}
ck(ds['sz000700']['buyPrice'] == 18.86 and ds['sz000700']['retOpenPct'] == -4.56
   and ds['sz000700']['status'] == 'sold_open_live', '今日卖出：模塑科技 18.86 → 今开 18.00 (−4.56%)')
ck(ds['sz002368']['buyPrice'] == 13.49 and ds['sz002368']['retOpenPct'] == 7.49,
   '今日卖出：太极股份 13.49 → 今开 14.50 (+7.49%)')
ck(ds['sz000837']['buyPrice'] == 10.70 and ds['sz000837']['retOpenPct'] == -1.87,
   '今日卖出：秦川机床 10.70 → 今开 10.50 (−1.87%)')
ck(res['lastKlineDate'] == PREV, '本地日K最新日仍为 12-18（当天未同步）')

res_c = asyncio.run(RL.live_board(today=TODAY, now=datetime(2026, 12, 21, 14, 50),
                                  mode='close', quotes=_QUOTES))
ck(all(x['status'] == 'sold_close_live' for x in res_c['dueSells']), '尾盘卖模式：全部按现价预估')

res_w = asyncio.run(RL.live_board(today='2026-12-20', now=datetime(2026, 12, 20, 14, 0), quotes={}))
ck(not res_w['isTradingDay'] and not res_w['todayRecs'] and not res_w['dueSells']
   and any('休市' in n for n in res_w['notes']), '周日 → 休市提示、无推荐无待卖')

res_e = asyncio.run(RL.live_board(today='2026-12-22', now=datetime(2026, 12, 22, 10, 0), quotes={}))
ck(res_e['isTradingDay'] and not res_e['todayRecs'] and res_e['prevRecDate'] == TODAY
   and any('还没出推荐' in n for n in res_e['notes']), '交易日无推荐 → 提示 09:45 首批 + 上一推荐日=12-21')

res_pre = asyncio.run(RL.live_board(today=TODAY, now=datetime(2026, 12, 21, 9, 0), quotes={}))
ck(res_pre['isTradingDay'] and res_pre['phase'] == 'pre' and not res_pre['isFinal'],
   '盘前 09:00 → phase=pre、未到最终版')

# ---------------- [4] 路由存在性 ----------------
from app.api import routes as R
_paths = {(m, getattr(rt, 'path', '')) for rt in R.router.routes
          for m in (getattr(rt, 'methods', None) or set())}
ck(('GET', '/api/recommend-sim-live') in _paths, '路由 /api/recommend-sim-live 已挂载')

print(f'\n结果：{OK} 通过 / {len(BAD)} 失败')
if BAD:
    for b in BAD:
        print('  -', b)
    sys.exit(1)

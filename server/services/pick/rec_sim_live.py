"""回测页「今日盘中（实时）」板（2026-12-21）。

用户「当天盘中看不到操作，别人还以为是收盘后按具体情况才买的，可信度差点」。
根因是主回测曲线/逐笔明细只读本地日K，而当天日K要等 18:15~20:15 五批同步才入库，
所以白天页面永远停在上一交易日。本模块只做**只读实时预览**，不改回测口径、不写表：

  · `todayRecs` —— 今日推荐：`daily_recommendations` 当日主表（09:45/10:00/13:30/14:05/14:45
    分批生成，主表保留当日评分最高的一批，见 `db/dal/recommend.py::save_daily_recommendations`），
    配腾讯实时行情给出 现价/现涨幅/买不买得到（一字涨停会被剔除、封板回封按默认口径可买）；
  · `batches`   —— 今日批次留痕：`recommendation_batches` 当日每批的生成时间与票，
    直接证明不是收盘后才挑的；
  · `dueSells`  —— 昨日推荐·今日卖出：上一推荐日的主表推荐，按 `rec_sim.plan()` 同一套规则
    定买入价（记录价在当日高低区间内用记录价，否则用复权收盘；一字涨停当日买不到），
    再用实时行情的今开/现价算盘中收益（**毛收益、未扣费、未计仓位**，收盘后以逐笔明细为准）。

不写任何表、不进 SWR 缓存（每次现读，实时性优先）；行情失败时该行退回「等待行情」，不影响其余行。
"""
import asyncio
import json
import sqlite3
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from app.config import KLINE_HISTORY_DB_PATH, SQLITE_DB_PATH, REC_SIM_BOARD_EPS
from services.data.trading_calendar import get_session_phase, is_trading_day
from services.pick.rec_sim import (_limit_pct, _limit_prices, classify_shape,
                                   intraday_shape_label)

# 当日推荐「最终版」的时间点：14:45 末批（source='pre_close'）落库后不再变
_FINAL_HM = '14:45'


def _hm(now: datetime) -> str:
    return now.strftime('%H:%M')


def _read_today_recs(day: str) -> List[Dict]:
    """当日主表推荐（`daily_recommendations`），price/score 在库里是 TEXT，这里转数字。"""
    conn = sqlite3.connect(SQLITE_DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        rows = [dict(r) for r in conn.execute(
            'SELECT rec_date, symbol, name, price, score, change_percent, mode, batch_ref, '
            'created_at FROM daily_recommendations WHERE rec_date=? ORDER BY sort_order',
            (day,)).fetchall()]
    finally:
        conn.close()
    out = []
    for r in rows:
        try:
            r['price'] = float(r['price'] or 0)
        except (TypeError, ValueError):
            r['price'] = 0.0
        try:
            r['score'] = float(r['score'] or 0)
        except (TypeError, ValueError):
            r['score'] = None
        try:
            r['change_percent'] = float(r['change_percent'] or 0)
        except (TypeError, ValueError):
            r['change_percent'] = 0.0
        out.append(r)
    return out


def _read_batches(day: str) -> List[Dict]:
    """当日每批推荐（`recommendation_batches`，只追加）→ 每批时间 + 票名/代码/分数。"""
    conn = sqlite3.connect(SQLITE_DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        rows = [dict(r) for r in conn.execute(
            'SELECT batch_time, source, stock_count, stocks_json, created_at '
            'FROM recommendation_batches WHERE rec_date=? ORDER BY id', (day,)).fetchall()]
    finally:
        conn.close()
    out = []
    for r in rows:
        try:
            stocks = json.loads(r.get('stocks_json') or '[]')
        except (TypeError, ValueError):
            stocks = []
        brief = []
        for s in stocks if isinstance(stocks, list) else []:
            if not isinstance(s, dict):
                continue
            brief.append({
                'symbol': s.get('symbol') or '',
                'name': s.get('name') or '',
                'price': s.get('price'),
                'score': s.get('score'),
                'changePercent': s.get('changePercent'),
                'isCash': bool(s.get('isCash')),
            })
        out.append({
            'time': (r.get('batch_time') or '')[:5],
            'generatedAt': r.get('created_at') or '',
            'source': r.get('source') or '',
            'count': r.get('stock_count') or len(brief),
            'stocks': brief,
        })
    return out


def _prev_rec_date(today: str) -> str:
    conn = sqlite3.connect(SQLITE_DB_PATH, timeout=10)
    try:
        row = conn.execute(
            'SELECT MAX(rec_date) FROM daily_recommendations WHERE rec_date<?', (today,)).fetchone()
        return (row[0] or '') if row else ''
    finally:
        conn.close()


def _read_buy_bars(codes: List[str], buy_date: str) -> Dict[str, Dict]:
    """买入日当天的日K + 前收（算涨停价用）；只读本地 `history_kline.db`。"""
    codes = sorted({c for c in codes if c})
    if not codes:
        return {}
    conn = sqlite3.connect(f'file:{KLINE_HISTORY_DB_PATH}?mode=ro', uri=True, timeout=10)
    try:
        out = {}
        for c in codes:
            bar = conn.execute(
                'SELECT date, open, high, low, close FROM stock_daily '
                'WHERE symbol=? AND date=?', (c, buy_date)).fetchone()
            if not bar:
                continue
            prev = conn.execute(
                'SELECT close FROM stock_daily WHERE symbol=? AND date<? '
                'ORDER BY date DESC LIMIT 1', (c, buy_date)).fetchone()
            out[c] = {'open': bar[1], 'high': bar[2], 'low': bar[3], 'close': bar[4],
                      'prevClose': (prev[0] if prev else 0.0)}
        return out
    finally:
        conn.close()


def _last_kline_date() -> str:
    try:
        conn = sqlite3.connect(f'file:{KLINE_HISTORY_DB_PATH}?mode=ro', uri=True, timeout=10)
        try:
            row = conn.execute('SELECT MAX(date) FROM stock_daily').fetchone()
            return (row[0] or '') if row else ''
        finally:
            conn.close()
    except sqlite3.Error:
        return ''


def classify_today_rec(rec: Dict, quote: Optional[Dict], now_hm: str, today: str,
                       strict_seal: bool = False) -> Dict:
    """今日推荐 → 盘中状态（纯函数，便于自测）。

    状态：
      no_quote     行情缺失或还是上一交易日快照 → 等待行情
      yizi_skip    一字涨停（全天最低价都贴着涨停价）→ 按规则剔除、买不到
      strict_skip  封死涨停且严格口径开启 → 剔除
      sealed_back  盘中开过板、现在回到涨停价 → 默认口径可买（排队）
      prelim       14:45 之前 → 盘中候选，末批才定
      pending_buy  14:45 之后且未封板 → 今日尾盘买入，收盘后入账
    """
    code = (rec.get('symbol') or '')[2:]
    base = {
        'symbol': rec.get('symbol'), 'code': code, 'name': rec.get('name'),
        'price': rec.get('price'), 'score': rec.get('score'),
        'changePercent': rec.get('change_percent'), 'mode': rec.get('mode'),
        'limitPrice': None, 'live': None, 'shape': None,
    }
    if not quote or (quote.get('tradeDate') or '') != today:
        return {**base, 'status': 'no_quote', 'statusText': '等待行情'}
    try:
        px = float(quote.get('priceRaw') or 0)
        pc = float(quote.get('prevCloseRaw') or 0)
        low = float(quote.get('lowRaw') or 0)
        chg = float(quote.get('changePercent') or 0)
    except (TypeError, ValueError):
        px = pc = low = chg = 0.0
    if px <= 0 or pc <= 0:
        return {**base, 'status': 'no_quote', 'statusText': '等待行情'}
    lim, _ld = _limit_prices(pc, _limit_pct(code))
    live = {'price': round(px, 3), 'changePct': round(chg, 2),
            'low': round(low, 3), 'open': quote.get('open')}
    # 当日形态（2026-12-22）：形态级胜率实测见 services/pick/seal_shape.py。
    # 盘中只到 15:00 收盘那一刻，形态**还没定**：此刻封在涨停价上是「盘中封板」，
    # 摸过涨停价又掉下来是「盘中触板」（收盘前完全可能再封回去）——
    # 所以盘中的标签一律带"盘中"二字，绝不冒充收盘形态。
    high = float(quote.get('highRaw') or 0)
    shape = intraday_shape_label(classify_shape(high, low, px, pc, code), now_hm)
    base = {**base, 'limitPrice': lim, 'live': live, 'shape': shape}
    rp = float(rec.get('price') or 0)
    if low >= lim - REC_SIM_BOARD_EPS:
        return {**base, 'status': 'yizi_skip', 'statusText': '一字涨停·按规则剔除（买不到）'}
    if px >= lim - REC_SIM_BOARD_EPS:
        if strict_seal and rp >= lim - REC_SIM_BOARD_EPS:
            return {**base, 'status': 'strict_skip', 'statusText': '封死涨停·严格口径剔除'}
        return {**base, 'status': 'sealed_back', 'statusText': '封板回封·默认口径可买（排队）'}
    if now_hm < _FINAL_HM:
        return {**base, 'status': 'prelim', 'statusText': '盘中候选（14:45 末批才定）'}
    return {**base, 'status': 'pending_buy', 'statusText': '今日尾盘买入·收盘后入账'}


def classify_due_sell(rec: Dict, bar: Optional[Dict], quote: Optional[Dict], today: str,
                      mode: str = 'open', strict_seal: bool = False) -> Dict:
    """昨日推荐·今日卖出 → 盘中状态（纯函数）。

    买入价与 `rec_sim.plan()` 完全同一套规则：
      · 记录价落在当日 [最低×0.99, 最高×1.01] 内 → 用记录价；否则退回当日复权收盘；
      · 一字涨停（最低价贴着涨停价）→ 当日买不到，整笔剔除；
      · `strict_seal=True` 且收盘封死、记录价已等于涨停价 → 严格口径剔除
        （与 `plan(strict_seal=True)` 同一条判据，2026-12-23 补：原先只有今日推荐看 strict，
        昨日推荐今日卖出这一栏切了严格口径也照样显示"买到了"）。
    卖出用实时行情的今开（`mode='open'`）或现价（`mode='close'` 预估），
    **毛收益、未扣费、未计仓位**——最终数字以收盘后 `trades_detail` 为准。
    """
    code = (rec.get('symbol') or '')[2:]
    base = {
        'symbol': rec.get('symbol'), 'code': code, 'name': rec.get('name'),
        'recDate': rec.get('rec_date'), 'buyDate': rec.get('rec_date'),
        'buyPrice': None, 'open': None, 'price': None,
        'retOpenPct': None, 'retNowPct': None, 'live': None, 'shape': None,
    }
    if not bar:
        return {**base, 'status': 'no_bar', 'statusText': '买入日日K缺失，待收盘后核算'}
    try:
        h = float(bar.get('high') or 0)
        l = float(bar.get('low') or 0)
        c = float(bar.get('close') or 0)
        pc = float(bar.get('prevClose') or 0)
    except (TypeError, ValueError):
        h = l = c = pc = 0.0
    rp = float(rec.get('price') or 0)
    if rp and l * 0.99 <= rp <= h * 1.01:
        buy = rp
    else:
        buy = c
    lim, _ld = _limit_prices(pc, _limit_pct(code))
    # 当日形态（2026-12-22）：这一笔**买入日**的形态（形态级胜率实测见 seal_shape.py）——
    # 昨日推荐今天卖，正好可以对照"当初买的是哪种形态"。
    shape = classify_shape(h, l, c, pc, code)
    if lim > 0 and l >= lim - REC_SIM_BOARD_EPS:
        return {**base, 'buyPrice': round(buy, 3), 'shape': shape, 'status': 'buy_skip',
                'statusText': '一字涨停·当日买不到（已剔除）'}
    sealed_at_close = (lim > 0 and abs(h - c) < 1e-6 and c >= lim - REC_SIM_BOARD_EPS)
    if strict_seal and sealed_at_close and rp >= lim - REC_SIM_BOARD_EPS:
        return {**base, 'buyPrice': round(buy, 3), 'shape': shape, 'status': 'strict_skip',
                'statusText': '尾盘已封死涨停（记录价=涨停价）·严格口径剔除'}
    base = {**base, 'buyPrice': round(buy, 3), 'shape': shape}
    if buy <= 0:
        return {**base, 'status': 'no_bar', 'statusText': '买入价异常，待收盘后核算'}
    if not quote or (quote.get('tradeDate') or '') != today:
        return {**base, 'status': 'wait_open', 'statusText': '等待今日开盘行情'}
    try:
        op = float(quote.get('open') or 0)
        px = float(quote.get('priceRaw') or 0)
        high = float(quote.get('highRaw') or 0)
        qpc = float(quote.get('prevCloseRaw') or 0)
    except (TypeError, ValueError):
        op = px = high = qpc = 0.0
    if op <= 0 or px <= 0:
        return {**base, 'status': 'wait_open', 'statusText': '等待今日开盘行情'}
    _lu, ld = _limit_prices(qpc, _limit_pct(code))
    live = {'open': round(op, 3), 'price': round(px, 3),
            'changePct': quote.get('changePercent')}
    base = {**base, 'open': round(op, 3), 'price': round(px, 3),
            'retOpenPct': round((op / buy - 1) * 100, 2),
            'retNowPct': round((px / buy - 1) * 100, 2), 'live': live}
    if ld > 0 and high <= ld + REC_SIM_BOARD_EPS:
        return {**base, 'status': 'yizi_down', 'statusText': '一字跌停·按规则顺延到下一交易日'}
    if mode == 'close':
        return {**base, 'status': 'sold_close_live', 'statusText': '今日尾盘卖（按现价预估，未扣费）'}
    return {**base, 'status': 'sold_open_live', 'statusText': '今日开盘已卖（盘中毛收益，未扣费）'}


def _day_bar_exists(codes: List[str], day: str) -> bool:
    """这些票的当日日K是不是已经在本地库里（要等 18:15~20:15 才入库）。

    已经在库里就别再合成一根 —— 本地日K 优先，合成值只用来补「还没有」的那一天。
    """
    codes = sorted({c for c in codes if c})
    if not codes:
        return False
    try:
        conn = sqlite3.connect(f'file:{KLINE_HISTORY_DB_PATH}?mode=ro', uri=True, timeout=10)
        try:
            for c in codes:
                sym = ('sh' + c) if c[0] == '6' else (('sz' + c) if c[0] in '03' else ('bj' + c))
                row = conn.execute('SELECT 1 FROM stock_daily WHERE symbol=? AND date=? LIMIT 1',
                                   (sym, day)).fetchone()
                if not row:
                    return False
            return True
        finally:
            conn.close()
    except sqlite3.Error:
        return False


async def intraday_buy_inputs(today: Optional[str] = None,
                              need_minutes: bool = False) -> Tuple[Dict, Dict]:
    """盘中「买入即显示」要用的两样实时输入（2026-12-22）。

    返回 `(live_bars, live_mins)`：
      · `live_bars` —— `{代码: {date, open, high, low, close, prevClose}}`。当日日K要等
        18:15~20:15 才入库，白天没有；这里用腾讯实时行情**合成一根当日真实价的日K**，
        让 `rec_sim.plan()` 在盘中就能判「买不买得到、买价多少」（涨停价用真实昨收算，
        与本模块的封板判定同一口径）。
      · `live_mins` —— `{(代码, 日期): {bar结束时刻: 行}}`。区间买入口径（页面「尾盘区间买入」
        开关）要逐根 5 分钟线判「哪一根能成交」；库里的 5 分钟线是收盘后才有的，
        这里用腾讯 mkline 实时拉当日那几根（与 `services/data/minute_forward.py` 同一个源）。

    取不到就返回空 dict：调用方退回旧行为（今天的票记「无当日K线」），不 500、不编数。
    """
    now = datetime.now()
    today = today or now.strftime('%Y-%m-%d')
    try:
        phase = get_session_phase(now)
        if not (phase.get('isTradingDay') and is_trading_day(today)):
            return {}, {}
    except Exception:
        return {}, {}
    recs = _read_today_recs(today)
    if not recs:
        return {}, {}
    symbols = [r.get('symbol') for r in recs if r.get('symbol')]
    codes = [(s or '')[2:] for s in symbols]
    live_bars: Dict[str, Dict] = {}
    if not _day_bar_exists(codes, today):
        quotes = await _default_quotes(symbols)
        for s in symbols:
            q = quotes.get(s)
            if not q or (q.get('tradeDate') or '') != today:
                continue
            try:
                close = float(q.get('priceRaw') or 0)
                prev = float(q.get('prevCloseRaw') or 0)
            except (TypeError, ValueError):
                continue
            if close <= 0 or prev <= 0:
                continue
            code = s[2:]
            live_bars[code] = {
                'date': today,
                'open': float(q.get('open') or 0) or close,
                'high': float(q.get('highRaw') or 0) or close,
                'low': float(q.get('lowRaw') or 0) or close,
                'close': close,
                'prevClose': prev,
            }
    live_mins: Dict[Tuple[str, str], Dict[str, tuple]] = {}
    if need_minutes and live_bars:
        from services.data import minute_forward
        for s in symbols:
            code = (s or '')[2:]
            if code not in live_bars:
                continue
            try:
                rows = await asyncio.to_thread(minute_forward.fetch_day, code, today)
            except Exception as e:
                print(f'[盘中买入输入] {code} 5分钟线拉取失败: {type(e).__name__}: {e}')
                continue
            bars = {}
            for row in rows or []:
                # forward 的行是 (time, open, high, low, close, volume, amount)；
                # 库里的行是 (date, time, open, high, low, close, volume, amount) —— 补上 date
                tm = row[0]
                bars[tm] = (today, tm) + tuple(row[1:])
            if bars:
                live_mins[(code, today)] = bars
    return live_bars, live_mins


async def _default_quotes(symbols: List[str]) -> Dict[str, Dict]:
    """腾讯批量实时行情（复用当日强势池的批量抓取），按 symbol 建索引。"""
    syms = [s for s in dict.fromkeys(symbols) if s]
    if not syms:
        return {}
    try:
        from services.pick.intraday_pool import _fetch_quotes
        rows = await _fetch_quotes(syms)
    except Exception as e:                      # 行情失败只降级为「等待行情」，不 500
        print(f'[盘中实时] 行情抓取失败（{len(syms)} 只）: {type(e).__name__}: {e}')
        return {}
    return {r.get('symbol'): r for r in rows if r.get('symbol')}


async def live_board(today: Optional[str] = None, now: Optional[datetime] = None,
                     mode: str = 'open', strict_seal: bool = False,
                     quotes: Optional[Dict[str, Dict]] = None) -> Dict:
    """组装「今日盘中（实时）」板。`quotes` 可注入（自测用），不传则现抓腾讯行情。"""
    now = now or datetime.now()
    today = today or now.strftime('%Y-%m-%d')
    now_hm = _hm(now)
    phase = get_session_phase(now)
    trading = bool(phase.get('isTradingDay')) and is_trading_day(today)
    out = {
        'date': today,
        'serverTime': now.strftime('%Y-%m-%d %H:%M:%S'),
        'phase': phase.get('phase'),
        'phaseLabel': phase.get('phaseLabel') or '',
        'isTradingDay': trading,
        'isFinal': now_hm >= _FINAL_HM,
        'mode': mode,
        'strict': bool(strict_seal),
        'lastKlineDate': _last_kline_date(),
        'todayRecs': [],
        'todayRecsTime': '',
        'todayRecsBatch': None,
        'batches': [],
        'dueSells': [],
        'prevRecDate': '',
        'notes': [],
        # 当日形态（2026-12-22）：形态级胜率实测见 services/pick/seal_shape.py。
        # 这里给的是**历史分层**（带 asOf 与口径），供页面 tooltip 用；
        # 盘中每只票的实时形态在 todayRecs[].shape / dueSells[].shape 上。
        'shapeHistory': {},
        'shapeForward': {},
    }
    try:
        from services.pick import seal_shape
        out['shapeHistory'] = seal_shape.history_table()
        out['shapeForward'] = seal_shape.forward_stats()
    except Exception as e:
        print(f'[盘中实时] 形态统计读取失败: {type(e).__name__}: {e}')
    if not trading:
        out['notes'].append('今日休市（周末/节假日），下一个交易日 09:45 起有盘中实时数据。')
        return out

    recs = _read_today_recs(today)
    out['batches'] = _read_batches(today)
    if recs:
        out['todayRecsTime'] = (recs[0].get('created_at') or '')[11:19]
        out['todayRecsBatch'] = recs[0].get('batch_ref')
    prev = _prev_rec_date(today)
    out['prevRecDate'] = prev
    prev_recs = _read_today_recs(prev) if prev else []
    bars = _read_buy_bars([(r.get('symbol') or '')[2:] for r in prev_recs], prev) if prev_recs else {}

    symbols = [r.get('symbol') for r in recs] + [r.get('symbol') for r in prev_recs]
    qmap = quotes if quotes is not None else await _default_quotes(symbols)

    out['todayRecs'] = [classify_today_rec(r, qmap.get(r.get('symbol')), now_hm, today,
                                           strict_seal) for r in recs]
    out['dueSells'] = [classify_due_sell(r, bars.get((r.get('symbol') or '')[2:]),
                                         qmap.get(r.get('symbol')), today, mode,
                                         strict_seal=strict_seal)
                       for r in prev_recs]
    if not recs:
        out['notes'].append('今天还没出推荐（首批 09:45 生成；若为空仓则当日无票）。')
    if not out['batches']:
        out['notes'].append('今日暂无批次留痕（推荐 09:45 起分批生成）。')
    return out

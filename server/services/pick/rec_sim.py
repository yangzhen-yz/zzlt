"""rec_sim.py - 历史推荐的买卖口径模拟器（2026-10-18 从 scripts/rec_exit_sim.py 抽出来）

为什么要抽成模块：用户要把回测曲线放进页面。曲线留在脚本里就只有一种用法——
命令行跑一次、看一眼、下次再跑。而"页面一套实现、脚本另一套实现"是这个仓库
最容易出事的地方：两边口径悄悄分叉之后，页面上那个数和日志里那个数对不上，
谁都不知道该信哪个。所以现在**只有一份实现**在这里，`scripts/rec_exit_sim.py`
退化成命令行壳子，页面调的是同一个函数。

数据源是真实推荐记录（`daily_recommendations`，全部 created_at=14:45 —— 当天收盘前
最后一次快照），所以它回答的是"系统真的推了谁"；当天没被推的票依然看不见，
这是它和 pool_backtest.py（拿 r20 代理海选）最大的区别。

成交口径只有一种：现实里买不到就不算（2026-11-24 起）
------------------------------------------------------
  1. **封死涨停 = 买不到**：一字/T 字（全天最低价都没低于涨停价）直接剔除并计数。
     2026-10-20 起判据用**价位**：只要当日最低价低于涨停价，就说明真实出现过可买价
     （炸过板也算），不再一律剔除；但买入价仍取当日真实存在过的推荐记录价或复权收盘价。
  2. **卖不掉就顺延**：跌停那天如果全天最高价都没高过跌停价（真一字跌停），挂着也出不去，
     顺延到下一根K线；尾盘卖同样判。绝不假设一字跌停也能按收盘价卖掉。
  3. **前复权 vs 当时实盘价不是一个尺度**：记录价落在当日 [最低, 最高] 之外
     说明期间除过权，这时买入价退回当日复权收盘并计数。

  2026-11-24 按用户"去掉所有假设、只留确实能买进卖出"的要求，删除了两条反事实口径：
  `auction`（假设封板票次日竞价也买到了）与 `filled`（假设排板 100% 成交）。
  它们曾经被用来框"上下界"，但既不真实也无决策价值，生产回测、页面与每日监控都不再计算。
  `paiban`（开板即成交在涨停价）仍只由离线脚本调用，不进页面、不进 simulate()。

分仓与资金：当日有几只推荐就均分**当时可用**现金，100 股一手（高价票因此会自动少买，
这是真实约束不是 bug）；卖出资金当日可用，所以下午能接早盘的回款。
费用：佣金万 5（单边最低 5 元）+ 印花税万 5（卖出）+ 过户费万 0.1（双边）。
"""
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

from app.config import (REC_SIM_BOARD_PRICE_V2, REC_SIM_DEFER_LIMIT_DOWN, REC_SIM_BOARD_EPS,
                        REC_SIM_SIZING_V2, REC_SIM_RISK_PER_TRADE, REC_SIM_STOP_PCT,
                        REC_SIM_MAX_POSITION_PCT, REC_SIM_MAX_EXPOSURE_PCT)
from services.support.quiet import swallow as _quiet_swallow

FEE_RATE = 0.0005       # 佣金（单边，万五）
FEE_MIN = 5.0           # 单笔最低佣金
STAMP = 0.0005          # 证券交易印花税（卖出，2023-08-28 起减半）
TRANSFER = 0.00001      # 过户费（双边）

ENTRIES = {
    'tailclose': '尾盘买入（一字封死买不到就剔除）',
    # 只由离线对照脚本调用，不进 simulate()、页面不下发——
    # 排板挂涨停价，开板那一刻就成交，收盘没封回去的当天就浮亏。
    'paiban': '排板真实成交（开板即成交在涨停价·一字排不进）',
}
MODES = {'open': '次日开盘卖', 'close': '次日尾盘卖'}
DEFAULT_CURVES = ('tailclose_open',)


def _fee_buy(amount: float) -> float:
    return max(FEE_MIN, amount * FEE_RATE) + amount * TRANSFER


def _fee_sell(amount: float) -> float:
    return max(FEE_MIN, amount * FEE_RATE) + amount * STAMP + amount * TRANSFER


def _limit_pct(code: str) -> float:
    return 20.0 if code.startswith(('30', '68')) else 10.0


def _setting(key: str, default):
    """覆盖表里有这个键就现读（复盘子页可热改），读不到退回 config 默认值。"""
    try:
        from services.support import app_settings
        if key in [s['key'] for s in app_settings.SPEC]:
            return app_settings.value(key)
    except Exception:
        _quiet_swallow('services.pick.rec_sim', '<module>')
    return default


def _shape_stats(rows: List[Dict]) -> Dict:
    """当前窗口内按当日形态分档的实测（纯统计，出问题也只是少一块展示）。"""
    try:
        from services.pick import seal_shape
        return seal_shape.aggregate_by_shape(rows)
    except Exception as e:
        print(f'[形态统计] 本窗口分档失败: {type(e).__name__}: {e}')
        return {'shapes': {}, 'total': {}, 'error': f'{type(e).__name__}: {e}'}


def _shape_history() -> Dict:
    """历史实测的形态分层（常量，带口径与 asOf）。"""
    try:
        from services.pick import seal_shape
        return seal_shape.history_table()
    except Exception as e:
        print(f'[形态统计] 历史表读取失败: {type(e).__name__}: {e}')
        return {}


def _shape_forward() -> Dict:
    """前向对照（读影子表）；样本不够就明说"未裁决"。"""
    try:
        from services.pick import seal_shape
        return seal_shape.forward_stats()
    except Exception as e:
        print(f'[形态统计] 前向对照读取失败: {type(e).__name__}: {e}')
        return {}


# ── 当日形态（2026-12-22）────────────────────────────────────────────────
# 调研结论（本机回放，2025-11-01~2026-12-22，主表推荐 316 笔 / 126 个交易日，
# **引擎口径**＝尾盘买→次日开盘卖、扣双边费 0.152%、一字板剔除、一字跌停顺延；
# 与 `services/pick/seal_shape.py::HISTORY` 同一份数，t 为每笔 t）：
#   收盘封死 n=159 胜率 66.7% 均值 +2.086% t=+5.31
#   触板未封住（炸板）n=28 胜率 14.3% 均值 −4.022% t=−4.50
#   未触板 n=129 胜率 33.3% 均值 −1.127% t=−3.95
#   全体 n=316 胜率 48.4% 均值 +0.233% t=+0.87
# 形态的区分度远大于评分（评分 ≥70 档 t=0.01，基本无区分度）。
# 这里只做**判定**，不改任何判据、不改下单；数字由 `services/pick/seal_shape.py` 统计。
SHAPE_SEALED = '收盘封死'
SHAPE_ZHABAN = '触板未封住'
SHAPE_NONE = '未触板'
SHAPE_YIZI = '一字买不到'
# 盘中（15:00 前）用实时快照算出的形态还没定盘，不许冒充收盘形态（2026-12-23 修正：
# 原先只有 live_board 会改这两个标签，trades_detail 的持仓中行直接写「收盘封死」）。
SHAPE_INTRADAY_SEALED = '盘中封板'
SHAPE_INTRADAY_ZHABAN = '盘中触板'


def intraday_shape_label(shape: Optional[str], now_hm: Optional[str] = None) -> Optional[str]:
    """15:00 前把封死/炸板标成「盘中封板 / 盘中触板」；15:00 后原样返回（形态已定）。"""
    if not shape:
        return shape
    if now_hm is None:
        now_hm = datetime.now().strftime('%H:%M')
    if now_hm < '15:00':
        if shape == SHAPE_SEALED:
            return SHAPE_INTRADAY_SEALED
        if shape == SHAPE_ZHABAN:
            return SHAPE_INTRADAY_ZHABAN
    return shape


def limit_price_of(prev_close: float, code: str) -> float:
    """当日涨停价（前收 ×(1+板幅)，交易所口径四舍五入到分）；缺前收返回 0。"""
    return _limit_prices(prev_close, _limit_pct(code))[0]


def classify_shape(high: float, low: float, close: float, prev_close: float,
                   code: str) -> str:
    """当日形态（纯函数，自测直接打这里）。

    · 一字买不到 —— 最低价就贴着涨停价（当天根本没打开过），谁也买不到；
    · 收盘封死 —— 收盘仍钉在涨停价（炸过板、尾盘封回去的那种是能排到的）；
    · 触板未封住 —— 盘中摸到过涨停价但收盘没封住（炸板）；
    · 未触板 —— 当天压根没摸到涨停价。
    """
    lim = limit_price_of(prev_close, code)
    if not lim or lim <= 0:
        return SHAPE_NONE
    eps = REC_SIM_BOARD_EPS
    if low and low >= lim - eps:
        return SHAPE_YIZI
    if high and high >= lim - eps:
        if abs(high - close) < 1e-6 and close >= lim - eps:
            return SHAPE_SEALED
        return SHAPE_ZHABAN
    return SHAPE_NONE


def _limit_prices(prev_close: float, lim_pct: float) -> Tuple[float, float]:
    """按前收盘算出当日涨停价/跌停价（交易所口径：四舍五入到 0.01）。

    不直接用"涨幅≥9.7%"这种百分比近似：4 元以下的票四舍五入后涨停幅度会明显偏离 10%，
    而"封没封死"恰恰要拿**具体价位**比，差一分就判错。
    """
    if not prev_close or prev_close <= 0:
        return 0.0, 0.0
    return (round(prev_close * (1 + lim_pct / 100.0), 2),
            round(prev_close * (1 - lim_pct / 100.0), 2))


def load(since: str) -> Tuple[List[Dict], Dict[str, List[tuple]]]:
    """读推荐记录 + 这些票的完整日K（前复权）。"""
    import sqlite3
    from app.config import KLINE_HISTORY_DB_PATH, SQLITE_DB_PATH
    gconn = sqlite3.connect(SQLITE_DB_PATH, timeout=30)
    gconn.row_factory = sqlite3.Row
    kconn = sqlite3.connect(KLINE_HISTORY_DB_PATH, timeout=30)
    try:
        recs = [dict(r) for r in gconn.execute(
            'SELECT rec_date, symbol, name, price, score, change_percent, buy_timing '
            'FROM daily_recommendations WHERE rec_date>=? ORDER BY rec_date, sort_order',
            (since,)).fetchall()]
        # price/score 在表里是 TEXT（'28.14'），不转数字后面每一步都会在字符串上算数
        for r in recs:
            try:
                r['price'] = float(r['price'] or 0)
            except (TypeError, ValueError):
                r['price'] = 0.0
            try:
                r['score'] = float(r['score'] or 0)
            except (TypeError, ValueError):
                r['score'] = None
        bars = {}
        for code in sorted({(r['symbol'] or '')[2:] for r in recs}):
            bars[code] = kconn.execute(
                'SELECT date, open, high, low, close FROM stock_daily WHERE symbol=? '
                'ORDER BY date', (code,)).fetchall()
        return recs, bars
    finally:
        gconn.close()
        kconn.close()


def load_minute(codes, since: str) -> Dict[Tuple[str, str], Dict[str, tuple]]:
    """读这些票的 5 分钟线，返回 `{(6位代码, 日期): {bar结束时刻: row}}`。

    只在区间买入口径下才调（`entry_window` 非空），默认路径不碰这个库——
    `history_minute.db` 有 53 万根、100MB，`load()` 每 5 分钟被 SWR 刷一次，
    没必要为了走老口径去背这个 IO。缺数据时返回空 dict，由 `plan()` 退回记录价。
    """
    import sqlite3
    from app.config import MINUTE_HISTORY_DB_PATH
    out: Dict[Tuple[str, str], Dict[str, tuple]] = defaultdict(dict)
    codes = sorted({c for c in codes if c})
    if not codes:
        return out
    conn = sqlite3.connect(MINUTE_HISTORY_DB_PATH, timeout=30)
    try:
        for code in codes:
            sym = (('sh' + code) if code[0] == '6'
                   else (('sz' + code) if code[0] in '03' else ('bj' + code)))
            for row in conn.execute(
                    'SELECT date, time, open, high, low, close, volume, amount FROM minute_5m '
                    'WHERE symbol=? AND date>=? ORDER BY date, time', (sym, since)).fetchall():
                out[(code, row[0])][row[1]] = row
    except sqlite3.Error:
        return defaultdict(dict)          # 库不存在/表结构不符 → 当作没有分钟数据
    finally:
        conn.close()
    return out


def _hhmm(tm: str) -> str:
    """bar 的 time 是 17 位（YYYYMMDD+HHMMSS+000），取 HH:MM 给人看。"""
    return '%s:%s' % (tm[8:10], tm[10:12])


def _window_pick(cand: List[tuple], rule: str, seed_key: str) -> Tuple[float, str]:
    """在区间内的可买 bar 里选一个成交价。`cand` 已按时间升序。

    行结构见 `load_minute`：`(date, time, open, high, low, close, volume, amount)`，
    即 close 在 [5]、volume 在 [6]、amount 在 [7]。

    `random` 用 `hash(seed_key)` 定下标而不是 `random`——回测要可复现，
    同一天同一只票每次跑必须落在同一根 bar 上，否则曲线自己会漂。
    """
    if not cand:
        return 0.0, ''
    if rule == 'vwap':
        vol = sum((b[6] or 0) for _t, b in cand)
        amt = sum((b[7] or 0) for _t, b in cand)
        if vol > 0 and amt > 0:
            return amt / vol, '区间VWAP'
        rule = 'avg'                      # 成交额缺失时退回等权
    if rule == 'avg':
        return sum(b[5] for _t, b in cand) / len(cand), '区间均价'
    if rule == 'last':
        return cand[-1][1][5], '区间末根'
    if rule == 'random':
        i = abs(hash(seed_key)) % len(cand)
        return cand[i][1][5], '区间随机(%s)' % _hhmm(cand[i][0])
    return cand[0][1][5], '区间首根'       # 'first'


def parse_window(raw) -> Optional[Tuple[str, str]]:
    """把接口上的 `window='14:30-14:57'` 解析成 `('14:30','14:57')`；空串/None → None。

    解析失败一律当"没传"处理（走老口径），不抛异常：这是个可选增强参数，
    传错了不该让整个回测页 500 —— 但也不会静默切到区间口径，因为返回值是 None，
    曲线 key 上不会出现 `_win`，用户一眼能看出"没生效"。
    """
    if not raw:
        return None
    if isinstance(raw, (tuple, list)) and len(raw) == 2:
        return (str(raw[0]), str(raw[1]))
    parts = str(raw).replace('~', '-').replace('—', '-').split('-')
    parts = [p.strip() for p in parts if p.strip()]
    if len(parts) != 2:
        return None
    out = []
    for p in parts:
        hhmm = p.replace(':', '')
        if not (len(hhmm) == 4 and hhmm.isdigit()):
            return None
        h, m = int(hhmm[:2]), int(hhmm[2:])
        if not (0 <= h <= 23 and 0 <= m <= 59):
            return None
        out.append('%02d:%02d' % (h, m))
    return (out[0], out[1]) if out[0] < out[1] else None


def plan(recs: List[Dict], bars: Dict[str, List[tuple]], mode: str, entry: str = 'tailclose',
         auction_max_gap: float = 5.0,
         strict_seal: bool = False,
         mins: Optional[Dict[Tuple[str, str], Dict[str, tuple]]] = None,
         entry_window: Optional[Tuple[str, str]] = None,
         entry_rule: str = 'first',
         live_bars: Optional[Dict[str, Dict]] = None,
         allow_open: bool = False,
         pending_out: Optional[List[Dict]] = None) -> Tuple[List[Dict], List[Tuple[Dict, str]]]:
    """把每条推荐翻译成"哪天买、哪天卖、什么价"，先不谈钱 —— 资金循环交给 run()。

    mode: 'open' 次日开盘卖 / 'close' 次日尾盘（收盘）卖
    entry: 见 ENTRIES（生产只用 'tailclose'）；auction_max_gap 为旧参数，
           竞价口径删除后对 tailclose 没有任何影响，保留只是不破坏旧调用方。

    封板判定（2026-10-20 改，两个独立开关、都关掉即回到旧行为）：
      · `rec_sim_board_price_v2` 开：封不封死看**当日是否存在突破价成交**——
        买入侧「最低价 < 涨停价」即炸过板、存在过可买价（炸板回封算可买，但按收盘价买
        仍需排队，note 里标出来）；卖出侧「最高价 > 跌停价」即存在过可卖价。
        关：用旧口径（收盘==当日最高价 且 涨幅≥97%限额 视为封死）。
      · `rec_sim_defer_limit_down` 开：真一字跌停卖不掉就顺延到下一根K线，
        **open 和 close 两种卖法都判**（旧口径只判 open）。

    `live_bars` / `allow_open`（2026-12-22，用户「买入是买入，卖出时卖出，不必成对出现」）：
      · `live_bars` = {代码: {date, open, high, low, close, prevClose}} —— **盘中**用实时行情
        合成的当日日K（当日日K要等 18:15~20:15 同步才入库，白天没有）。只在该推荐日
        本地确实没有日K时才顶上，日期对不上就当没有，绝不覆盖历史日K。
      · `allow_open` —— 次日K还没到（卖出日定不下来）时，先记一笔**持仓中**（exit_price=None）
        而不是直接剔除：买入已经发生，卖出没发生就不该假装这笔不存在。
        **只允许发生在窗口最后一天**：中间某只票停牌/缺次日K 若被当成持仓中，会占用那天现金、
        改掉后面几天的分仓股数，明细就会和曲线分叉（这个仓绝对不能开）。
      · `pending_out` —— 2026-12-25（用户「这里感觉是不是少了一天，昨天买入的是啥」）：
        **中间那天**买入、买得进去、但**次日的日K还没入库**（当日日K 18:15~20:15 才同步）→
        卖出价定不下来。收进 `pending_out` **只做展示**：不进 orders（不占资金）、不进 skipped、
        不进已实现，明细与曲线仍逐分相等；等次日日K入库，它自动变成完整一笔。
        判据「该买入日 == 全库最后一天」：全库已有更晚的K时，这只票是自己缺下一根
        （停牌/长期无数据），仍按剔除处理 —— 别把停牌当成「待卖出」。
    """
    v2 = bool(_setting('rec_sim_board_price_v2', REC_SIM_BOARD_PRICE_V2))
    defer = bool(_setting('rec_sim_defer_limit_down', REC_SIM_DEFER_LIMIT_DOWN))
    live_bars = live_bars or {}
    by_date = defaultdict(list)
    for r in recs:
        by_date[r['rec_date']].append(r)
    orders, skipped = [], []
    last_rec_date = max(by_date) if by_date else ''
    # 全库最后一天（2026-12-25）：用来区分「次日日K还没入库」与「这只票自己缺下一根（停牌/长期无数据）」
    bars_last_date = max((b[-1][0] for b in (bars or {}).values() if b), default='')
    for d in sorted(by_date):
        for r in by_date[d]:
            code = (r['symbol'] or '')[2:]
            series = bars.get(code) or []
            idx = next((i for i, b in enumerate(series) if b[0] == d), None)
            live = live_bars.get(code)
            is_live = False
            if idx is None and live and live.get('date') == d:
                # 盘中：当日日K还没入库（要等 18:15~20:15 同步），用实时行情合成一根。
                # open/high/low/close 都是**当日真实价**，prevClose 也是真实昨收 —— 这样涨停价、
                # 封板判定、记录价区间判断与 rec_sim_live 是同一口径，不会两处判出不同结论。
                series = list(series) + [(d, float(live.get('open') or 0),
                                          float(live.get('high') or 0), float(live.get('low') or 0),
                                          float(live.get('close') or 0))]
                idx = len(series) - 1
                is_live = True
            if idx is None:
                skipped.append((r, '无当日K线'))
                continue
            buy_date = d
            _day, o, h, l, c = series[idx]
            prev_c = (float(live.get('prevClose') or 0) if is_live
                      else (series[idx - 1][4] if idx > 0 else None))
            chg = (c / prev_c - 1) * 100 if prev_c else 0.0
            lim = _limit_pct(code)
            rp = r['price'] or 0
            if rp and l * 0.99 <= rp <= h * 1.01:
                price, entry_note = rp, ''
            else:
                price = c
                entry_note = ('记录价越出当日高低区间(期间除权)→买入价改用当日复权收盘'
                              if rp else '记录价缺失→买入价用复权收盘')
            # 两档判据不能合成一个：
            #   sealed_at_close＝收盘仍钉在涨停价（只用于 note：盘中炸过板、收盘回封）；
            #   sealed_hard＝全天没有低于涨停价的成交（真一字/T字，谁都买不到 → 剔除）。
            lu_buy, ld_buy = _limit_prices(prev_c or 0, lim)
            if lu_buy > 0:
                sealed_at_close = (abs(h - c) < 1e-6 and c >= lu_buy - REC_SIM_BOARD_EPS)
            else:                                   # 没有前收（首日/缺数据）退回旧的百分比近似
                sealed_at_close = (abs(h - c) < 1e-6 and chg >= lim * 0.97)
            sealed_hard = ((l >= lu_buy - REC_SIM_BOARD_EPS) if (v2 and lu_buy > 0)
                           else sealed_at_close)
            sealed_note = ''
            if v2 and lu_buy > 0 and sealed_at_close and not sealed_hard:
                sealed_note = '盘中炸过板·收盘回封涨停（按收盘价买仍要排队）'
            sealed = sealed_at_close
            if entry == 'paiban':
                # 排板挂的是**涨停价**，不是收盘价：只有当天真的开过板（价格跌破涨停）才轮得到
                # 你成交，成交那一刻就是涨停价。收盘还封着的票两者数值相同（收盘=涨停价），
                # 但**盘中触板、收盘没封回去**的那部分，你是买在涨停价、当天就浮亏——
                # tailclose 按收盘价买，等于假设你能在炸板后的低价买到，是偏乐观的；
                # 这条是"排队排到"的真实版，仍只供离线对照，不进页面。
                if lu_buy <= 0:
                    skipped.append((r, '缺前收→算不出涨停价，排板无法判定'))
                    continue
                if sealed_hard:
                    skipped.append((r, '一字涨停（全天无低于涨停价的成交）→排板排不进'))
                    continue
                if h < lu_buy - REC_SIM_BOARD_EPS:
                    skipped.append((r, '全天未触板→没有板可排'))
                    continue
                price = lu_buy
                entry_note = ('排板成交在涨停价（收盘未回封，当天 %+.1f%%）'
                              % ((c / lu_buy - 1) * 100)
                              if c < lu_buy - REC_SIM_BOARD_EPS else '排板成交在涨停价（收盘回封）')
                sealed = False
                sealed_hard = False
            if sealed_hard:
                skipped.append((r, '一字涨停（全天无低于涨停价的成交）→买不到' if v2
                                else '尾盘已封死涨停，买不到'))
                continue
            # 严格封板口径（2026-12-04，用户「有些票尾盘是封死涨停的，你根本买不到」）：
            # 收盘回封的票里，如果 14:45 的记录价已经等于涨停价，说明那一刻就封死了，
            # 按这个价挂单就是排队，实际大概率成交不了。默认口径把它当成买到了（note 里
            # 只写"仍要排队"），这一档是它的诚实下界；`strict_seal=False` 时逐字节不变。
            # 区间口径下这条自动让位：真实 5 分钟 bar 已经把"买不买得到"判掉了，
            # 再叠一层近似只会把"14:45 封死但 14:50 又打开"的票误剔（实测 6 笔）。
            if (strict_seal and not entry_window and sealed_at_close and lu_buy > 0
                    and rp >= lu_buy - REC_SIM_BOARD_EPS):
                skipped.append((r, '尾盘已封死涨停（14:45 记录价=涨停价）→买不到'))
                continue
            # 区间买入口径（2026-12-04，用户「不能直接取具体某个时刻，应该按区间随机买」）：
            # 不再假设"一定能在 14:45 按记录价买到"，而是取 14:30 之后每根 5 分钟 bar，
            # 逐根判"这一档有没有低于涨停价的成交"——有，就说明那一刻挂单能成交。
            # 全区间一根都买不到 → 剔除，理由写清楚，不再拿记录价硬凑。
            # `entry_window=None` 时整段不执行，老口径逐字节不变。
            if entry_window:
                day_bars = (mins or {}).get((code, d)) or {}
                if not day_bars:
                    entry_note = '；'.join([x for x in (entry_note, '无分钟数据→退回记录价') if x])
                else:
                    lo_hms = entry_window[0].replace(':', '') + '00'
                    hi_hms = entry_window[1].replace(':', '') + '00'
                    # 行结构 (date, time, open, high, low, close, volume, amount)：
                    # low 在 [4]、close 在 [5]。可买判据 = 这根 5 分钟内出现过低于涨停价的成交。
                    cand = [(tm, b) for tm, b in sorted(day_bars.items())
                            if lo_hms < tm[8:14] <= hi_hms
                            and (lu_buy <= 0 or (b[4] or 0) < lu_buy - REC_SIM_BOARD_EPS)]
                    if not cand:
                        skipped.append((r, '区间 %s–%s 内全程封死涨停→买不到'
                                        % (entry_window[0], entry_window[1])))
                        continue
                    px, how = _window_pick(cand, entry_rule, '%s|%s' % (code, d))
                    if px <= 0:
                        skipped.append((r, '区间内可买bar价格异常(0)→买不到'))
                        continue
                    price = px
                    entry_note = '%s %s 成交' % (how, _hhmm(cand[0][0]))
            if idx + 1 >= len(series):
                if allow_open and d == last_rec_date:
                    # 买入已经发生、卖出还没定（次日K未入库 / 当天还在盘中）：
                    # 先记一笔「持仓中」，卖出价留空；等次日K入库，同一笔自然变成完整一笔。
                    # 只允许窗口最后一天（见上面 allow_open 的说明：中间那天占用现金会改分仓）。
                    # 价格必须是正数：零价单进 run() 会除零（2026-12-23 修，原先这里没校验）。
                    if price <= 0:
                        skipped.append((r, '价格数据为 0（停牌/缺数据）'))
                        continue
                    orders.append({'rec_date': d, 'buy_date': buy_date, 'sell_date': '',
                                   'entry_price': price, 'exit_price': None, 'r': r,
                                   'symbol': r['symbol'], 'name': r['name'], 'score': r['score'],
                                   'open_pos': True,
                                   'note': '；'.join([x for x in (
                                       (entry_note or sealed_note),
                                       '买入已发生·卖出待定（次日K未入库）') if x])})
                    continue
                if pending_out is not None and d == bars_last_date:
                    # 2026-12-25：中间那天买入、买得进去，但次日的日K还没入库（今晚同步）→
                    # 卖出价定不下来。**只做展示**：不进 orders（不占资金）、不进 skipped、不进已实现，
                    # 明细与曲线仍逐分相等；等次日日K入库，它自动变成完整一笔（届时不再走这里）。
                    if price <= 0:
                        skipped.append((r, '价格数据为 0（停牌/缺数据）'))
                        continue
                    pending_out.append({
                        'rec_date': d, 'buy_date': buy_date, 'sell_date': '',
                        'entry_price': price, 'r': r,
                        'symbol': r['symbol'], 'name': r['name'], 'score': r['score'],
                        'note': '；'.join([x for x in (
                            (entry_note or sealed_note),
                            '买入已发生·次日日K未入库→卖出待定') if x]),
                    })
                    continue
                skipped.append((r, '次日无K线(停牌/长期无数据)'))
                continue
            sell_i = idx + 1
            shifted = ''
            while sell_i < len(series):
                so, sh, sl, sc = (series[sell_i][1], series[sell_i][2],
                                  series[sell_i][3], series[sell_i][4])
                spc = series[sell_i - 1][4]
                schg = (sc / spc - 1) * 100 if spc else 0.0
                _, ld = _limit_prices(spc, lim)
                # 卖不卖得掉：v2 看"当天有没有过高于跌停价的成交"（最高价 > 跌停价 就能卖），
                # 最高价一分都没高出去 = 真一字跌停，挂着也出不去 → 顺延到下一根。
                # 旧口径只认"open==low==close 且跌≥97%限额"的那种一字，而且**只对开盘卖判**，
                # 尾盘卖（mode='close'）连这条都没有 —— 于是一字跌停照样按收盘价结算，回撤被低估。
                # defer 开关控制"这条是否也管尾盘卖"；v2+defer 都关掉 = 逐字节回到旧行为。
                apply_stuck = (mode == 'open') or defer
                stuck = False
                if apply_stuck:
                    if v2 and ld > 0:
                        stuck = (sh <= ld + REC_SIM_BOARD_EPS)
                        if stuck:
                            shifted = '一字跌停（全天无高于跌停价的成交）→顺延到下一根'
                    else:
                        stuck = (abs(so - sl) < 1e-6 and abs(so - sc) < 1e-6
                                 and schg <= -lim * 0.97)
                        if stuck:
                            shifted = '次日一字跌停→顺延到下一根'
                if not stuck:
                    break
                sell_i += 1
            if sell_i >= len(series):
                skipped.append((r, '顺延到最后一根仍卖不掉'))
                continue
            exit_price = series[sell_i][1] if mode == 'open' else series[sell_i][4]
            if price <= 0 or exit_price <= 0:
                skipped.append((r, '价格数据为 0（停牌/缺数据）'))
                continue
            orders.append({'rec_date': d, 'buy_date': buy_date, 'sell_date': series[sell_i][0],
                           'entry_price': price, 'exit_price': exit_price, 'r': r,
                           'symbol': r['symbol'], 'name': r['name'], 'score': r['score'],
                           # note 只做展示与复盘说明，不参与任何成交/收益计算；
                           # 这里把"越界改价""炸板回封""跌停顺延"三段都留下来（旧实现只留第一段），
                           # 是因为 v2 之后同一笔可能既改了买入价又被顺延，只留一个会误导弹道。
                           'note': '；'.join([x for x in ((entry_note or sealed_note), shifted) if x])})
    return orders, skipped


def run(orders: List[Dict], capital: float, whole_lots: bool = True,
        sizing: Optional[bool] = None, sizing_opts: Optional[Dict] = None,
        regime_map: Optional[Dict[str, Dict]] = None,
        keep_open: bool = False) -> Dict:
    """按交易日推进：先结算当天到期的卖出，再用**当时可用**的现金买当天的单。

    这一步不能省：竞价口径一笔占两天，若把每笔当成"当天买当天回款"来复利，
    资金周转过快、期末会明显偏高。返回里带逐日净值序列（页面画曲线用的就是它）。

    仓位规则（2026-10-20 加，默认关）：`sizing=None` 时读覆盖表/config；关掉就是老规则
    ——`budget = cash / 当天要买的只数`，满仓等分、不留缓冲。打开后每笔仓位取
    「风险预算÷止损幅度」与「单票上限」的较小值，再被「当天剩余总敞口」和现金夹住。
    对照脚本可以直接传 sizing=True/False 与 sizing_opts 覆盖参数，不必改配置。

    `regime_map`（2026-12-04）：`{买入日: {mult, expoMult, ...}}`，由
    `services/pick/market_regime.py` 按指数 MA20 生成。给了就在**最终仓位**上乘 `mult`、
    并把当天总敞口上限乘 `expoMult`——老规则与 sizing v2 两条路径都生效。不传则逐字节
    维持原行为（默认口径不变，历史曲线可比）。
    """
    opts = dict(sizing_opts or {})
    if sizing is None:
        sizing = bool(_setting('rec_sim_sizing_v2', REC_SIM_SIZING_V2))
    # ⚠️ 单位：覆盖表 `value()` 返回的是**界面单位（百分数）**——SPEC 里 scale=100 会把
    # config 的 0.015 换算成 1.5。所以这里四个值一律按百分数对待：risk÷stop 无量纲，正好就是
    # 仓位比例；cap 与 exposure_cap 要除以 100 才回到比例。`sizing_opts` 传参也用同一单位
    # （risk=1.5、stop=8、cap=25、exposure=60），别混着传 0.015 进去。
    risk = float(opts.get('risk', _setting('rec_sim_risk_per_trade', REC_SIM_RISK_PER_TRADE * 100)))
    stop = float(opts.get('stop', _setting('rec_sim_stop_pct', REC_SIM_STOP_PCT * 100)))
    cap = float(opts.get('cap', _setting('rec_sim_max_position_pct',
                                         REC_SIM_MAX_POSITION_PCT * 100))) / 100.0
    exposure_cap = float(opts.get('exposure', _setting('rec_sim_max_exposure_pct',
                                                        REC_SIM_MAX_EXPOSURE_PCT * 100))) / 100.0
    stats = {'sizing': sizing, 'risk': risk, 'stop': stop, 'cap': cap, 'exposure': exposure_cap,
             'per_trade_pct': round(min(risk / stop, cap) * 100, 2) if stop > 0 else None,
             'cap_hits': 0, 'no_room': 0, 'max_ratio': 0.0, 'one_stock_days': 0}
    buy_days = defaultdict(list)
    for o in orders:
        buy_days[o['buy_date']].append(o)
    # 持仓中的单 sell_date 为空串（卖出待定），不能混进交易日集合，否则会造出一个假日期
    days = sorted({o['buy_date'] for o in orders} | {o['sell_date'] for o in orders if o.get('sell_date')})
    cash, open_pos, trades, unsold = capital, [], [], []
    peak, mdd = capital, 0.0
    nav: List[Dict] = []
    for day in days:
        due, hold = [], []
        for p in open_pos:
            (due if p['sell_date'] == day else hold).append(p)
        open_pos = hold
        for p in due:
            cash += p['proceeds']
            trades.append(p)
        todays = buy_days.get(day) or []
        # 行情档位（2026-12-04）：没传 regime_map 时 mult=1、expo=原值，与原行为逐字节一致。
        _rm = (regime_map or {}).get(day) or {}
        _r_mult = float(_rm.get('mult', 1.0) or 1.0)
        _r_expo = exposure_cap * float(_rm.get('expoMult', 1.0) or 1.0)
        if todays and _rm:
            stats.setdefault('regime_hits', {})
            stats['regime_hits'][_rm.get('level', '?')] = \
                stats['regime_hits'].get(_rm.get('level', '?'), 0) + 1
        if todays and cash > 0:
            equity = cash + sum(p['cost'] for p in open_pos)      # 买之前当天的净值（成本法）
            held = equity - cash                                   # 已被持仓占用的敞口
            if len(todays) == 1:
                stats['one_stock_days'] += 1                        # "当天只 1 只→一笔押满"那种日子
            if sizing:
                # 每笔目标仓位 = min(风险预算÷止损幅度, 单票上限) × 行情倍数，
                # 再被"当天剩余总敞口"和可用现金夹住；关掉 sizing 就一个字都不受影响
                per = equity * min(risk / stop if stop > 0 else 1.0, cap) * _r_mult
                room = max(0.0, equity * _r_expo - held)
                budget = min(per, room / len(todays), cash / len(todays))
                if budget <= 0:
                    stats['no_room'] += len(todays)
                    for o in todays:
                        unsold.append((o['r'], '总敞口已满（风险预算口径），今天不加仓'))
                    continue
            else:
                budget = cash / len(todays) * _r_mult
            committed = 0.0
            for o in todays:
                budget_i = budget
                if sizing:
                    # 逐笔扣减：除了单票上限，还要保证"当天累计敞口"不越 expo 那条线
                    left = max(0.0, equity * _r_expo - held - committed)
                    budget_i = min(budget, left, cash)
                    if budget_i <= 0:
                        stats['cap_hits'] += 1
                        unsold.append((o['r'], '单票/总敞口上限已满'))
                        continue
                # whole_lots=False 是敏感性检验：100 股一手会让高价票自动少买、低价票多买，
                # 等于给权重掺了取整噪声。要看"等权满仓"的真实结果就得放开整股。
                shares = (int(budget_i / o['entry_price'] / 100) * 100 if whole_lots
                          else budget_i / o['entry_price'])
                if shares <= 0:
                    unsold.append((o['r'], f"一手要 {o['entry_price'] * 100:,.0f} 元，份额不够"))
                    continue
                cost = shares * o['entry_price'] + _fee_buy(shares * o['entry_price'])
                while cost > cash and shares > 0:
                    _prev = shares
                    shares = shares - 100 if whole_lots else shares * 0.98
                    # 两道收手，缺一都会出事（2026-11-07 实拍：有人打
                    # `/api/recommend-sim?capital=1&gap=0.5&lots=false`，这个 while 再也不出来，
                    # 而它跑在事件循环上 ⇒ 从那一刻起整个后端不响应任何请求，只能重启）：
                    # ① 佣金有最低 5 元（`FEE_MIN`），现金连最低佣金都不够时，再怎么缩股都买不进去，
                    #    老写法要一路缩到浮点下溢才可能出来；
                    # ② `whole_lots=False` 是乘法缩股，缩到最小次正规数（5e-324）后 `×0.98` 舍回它自己，
                    #    `shares` 不再单调下降 —— 这才是真正的死循环点。
                    if shares >= _prev or _fee_buy(0.0) > cash:
                        shares = 0.0
                        break
                    cost = (shares * o['entry_price'] + _fee_buy(shares * o['entry_price'])
                            if shares > 0 else 0)
                if shares <= 0:
                    unsold.append((o['r'], '现金不足一手'))
                    continue
                is_open = o.get('exit_price') is None
                if is_open:
                    # 卖出还没定：只记买入（成本已付、钱已占用），没有回款、没有收益率
                    proceeds, ret = None, None
                else:
                    proceeds = shares * o['exit_price'] - _fee_sell(shares * o['exit_price'])
                    ret = (proceeds / cost - 1) * 100
                cash -= cost
                committed += cost
                if equity > 0:
                    # 两种模式都统计：关掉 sizing 时这就是"现状单笔最大占净值比"的实测证据
                    stats['max_ratio'] = max(stats['max_ratio'], cost / equity)
                open_pos.append({**o, 'shares': shares, 'cost': cost, 'proceeds': proceeds,
                                 'ret': ret})
        invested = sum(p['cost'] for p in open_pos)
        _eq = cash + invested
        nav.append({'date': day, 'nav': round(_eq, 2),
                    'positions': len(open_pos), 'cash': round(cash, 2),
                    'exposurePct': round(invested / _eq * 100, 1) if _eq > 0 else 0.0})
        peak = max(peak, cash + invested)
        mdd = max(mdd, (peak - (cash + invested)) / peak * 100)
    for p in open_pos:                       # 日历尽头还没卖出的（最后一天之后无K线），按口径价收尾
        if p.get('exit_price') is None:
            continue                              # 持仓中：卖出待定，不进已实现、不进期末
        cash += p['proceeds']
        trades.append(p)
        nav.append({'date': p['sell_date'], 'nav': round(cash, 2), 'positions': 0,
                    'cash': round(cash, 2)})
    for p in trades:
        p.pop('r', None)
    open_positions = [p for p in open_pos if p.get('exit_price') is None]
    open_cost_raw = sum(p['cost'] for p in open_positions)
    return {'end': round(cash, 2), 'trades': trades, 'unsold': unsold,
            'mdd': round(mdd, 2), 'nav': nav, 'sizing': stats,
            'open_positions': open_positions,
            'open_cost': round(open_cost_raw, 2),
            # 已平仓口径的期末：把持仓中占用的那份钱加回来再舍一次（不能拿两个
            # 各自舍过的数相加 —— 那样会差 1 分，与曲线的期末就对不上了）
            'end_closed_basis': round(cash + open_cost_raw, 2)}


def _curve_stats(entry: str, mode: str, recs, bars, capital: float,
                 auction_max_gap: float, whole_lots: bool,
                 sizing: Optional[bool] = None, sizing_opts: Optional[Dict] = None,
                 regime_map: Optional[Dict[str, Dict]] = None,
                 strict_seal: bool = False,
                 mins: Optional[Dict[Tuple[str, str], Dict[str, tuple]]] = None,
                 entry_window: Optional[Tuple[str, str]] = None,
                 entry_rule: str = 'first') -> Dict:
    orders, skipped = plan(recs, bars, mode, entry=entry, auction_max_gap=auction_max_gap,
                           strict_seal=strict_seal, mins=mins,
                           entry_window=entry_window, entry_rule=entry_rule)
    res = run(orders, capital, whole_lots=whole_lots, sizing=sizing, sizing_opts=sizing_opts,
              regime_map=regime_map)
    trades, unsold = res['trades'], skipped + [(o, w) for o, w in res['unsold']]
    rets = [t['ret'] for t in trades]
    cost_sum = sum(t['cost'] for t in trades)
    reasons = defaultdict(int)
    for _r, why in unsold:
        reasons[why.split('，')[0].split('(')[0][:24]] += 1
    worst = min(trades, key=lambda t: t['ret']) if trades else None
    best = max(trades, key=lambda t: t['ret']) if trades else None
    # key 后缀优先级：strict > window —— 两者不会同时为真（plan() 里区间模式让位给真实 bar），
    # 但万一被外部硬拼，strict 的语义更具体，优先标它，避免出现两条同 key 的曲线。
    suffix = '_strict' if strict_seal else ('_win' if entry_window else '')
    win_label = ('%s–%s %s' % (entry_window[0], entry_window[1],
                               {'first': '首根成交', 'vwap': 'VWAP',
                                'avg': '均价', 'last': '末根', 'random': '随机'}.get(
                                    entry_rule, entry_rule))
                 if entry_window else '')
    return {
        'key': f'{entry}_{mode}{suffix}',
        'strict': strict_seal,
        'window': list(entry_window) if entry_window else None,
        'entry': entry, 'mode': mode,
        'entryLabel': (f'尾盘区间买入（{win_label}）' if entry_window else ENTRIES[entry]),
        'modeLabel': MODES[mode],
        'label': ((f'尾盘区间买入（{win_label}）' if entry_window else ENTRIES[entry])
                  + ' · ' + MODES[mode] + ('（严格封板）' if strict_seal else '')),
        'default': (entry, mode) in [(e, m) for e, m in
                                     [tuple(k.rsplit('_', 1)) for k in DEFAULT_CURVES]],
        'nav': res['nav'],
        'end': res['end'],
        'retPct': round((res['end'] / capital - 1) * 100, 2),
        'mdd': res['mdd'],
        'trades': len(trades),
        'skipped': len(unsold),
        'winRate': round(sum(1 for v in rets if v > 0) / len(rets) * 100, 1) if rets else None,
        'avgEqual': round(sum(rets) / len(rets), 2) if rets else None,
        'avgWeighted': round((sum(t['proceeds'] - t['cost'] for t in trades) / cost_sum * 100), 2)
        if cost_sum else None,
        'best': {k: best[k] for k in ('name', 'rec_date', 'ret')} if best else None,
        'worst': {k: worst[k] for k in ('name', 'rec_date', 'ret')} if worst else None,
        'skipReasons': dict(sorted(reasons.items(), key=lambda kv: -kv[1])),
        'notes': {t['name']: t['note'] for t in trades if t['note']},
        # 仓位规则的实际参数与触发次数（关掉 sizing 时也要回传，页面才能显示"现在是老规则"）
        'sizing': res.get('sizing'),
    }


def simulate(months: int = 3, capital: float = 100000.0, since: Optional[str] = None,
             auction_max_gap: float = 5.0, whole_lots: bool = True,
             with_benchmark: bool = False, sizing: Optional[bool] = None,
             sizing_opts: Optional[Dict] = None, regime: bool = False,
             strict_seal: bool = False, entry_window: Optional[Tuple[str, str]] = None,
             entry_rule: str = 'first') -> Dict:
    """一次算完两条真实成交口径（尾盘买 × 开盘卖/尾盘卖），给页面用。

    默认窗口=近 3 个月（与用户提的问题一致）；`since` 可以指定起始日。
    全程只读两个 SQLite 库，耗时约 0.2s（基准背景另加 ~2.5s，默认不算）。

    `regime=True`（2026-12-04）时按 `market_regime` 的指数 MA20 档位缩放仓位，
    默认 **False**——主曲线是历史评估基准，改口径会让之前看到的数字不可比，
    所以档位只在页面开关打开时才生效。

    `entry_window=('14:30','14:57')`（2026-12-04）时改用 5 分钟线逐 bar 判"买不买得到"，
    买入价取区间内第一根可买 bar 的收盘价（`entry_rule` 可换 vwap/avg/last/random）。
    默认 **None** 保持老口径，理由同上：主曲线要能跟历史数字对得上。
    开这个开关会多读一次 `history_minute.db`（约 1~2s），只在需要时才读。
    """
    if not since:
        since = (datetime.now() - timedelta(days=months * 31)).strftime('%Y-%m-%d')
    recs, bars = load(since)
    days = sorted({r['rec_date'] for r in recs})
    last_bar = max((b[-1][0] for b in bars.values() if b), default='')
    regime_map = None
    if regime:
        from services.pick import market_regime
        regime_map = market_regime.series(since)
    mins = None
    if entry_window:
        mins = load_minute({(r['symbol'] or '')[2:] for r in recs}, since)
    out = {
        'window': {
            'since': since, 'until': days[-1] if days else '',
            'recDays': len(days), 'recCount': len(recs),
            'lastKlineDate': last_bar, 'months': months,
        },
        'capital': capital,
        'auctionMaxGap': auction_max_gap,
        'wholeLots': whole_lots,
        'regime': regime,
        'strictSeal': strict_seal,
        'entryWindow': list(entry_window) if entry_window else None,
        'entryRule': entry_rule if entry_window else None,
        'curves': [],
        'generatedAt': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
    }
    if regime_map is not None:
        from services.pick import market_regime
        out['regimeInfo'] = market_regime.summary(regime_map)
    for entry in ('tailclose',):
        for mode in ('open', 'close'):
            out['curves'].append(_curve_stats(entry, mode, recs, bars, capital,
                                              auction_max_gap, whole_lots,
                                              sizing=sizing, sizing_opts=sizing_opts,
                                              regime_map=regime_map))
    if entry_window:
        # 区间口径**并排**而不是替换（2026-12-04）：老口径是历史基准，替换掉用户就
        # 没法回答"到底差多少"。这里多算两条 `_win`，页面把两条摆一起。
        for entry in ('tailclose',):
            for mode in ('open', 'close'):
                out['curves'].append(_curve_stats(entry, mode, recs, bars, capital,
                                                  auction_max_gap, whole_lots,
                                                  sizing=sizing, sizing_opts=sizing_opts,
                                                  regime_map=regime_map,
                                                  mins=mins, entry_window=entry_window,
                                                  entry_rule=entry_rule))
    if strict_seal:
        # 双口径并排（2026-12-04）：额外算一套"14:45 已封死就算买不到"的诚实下界，
        # 让页面把两条摆在一起，而不是只展示乐观那条。key 加 _strict 后缀。
        # 区间口径下这套不叠加（真实 bar 已判过买不买得到），否则会误剔"14:45 封死
        # 但之后打开"的票——实测 6 笔。所以开区间时 strict 只在没开区间的主曲线上算。
        for entry in ('tailclose',):
            for mode in ('open', 'close'):
                out['curves'].append(_curve_stats(entry, mode, recs, bars, capital,
                                                  auction_max_gap, whole_lots,
                                                  sizing=sizing, sizing_opts=sizing_opts,
                                                  regime_map=regime_map, strict_seal=True))
    if with_benchmark:
        out['benchmark'] = benchmark(since)
    return out


def trades_detail(months: int = 3, capital: float = 100000.0, mode: str = 'open',
                  since: Optional[str] = None, auction_max_gap: float = 5.0,
                  whole_lots: bool = True, limit: int = 2000,
                  regime: bool = False, strict_seal: bool = False,
                  entry_window: Optional[Tuple[str, str]] = None,
                  entry_rule: str = 'first',
                  include_open: bool = True,
                  live_bars: Optional[Dict[str, Dict]] = None,
                  live_mins: Optional[Dict[Tuple[str, str], Dict[str, tuple]]] = None,
                  now_hm: Optional[str] = None) -> Dict:
    """逐笔成交明细（2026-12-04）：把曲线上的每笔买卖摊开成可核对的流水。

    为什么单开一个接口：`simulate()` 的结果进 SWR 缓存、两条口径一次算完，把上百笔
    明细一起塞进去会让缓存体积翻倍，而绝大多数时候没人展开看。这里按需算一次
    （同一个 `plan()`/`run()` 引擎，绝不另写一套撮合，否则页面和曲线会分叉）。

    返回三块：
      · `rows`    —— 每笔：买/卖日期、代码、名称、买入价、卖出价、股数、成本、回款、收益率、备注；
      · `skipped` —— 计划里被剔除的票及原因（一字封死买不到、现金不足一手等），
                     只列不算，缺了它"为什么少了某只票"就无从核对；
      · `byDay`   —— 按卖出日聚合的已实现盈亏，用来和净值曲线逐日对账。

    `mode` 只接受 `open`/`close`（页面两条口径），`entry` 固定 `tailclose`——
    `paiban` 是离线反事实口径，不进页面。
    """
    if mode not in ('open', 'close'):
        raise ValueError("mode must be 'open' or 'close'")
    if not since:
        since = (datetime.now() - timedelta(days=months * 31)).strftime('%Y-%m-%d')
    recs, bars = load(since)
    days = sorted({r['rec_date'] for r in recs})
    last_bar = max((b[-1][0] for b in bars.values() if b), default='')
    mins = load_minute({(r['symbol'] or '')[2:] for r in recs}, since) if entry_window else None
    if entry_window and live_mins:
        # 盘中：当日 5 分钟线还没进库（库里要等收盘后才有），用实时拉的那份顶上
        for (code, day), _bars in live_mins.items():
            if not mins:
                mins = defaultdict(dict)
            mins[(code, day)].update(_bars)
    # pending（2026-12-25）：中间那天买入、次日日K未入库的票 —— 只展示，不占资金、不进已实现
    pending = []
    orders, skipped = plan(recs, bars, mode, entry='tailclose',
                           auction_max_gap=auction_max_gap, strict_seal=strict_seal,
                           mins=mins, entry_window=entry_window, entry_rule=entry_rule,
                           live_bars=live_bars, allow_open=include_open,
                           pending_out=(pending if include_open else None))
    regime_map = None
    if regime:
        from services.pick import market_regime
        regime_map = market_regime.series(since)
    res = run(orders, capital, whole_lots=whole_lots, regime_map=regime_map,
              keep_open=include_open)
    trades = res['trades']

    def _shape_of(item) -> Optional[str]:
        """这一笔的**当日形态**（收盘封死 / 触板未封住 / 未触板 / 一字买不到）。

        盘中那笔（当日日K还没入库）用实时行情合成的那根算，判据与回测同一把尺子。
        15:00 前实时快照还没定盘 → 标「盘中封板 / 盘中触板」（与 live_board 同一口径）；
        15:00 后才用收盘形态。拿不到就返回 None（不编形态）。
        """
        code = (item.get('symbol') or '')[2:]
        buy_date = item.get('buy_date') or item.get('rec_date')
        live = (live_bars or {}).get(code)
        if live and live.get('date') == buy_date:
            return intraday_shape_label(
                classify_shape(float(live.get('high') or 0), float(live.get('low') or 0),
                               float(live.get('close') or 0),
                               float(live.get('prevClose') or 0), code),
                now_hm)
        series = bars.get(code) or []
        idx = next((i for i, b in enumerate(series) if b[0] == buy_date), None)
        if idx is None:
            return None
        b = series[idx]
        prev = series[idx - 1][4] if idx > 0 else 0.0
        return classify_shape(b[2], b[3], b[4], prev, code)

    rows = []
    # 逐笔盈亏先按**未舍入**的原始值累加，最后统一 round：若先把每笔 pnl 舍到分再加总，
    # 108 笔能漂 0.05 元，期末−期初就和逐笔合计对不上，用户一核就以为账有鬼（2026-12-04 自测抓到）。
    raw_pnl = 0.0
    raw_by_day = defaultdict(lambda: {'trades': 0, 'pnl': 0.0})
    for t in trades:
        cost = t['cost']
        pnl = t['proceeds'] - cost
        raw_pnl += pnl
        a = raw_by_day[t['sell_date']]
        a['trades'] += 1
        a['pnl'] += pnl
        rows.append({
            'symbol': t['symbol'], 'name': t['name'], 'score': t.get('score'),
            'recDate': t['rec_date'], 'buyDate': t['buy_date'], 'sellDate': t['sell_date'],
            # 价格不截位：前复权价常有 4~5 位小数，截到 3 位后「股数×价」复算会差近 1 元
            # （sh603999 实拍：3000 股 × 0.00027 = 0.81 元），展示层再决定显示几位。
            'buyPrice': t['entry_price'], 'sellPrice': t['exit_price'],
            'shares': t['shares'], 'cost': cost, 'proceeds': t['proceeds'],
            # 档位（2026-12-04）：只在开了 regime 时有值，方便逐笔核对"这笔是按哪档下的仓"
            'regime': ((regime_map or {}).get(t['buy_date']) or {}).get('label'),
            'regimeMult': ((regime_map or {}).get(t['buy_date']) or {}).get('mult'),
            'pnl': pnl, 'ret': round(t['ret'], 2),
            'note': t.get('note') or '',
            'shape': _shape_of(t),          # 当日形态（2026-12-22）：形态级胜率实测见 seal_shape
        })
    rows.sort(key=lambda r: (r['buyDate'], r['symbol']))

    # 持仓中（2026-12-22，用户「买入是买入，卖出时卖出，不必非得成对出现」）：
    # 买入已经发生、卖出还没定的那几笔 —— 盘中实时（当日日K/分钟线都还没入库）或次日K未入库。
    # 单独一组，**不进**「笔成交/期末/已实现/胜率/回撤」这些头条数字：头条必须与曲线逐分相等，
    # 持仓占用的钱另起一行说明，不混进已实现。
    open_cost = res.get('open_cost') or 0.0
    # 已平仓口径的期末（＝曲线期末）：持仓中占用的钱加回来，但**只舍一次**，
    # 否则「两个各自舍过的数相加」会差 1 分，页面与曲线就对不上了。
    closed_end = res.get('end_closed_basis') if include_open else res['end']
    open_rows = []
    for _p in (res.get('open_positions') or []):
        open_rows.append({
            'symbol': _p.get('symbol'), 'name': _p.get('name'), 'score': _p.get('score'),
            'recDate': _p.get('rec_date'), 'buyDate': _p.get('buy_date'), 'sellDate': '',
            'buyPrice': _p.get('entry_price'), 'sellPrice': None,
            'shares': _p.get('shares'), 'cost': _p.get('cost'), 'proceeds': None,
            'pnl': None, 'ret': None, 'open': True,
            'statusText': '持仓中·卖出待定',
            'shape': _shape_of(_p),         # 当日形态：今天买进去的那只属于哪一档
            'note': _p.get('note') or '',
        })
    open_rows.sort(key=lambda r: (r['buyDate'] or '', r['symbol'] or ''))

    # 待卖出·次日日K未入库（2026-12-25）：中间那天买入的票 —— 买得进去，但次日的日K还没入库
    #（当日日K 18:15~20:15 才同步），卖出价定不下来。**不进已平仓、不进持仓中、不占资金**：
    # 它只说明「当天确实买进去了」；这批钱在本回测口径里没有被占用，所以股数/成本没有对应值 ——
    # 留空，不编数。真实占用（模拟盘）是多少不归这条口径管。
    pending_rows = []
    for _p in pending:
        pending_rows.append({
            'symbol': _p.get('symbol'), 'name': _p.get('name'), 'score': _p.get('score'),
            'recDate': _p.get('rec_date'), 'buyDate': _p.get('buy_date'), 'sellDate': '',
            'buyPrice': _p.get('entry_price'), 'sellPrice': None,
            'shares': None, 'cost': None, 'proceeds': None,
            'pnl': None, 'ret': None, 'pending': True,
            'statusText': '待卖出·次日日K未入库',
            'shape': _shape_of(_p),
            'note': _p.get('note') or '',
        })
    pending_rows.sort(key=lambda r: (r['buyDate'] or '', r['symbol'] or ''))

    # 被剔除的票：`plan()` 的 skipped 是 (推荐行, 原因)，`run()` 的 unsold 是 (推荐行, 原因)
    # （现金不足一手、总敞口已满这类只有撮合阶段才知道），两边都要列。
    skipped_rows = []
    for r, why in list(skipped) + [(o, w) for o, w in res['unsold']]:
        skipped_rows.append({
            'symbol': r.get('symbol'), 'name': r.get('name'),
            'recDate': r.get('rec_date'), 'reason': why,
        })

    by_day = [{'date': d, 'trades': v['trades'], 'pnl': v['pnl']}
              for d, v in sorted(raw_by_day.items())]

    rets = [r['ret'] for r in rows]
    cost_sum = sum(r['cost'] for r in rows)
    total = len(rows)
    _ret = {
        'window': {'since': since, 'until': days[-1] if days else '',
                   'recDays': len(days), 'recCount': len(recs),
                   'lastKlineDate': last_bar, 'months': months},
        'key': f'tailclose_{mode}' + ('_win' if entry_window else ''),
        'entry': 'tailclose', 'mode': mode,
        'entryLabel': (f'尾盘区间买入（{entry_window[0]}–{entry_window[1]}）'
                       if entry_window else ENTRIES['tailclose']),
        'modeLabel': MODES[mode],
        'entryWindow': list(entry_window) if entry_window else None,
        'entryRule': entry_rule if entry_window else None,
        'capital': capital,
        'summary': {
            'trades': total,
            'skipped': len(skipped_rows),
            'end': round(closed_end, 2),
            'retPct': round((closed_end / capital - 1) * 100, 2),
            'mdd': res['mdd'],
            'winRate': round(sum(1 for v in rets if v > 0) / total * 100, 1) if total else None,
            'avgEqual': round(sum(rets) / total, 2) if total else None,
            'avgWeighted': round(sum(r['pnl'] for r in rows) / cost_sum * 100, 2) if cost_sum else None,
            'pnlTotal': round(raw_pnl, 2),
            'openCount': len(open_rows),
            'openCost': open_cost,
            'pendingCount': len(pending_rows),
        },
        'rows': rows[:limit],
        'openRows': open_rows,
        'pendingRows': pending_rows,
        # 当日形态（2026-12-22）：把"这批票到底是哪种形态、哪种形态历史上更稳"
        # 摆在明细旁边。形态统计只读、只描述，不改任何判据。
        'shapeStats': _shape_stats(rows),
        'shapeHistory': _shape_history(),
        'shapeForward': _shape_forward(),
        'truncated': total > limit,
        'totalRows': total,
        'skipped': skipped_rows,
        'byDay': by_day,
        'regime': regime,
        'strictSeal': strict_seal,
        'generatedAt': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
    }
    if regime_map is not None:
        from services.pick import market_regime
        out_regime = market_regime.summary(regime_map)
        out_regime['hits'] = res.get('sizing', {}).get('regime_hits') or {}
        return {**_ret, 'regimeInfo': out_regime}
    return _ret


def open_hold_excess(months: int = 6, since: Optional[str] = None,
                     hold_days: Tuple[int, ...] = (1, 3, 5, 10),
                     slippage_bps: int = 10) -> Dict:
    """次日开盘买入、持有 N 个交易日卖出的**可执行超额**（2026-10-22，P0 评估基座）。

    为什么单独算这一条：现有六条曲线是"次日就卖"的短线口径，回答不了
    "这些票拿 5 天到底行不行"。而 `daily_recommendations.price` 是推荐时点的参考价，
    用它当买入价会混入"当天已经涨了多少"的日内收益；这里统一改用**次日开盘价**，
    与实盘最容易执行的动作一致，再和同期范围内的等权基准（同样次日开盘买、持 N 日）
    逐日对齐，超额才不是 beta 冒充 alpha。

    口径：
      · 买入：推荐日下一交易日开盘；次日一字涨停买不到 → 跳过；
      · 卖出：买入后第 N 个交易日开盘；
      · 费用：买卖双边按 10 万名义本金计，和 rec_sim 主引擎同一套费率；
      · 滑点：买卖各按 slippage_bps 基点恶化成交价；默认 10bp/边是情景假设，不是实测；
      · 基准：选股范围内所有票，同一买入日开盘买、同一持有期开盘卖，等权平均；
      · 超额：推荐和基准都扣相同费用/滑点，只在相同买入日有基准时配对。

    此处历史股票范围按当前 selectable universe 回看，仍有幸存者偏差；前向口径另由
    candidate_pool_shadow 只使用当日留存的股票范围快照。
    """
    if type(slippage_bps) is not int or not 0 <= slippage_bps <= 50:
        raise ValueError('slippage_bps must be an integer from 0 to 50')
    if not since:
        since = (datetime.now() - timedelta(days=months * 31)).strftime('%Y-%m-%d')
    import sqlite3
    from app.config import KLINE_HISTORY_DB_PATH

    recs, bars = load(since)
    days = sorted({r['rec_date'] for r in recs})
    target_dates = set()
    per_day: Dict[int, List[Dict]] = {n: [] for n in hold_days}
    skipped: Dict[str, int] = {}

    def _skip(reason: str):
        skipped[reason] = skipped.get(reason, 0) + 1

    for r in recs:
        code = (r['symbol'] or '')[2:]
        series = bars.get(code) or []
        idx = next((i for i, b in enumerate(series) if b[0] == r['rec_date']), None)
        if idx is None:
            _skip('推荐日无K线')
            continue
        j = idx + 1
        if j >= len(series):
            _skip('次日无K线')
            continue
        b0, b1 = series[idx], series[j]
        o1, h1, l1, c1 = b1[1], b1[2], b1[3], b1[4]
        lim = _limit_pct(code)
        _, lu = _limit_prices(b0[4], lim)
        if (lu > 0 and abs(o1 - h1) < 1e-6 and abs(o1 - l1) < 1e-6
                and c1 >= lu - REC_SIM_BOARD_EPS):
            _skip('次日一字涨停买不到')
            continue
        if not o1 or o1 <= 0:
            _skip('次日开盘价无效')
            continue
        target_dates.add(b1[0])
        for n in hold_days:
            k = j + n
            if k >= len(series):
                _skip(f'持有{n}日K线不足')
                continue
            exit_px = series[k][1]
            if not exit_px or exit_px <= 0:
                _skip(f'持有{n}日开盘价无效')
                continue
            ret = _net_return_with_slippage(o1, exit_px, slippage_bps)
            per_day[n].append({'date': b1[0], 'ret': ret, 'month': b1[0][:7],
                               'code': code, 'entry': o1, 'exit': exit_px})

    # 基准：仍用选股范围内全部票、同一买入日、同一持有期，但改成"票 × 交易日"矩阵一次算完。
    # 旧版逐票两两配对 + 逐票算费，6 个月 30 万行来回搬实测 8 秒；矩阵法只搬一次数据、
    # 每只票顺着时间轴累加，实测约 2.5 秒。不引 numpy：venv 里没有，核心服务不为一个
    # 基准函数新增第三方依赖（2026-10-23 踩过：系统 Python 有 numpy、服务跑在 venv 里就 500）。
    bench: Dict[int, Dict[str, float]] = {n: {} for n in hold_days}
    scope_desc = ''
    if target_dates:
        conn = sqlite3.connect(KLINE_HISTORY_DB_PATH, timeout=60)
        try:
            try:
                from services.data import universe
                scope = {s[-6:] for s in universe.eligible_symbols()}
                scope_desc = universe.describe_selectable()
            except Exception:
                scope, scope_desc = None, '（范围读取失败，按全库算）'
            kdays = [r[0] for r in conn.execute(
                'SELECT DISTINCT date FROM stock_daily WHERE date>=? ORDER BY date',
                (since,)).fetchall()]
            if scope:
                # 2462 只票塞不进 IN (...) 的参数上限，用临时表让 SQLite 自己 join。
                conn.execute('CREATE TEMP TABLE sc(symbol TEXT PRIMARY KEY)')
                conn.executemany('INSERT INTO sc VALUES (?)', [(s,) for s in scope])
                rows = conn.execute(
                    'SELECT d.symbol,d.date,d.open FROM stock_daily d '
                    'JOIN sc ON sc.symbol=d.symbol WHERE d.date>=? AND d.open>0',
                    (since,)).fetchall()
            else:
                rows = conn.execute(
                    'SELECT symbol,date,open FROM stock_daily '
                    'WHERE date>=? AND open>0', (since,)).fetchall()
        finally:
            conn.close()
        didx = {d: i for i, d in enumerate(kdays)}
        code_at: Dict[str, int] = {}
        mat: List[List[Optional[float]]] = []
        for sym, d, o in rows:
            j = didx.get(d)
            if j is None:
                continue
            ci = code_at.get(sym)
            if ci is None:
                ci = code_at[sym] = len(mat)
                mat.append([None] * len(kdays))
            mat[ci][j] = o
        sums = {n: [0.0] * len(kdays) for n in hold_days}
        counts = {n: [0] * len(kdays) for n in hold_days}
        for row in mat:
            for n in hold_days:
                if n >= len(kdays):
                    continue
                s, c = sums[n], counts[n]
                for i in range(len(kdays) - n):
                    a, b = row[i], row[i + n]
                    if a and b:
                        s[i] += _net_return_with_slippage(a, b, slippage_bps)
                        c[i] += 1
        for n in hold_days:
            if n >= len(kdays):
                continue
            for i in range(len(kdays) - n):
                if not counts[n][i]:
                    continue
                bench[n][kdays[i]] = sums[n][i] / counts[n][i]

    by_day = {}
    by_month: Dict[str, Dict[str, Dict]] = {}
    for n in hold_days:
        rows = per_day[n]
        paired = [x for x in rows if x['date'] in bench[n]]
        ex_list = [x['ret'] - bench[n][x['date']] for x in paired]
        bench_vals = [bench[n][x['date']] for x in paired]
        by_day[str(n)] = {
            'n': len(paired), 'totalN': len(rows), 'pairedN': len(paired),
            'winRate': round(sum(1 for x in paired if x['ret'] > 0) / len(paired) * 100, 1)
            if paired else None,
            'avg': round(sum(x['ret'] for x in paired) / len(paired), 2) if paired else None,
            'benchAvg': round(sum(bench_vals) / len(bench_vals), 2) if bench_vals else None,
            'excess': round(sum(ex_list) / len(ex_list), 2) if ex_list else None,
        }
        for x in paired:
            m = by_month.setdefault(x['month'], {}).setdefault(
                str(n), {'n': 0, 'sum': 0.0, 'win': 0, 'exc': [], 'bench': []})
            m['n'] += 1
            m['sum'] += x['ret']
            m['win'] += 1 if x['ret'] > 0 else 0
            if x['date'] in bench[n]:
                m['exc'].append(x['ret'] - bench[n][x['date']])
                m['bench'].append(bench[n][x['date']])
    for mon, d in by_month.items():
        for n, m in d.items():
            m['avg'] = round(m['sum'] / m['n'], 2) if m['n'] else None
            m['winRate'] = round(m['win'] / m['n'] * 100, 1) if m['n'] else None
            m['excess'] = round(sum(m['exc']) / len(m['exc']), 2) if m['exc'] else None
            del m['sum'], m['win'], m['exc'], m['bench']
    return {
        'available': bool(recs), 'since': since,
        'until': days[-1] if days else '', 'recCount': len(recs), 'days': list(hold_days),
        'byDay': by_day, 'byMonth': by_month, 'skipped': skipped,
        'scopeText': scope_desc,
        'slippageBpsPerSide': slippage_bps,
        'feeModel': '买卖佣金单边万五（最低5元）+卖出印花税万五+双边过户费万0.1',
        'commissionRatePerSide': FEE_RATE,
        'commissionMinimum': FEE_MIN,
        'costModel': '费用按feeModel；双边滑点按指定基点恶化成交价。历史基准使用当前股票范围，存在幸存者偏差。',
        'generatedAt': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
    }


def _rt_cost_pct(entry: float, exit_px: float) -> float:
    """双边费用占名义本金的比例（%）。按 10 万本金算，避免最低 5 元佣金扭曲小单。"""
    amt = 100000.0
    qty = amt / entry
    return (_fee_buy(amt) + _fee_sell(qty * exit_px)) / amt * 100.0


def _net_return_with_slippage(entry: float, exit_px: float, slippage_bps: int) -> float:
    """净收益率：买入价上浮、卖出价下调同一单边滑点，再扣双边费用。"""
    slip = slippage_bps / 10000.0
    entry_fill = entry * (1.0 + slip)
    exit_fill = exit_px * (1.0 - slip)
    gross = (exit_fill / entry_fill - 1.0) * 100.0
    return gross - _rt_cost_pct(entry_fill, exit_fill)


def benchmark(since: str) -> Dict:
    """同期背景：数据范围内等权买入持有。

    注意这是**事后信息**（范围按今天的市值/流动性表判定），只用来看行情冷热，
    不能当成"策略跑赢/跑输"的严格基准 —— 所以页面默认不请求它（要多花 2.5 秒）。
    """
    import sqlite3
    from app.config import KLINE_HISTORY_DB_PATH
    conn = sqlite3.connect(KLINE_HISTORY_DB_PATH, timeout=30)
    try:
        kdays = [r[0] for r in conn.execute(
            'SELECT DISTINCT date FROM stock_daily WHERE date>=? ORDER BY date', (since,))]
        if len(kdays) < 2:
            return {'available': False}
        a, b = kdays[0], kdays[-1]
        try:
            from services.data import universe
            scope = {s[-6:] for s in universe.eligible_symbols()}
            desc = universe.describe_selectable()
        except Exception:
            scope, desc = None, '（范围读取失败，按全库算）'
        got = []
        for sym, x, y in conn.execute(
                'SELECT symbol, MAX(CASE WHEN date=? THEN close END), '
                'MAX(CASE WHEN date=? THEN close END) FROM stock_daily GROUP BY symbol', (a, b)):
            if x and y and (scope is None or sym in scope):
                got.append((y / x - 1) * 100)
        if not got:
            return {'available': False}
        return {'available': True, 'from': a, 'to': b, 'count': len(got),
                'avgPct': round(sum(got) / len(got), 2), 'scopeText': desc}
    finally:
        conn.close()


# ---------- 日常监控：把真实成交曲线变成每天一个点 ----------
#
# 为什么要有这张表（2026-10-18，实施计划 P0-0）：路线图里所有"放宽/多推/改模式"的提案，
# 判据都写成"rec_sim 真实成交口径不恶化"。但 simulate() 是一次性现算的，
# 没有历史点就没法回答"上周那次改动之后有没有恶化"——只能重新跑一遍，
# 而重新跑用的是**今天为止的全部推荐**，窗口一直在动，前后两天的数字根本不可比。
# 所以每天固定时刻算一次、把窗口和数字一起存下来，之后的比较才有同一个基准。

_DDL_DAILY = '''CREATE TABLE IF NOT EXISTS rec_sim_daily (
    run_date   TEXT NOT NULL,
    key        TEXT NOT NULL,
    entry      TEXT NOT NULL,
    mode       TEXT NOT NULL,
    end        REAL,
    ret_pct    REAL,
    mdd        REAL,
    trades     INTEGER,
    skipped    INTEGER,
    win_rate   REAL,
    avg_equal  REAL,
    avg_weighted REAL,
    window_since TEXT,
    window_until TEXT,
    capital    REAL,
    created_at TEXT,
    PRIMARY KEY (run_date, key)
)'''


def record_daily(capital: float = 100000.0, months: int = 3) -> Dict:
    """每日跑一次两条真实成交口径并落库（同一 run_date 重跑覆盖自己）。返回摘要。"""
    from db.database import get_db_conn
    now = datetime.now()
    run_date = now.strftime('%Y-%m-%d')
    res = simulate(months=months, capital=capital)
    rows = [(run_date, c['key'], c['entry'], c['mode'], c['end'], c['retPct'], c['mdd'],
             c['trades'], c['skipped'], c['winRate'], c['avgEqual'], c['avgWeighted'],
             res['window']['since'], res['window']['until'], capital,
             now.strftime('%Y-%m-%d %H:%M:%S')) for c in res['curves']]
    conn = get_db_conn(wait_for_lock=True)
    try:
        conn.execute(_DDL_DAILY)
        conn.execute('DELETE FROM rec_sim_daily WHERE run_date=?', (run_date,))
        conn.executemany('INSERT INTO rec_sim_daily (run_date,key,entry,mode,end,ret_pct,mdd,'
                         'trades,skipped,win_rate,avg_equal,avg_weighted,window_since,'
                         'window_until,capital,created_at) VALUES (' +
                         ','.join('?' * 16) + ')', rows)
        conn.commit()
    finally:
        conn.close()
    head = {c['key']: c for c in res['curves']}
    o, c = head.get('tailclose_open'), head.get('tailclose_close')
    sealed = sum(v for k, v in ((o.get('skipReasons') or {}).items())
                 if '一字' in k or '封死' in k) if o else 0
    summary = (f"真实成交·开盘卖 {o['retPct']:+.2f}%（{o['trades']}笔，"
               f"{sealed} 条一字封死买不到）／尾盘卖 "
               f"{c['retPct']:+.2f}%（{c['trades']}笔）" if o and c else '无数据')
    print(f'[可成交性监控] {run_date} 窗口 {res["window"]["since"]}~{res["window"]["until"]}：{summary}')
    return {'runDate': run_date, 'summary': summary, 'curves': len(rows),
            'window': res['window']}


def daily_history(days: int = 40) -> List[Dict]:
    """最近的每日监控点（前端画真实成交口径收益随时间的走势用）。"""
    from db.database import get_db_conn
    conn = get_db_conn()
    try:
        conn.execute(_DDL_DAILY)
        latest = [r[0] for r in conn.execute(
            'SELECT DISTINCT run_date FROM rec_sim_daily ORDER BY run_date DESC LIMIT ?',
            (days,)).fetchall()]
        if not latest:
            return []
        ph = ','.join('?' * len(latest))
        return [dict(r) for r in conn.execute(
            f'SELECT * FROM rec_sim_daily WHERE run_date IN ({ph}) '
            'ORDER BY run_date, key', sorted(latest)).fetchall()]
    finally:
        conn.close()

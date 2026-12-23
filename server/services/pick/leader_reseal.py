"""leader_reseal.py - 龙头「分歧转一致」推送通道（2026-12-19，用户要求）

为什么要有它
------------
用户 2026-12-19 反馈："好的票还是没法第一时间发现，甚至涨了好多、成为市场龙头了都还没推送，
起码在分歧转一致时给我推送"。实拍两只票（数据都来自 `history_kline.db` / `push_sent_log`）：
  · 二六三 sz002467：12-08~12-10 三连板（4.19→5.58），12-11 断板 −5.73%（分歧），
    12-14 反包涨停（分歧转一致）、12-15 涨停开盘炸板收 +6.2%（再分歧）、12-16 深水反包涨停；
  · 电科网安 sz002268：12-03~12-09 五连板（15.37→22.51），12-15 跌停（分歧），12-17 反包涨停。
两只票在 `push_sent_log` 里 0 行、`daily_recommendations` 里 0 行；`intraday_pool_daily` 里
二六三只在 12-15 14:40 进过一次、电科网安一次都没进。原因有两层：
  ① 60 秒主推送只扫「用户池∪海选池∪当日强势池(20 只)∪当日推荐」，龙头反包当天不在范围里；
  ② 就算在，`push._pass_filter` 的 `change >= 9.8%` 判"已涨停不推"，4.5~9.8% 又被
     `momentum_zone` 判"半山腰死亡区"——一只从分歧里反包上来的龙头在结构上不可能被推到。

本模块独立于 60 秒主推送（不改它的池子 / 闸门 / 评分 / 额度），只做一件事：
  交易日 09:31~14:57 每 30 秒，用实时行情盯住「近 10 日最高连板 ≥2」的龙头股，
  在它们**近 3 日出现过分歧（炸板 / 大跌≤-5% / 断板收阴或冲高回落）且昨日未封板**之后，
  今日出现以下任一确认即推送：
    · reseal   反包封板：现价 ≥ 涨停价−0.005（分歧转一致·打板确认，此时已封板买不到）
    · breakout 反包突破：涨幅 ≥ 5% 且 量比 ≥ 1.5 且 现价 ≥ 今开 且 距涨停 ≥ 1%
                （分歧转一致·半路确认，涨停前推送、还有买入空间）
              2026-12-23 去掉原「现价 ≥ 近 3 日最高价」门槛：深跌反包票近 3 日高点常高于今日
              涨停价（好当家 3.41>3.38、东信和平 20.20>18.98），导致半路永不触发、只剩封板才推，
              用户「一推送就涨停买不进」。同票当天只推一次（先到的触发类型为准）。
  同一只票当天只推一次（先到的触发类型为准），同票 `COOLDOWN_TRADE_DAYS` 个交易日内不重复推，
  每天最多 `DAILY_LIMIT` 只；一字板不推、盘中开板回封照推（分时标注开板次数/时长，≤5 分钟=快速回封）；
  同票同日与 60 秒主推送只推一条（谁先推谁占坑）；所有触发（含被额度/冷却/跨通道拦下的）
  都落 `leader_reseal_log` 供复盘。

边界（写清楚，别把它当万能）
----------------------------
  · 只认日线可验证的形态，不做分时封板质量（封单额无免费源）；
  · 不评分、不进智能推荐、不进模拟盘、不占 60 秒主推送额度；
  · 只做**沪深主板**（与 `universe.MAIN_BOARD_PREFIXES` 同口径：600/601/603/605/000/001/002/003）
    并剔除 ST/*ST/退；创业板（300/301）、科创（688/689）、北交所（8/4 开头）一律不纳入
    （2026-12-19 用户「我只要沪深主板剔除st就行了」「所有通道都是沪深主板去掉ST」）；
  · **一字板不推**（全天没离开涨停价：没有换手、也买不到）；但**盘中开过板又回封的照推**
    （T 字板/换手板——开板换手后回封正是弱转强），能拿到分时还会标注开板次数与开板时长，
    ≤`QUICK_RESEAL_MIN`（5）分钟回封的标「快速回封（换手弱转强）」（2026-12-19 用户要求）；
  · **跨通道同票同日只推一条**：本通道先推的票，60 秒主推送当天跳过；主推送当天已推过的票，
    本通道记 `pushed=0 / reason=pushed_other` 不再重复推；
  · 回放口径只在 `scripts/leader_reseal_selftest.py` 里核过（12-14/12-16 二六三、12-17 电科网安）。
"""
import asyncio
import sqlite3
import time
from datetime import datetime
from typing import Callable, Dict, List, Optional, Tuple

from app.config import (KLINE_HISTORY_DB_PATH, LEADER_RESEAL_BREAKOUT_MIN_GAIN,
                        LEADER_RESEAL_BREAKOUT_MIN_ROOM_PCT, LEADER_RESEAL_BREAKOUT_MIN_VOL_RATIO,
                        LEADER_RESEAL_COOLDOWN_TRADE_DAYS,
                        LEADER_RESEAL_DAILY_LIMIT, LEADER_RESEAL_DIVERGE_WINDOW,
                        LEADER_RESEAL_DROP_PCT, LEADER_RESEAL_END, LEADER_RESEAL_ENABLED,
                        LEADER_RESEAL_INTERVAL_SEC, LEADER_RESEAL_LOOKBACK_DAYS,
                        LEADER_RESEAL_MAX_CANDIDATES, LEADER_RESEAL_MIN_LIANBAN,
                        LEADER_RESEAL_START)
from db.database import get_db_conn
from services.data.trading_calendar import is_trading_day
from services.data.universe import MAIN_BOARD_PREFIXES, is_st_name
from services.support.quiet import swallow as _quiet_swallow

_DDL = '''CREATE TABLE IF NOT EXISTS leader_reseal_log (
    push_date     TEXT NOT NULL,
    symbol        TEXT NOT NULL,
    name          TEXT,
    trigger_type  TEXT NOT NULL,
    price         REAL,
    change_pct    REAL,
    volume_ratio  REAL,
    leader_height INTEGER,
    diverge_date  TEXT,
    diverge_kind  TEXT,
    diverge_chg   REAL,
    window_high   REAL,
    pushed        INTEGER NOT NULL DEFAULT 0,
    reason        TEXT,
    seal_kind     TEXT,
    created_at    TEXT,
    PRIMARY KEY (push_date, symbol)
)'''

# 开板后 ≤ 这么多分钟回封 = 快速回封（换手弱转强），只用于文案标注、不额外拦信号
QUICK_RESEAL_MIN = 5

# 候选缓存：一天只算一次（T-1 日K盘中不变），进程内存
_CACHE: Dict = {'day': '', 'cands': [], 'days': []}
# 最近一次扫描状态（只给日志/自测看）
_LAST: Dict = {'ts': 0.0, 'day': '', 'cands': 0, 'hits': 0, 'pushed': 0}


def _setting(key: str, default):
    """配置页能热改的就现读（与 momentum_zone._setting 同一模式）。"""
    try:
        from services.support import app_settings
        if key in [s['key'] for s in app_settings.SPEC]:
            return app_settings.value(key)
    except Exception:
        _quiet_swallow('services.pick.leader_reseal', '_setting')
    return default


def cfg() -> Dict:
    """当前生效口径（每次现读，配置页改完即生效）。"""
    return {
        'enabled': bool(_setting('leader_reseal_enabled', LEADER_RESEAL_ENABLED)),
        'start': str(LEADER_RESEAL_START),
        'end': str(LEADER_RESEAL_END),
        'interval_sec': int(LEADER_RESEAL_INTERVAL_SEC),
        'daily_limit': int(_setting('leader_reseal_daily_limit', LEADER_RESEAL_DAILY_LIMIT)),
        'cooldown_days': int(_setting('leader_reseal_cooldown_trade_days',
                                      LEADER_RESEAL_COOLDOWN_TRADE_DAYS)),
        'min_lianban': int(_setting('leader_reseal_min_lianban', LEADER_RESEAL_MIN_LIANBAN)),
        'lookback_days': int(LEADER_RESEAL_LOOKBACK_DAYS),
        'diverge_window': int(LEADER_RESEAL_DIVERGE_WINDOW),
        'drop_pct': float(LEADER_RESEAL_DROP_PCT),
        'breakout_min_gain': float(_setting('leader_reseal_breakout_min_gain',
                                            LEADER_RESEAL_BREAKOUT_MIN_GAIN)),
        'breakout_min_room_pct': float(LEADER_RESEAL_BREAKOUT_MIN_ROOM_PCT),
        'breakout_min_vr': float(_setting('leader_reseal_breakout_min_vol_ratio',
                                          LEADER_RESEAL_BREAKOUT_MIN_VOL_RATIO)),
        'max_candidates': int(LEADER_RESEAL_MAX_CANDIDATES),
    }


# ---------------- 纯函数：涨停价 / 代码范围 / 形态判定 ----------------

def limit_up_price(prev_close: float, pct: float = 10.0) -> float:
    """涨停价：昨收 ×(1+pct%)，四舍五入到分（与 intraday_dragon.limit_up_price 同一式）。"""
    return round(float(prev_close) * (1 + float(pct) / 100.0) + 1e-9, 2)


def pct_for(code: str) -> float:
    """本通道只做沪深主板，统一按 10% 涨停价算（ST 在候选阶段已剔除，创业板/科创/北交所不纳入）。"""
    return 10.0


def is_allowed_code(code: str) -> bool:
    """只做沪深主板（与 universe.MAIN_BOARD_PREFIXES 同一口径：600/601/603/605/000/001/002/003）。"""
    c = (code or '')[-6:]
    return len(c) == 6 and c.isdigit() and c.startswith(MAIN_BOARD_PREFIXES)


def prefixed(code: str) -> str:
    c = (code or '').strip().lower()
    if c.startswith(('sh', 'sz')) and len(c) == 8:
        return c
    if len(c) == 6 and c.isdigit():
        return ('sh' if c[0] == '6' else 'sz') + c
    return ''


def analyze_history(bars: List[Dict], code: str, c: Optional[Dict] = None) -> Dict:
    """用截至昨日（T-1）的日K判「是不是龙头 + 近 3 日有没有分歧 + 昨日是否已封板」。

    bars: 升序 [{date, open, high, low, close}]，最后一根 = T-1。
    返回 {'ok', 'reason', 'leader_height', 'divergences', 'window_high', 'window_low',
          'prev_close', 't1_chg'}；ok=False 时 reason ∈ bars_short / t1_sealed / not_leader /
    no_divergence，调用方据此打日志或自测断言。
    """
    c = c or cfg()
    out: Dict = {'ok': False, 'reason': '', 'leader_height': 0, 'divergences': [],
                 'window_high': 0.0, 'window_low': 0.0, 'prev_close': 0.0, 't1_chg': 0.0}
    if not bars or len(bars) < 3:
        out['reason'] = 'bars_short'
        return out
    pct = pct_for(code)
    n = len(bars)
    sealed = [False] * n
    touched = [False] * n
    chg = [0.0] * n
    run = [0] * n
    for i in range(1, n):
        pc = float(bars[i - 1].get('close') or 0)
        if pc <= 0:
            continue
        lim = limit_up_price(pc, pct)
        cl = float(bars[i].get('close') or 0)
        hi = float(bars[i].get('high') or 0)
        sealed[i] = cl >= lim - 0.005
        touched[i] = hi >= lim - 0.005
        chg[i] = (cl / pc - 1) * 100.0
        run[i] = (run[i - 1] + 1) if sealed[i] else 0

    look = max(1, int(c['lookback_days']))
    start = max(1, n - look)
    out['leader_height'] = max(run[start:n]) if n > start else 0
    out['prev_close'] = float(bars[-1].get('close') or 0)
    out['t1_chg'] = round(chg[-1], 2)

    if sealed[-1]:
        out['reason'] = 't1_sealed'      # 昨日已封板 = 一致加速，不是分歧转一致
        return out
    if out['leader_height'] < int(c['min_lianban']):
        out['reason'] = 'not_leader'
        return out

    win = max(1, int(c['diverge_window']))
    w0 = max(1, n - win)
    out['window_high'] = max(float(b.get('high') or 0) for b in bars[w0:])
    out['window_low'] = min(float(b.get('low') or 0) for b in bars[w0:])

    divs: List[Dict] = []
    for i in range(w0, n):
        if i < 1:
            continue
        pc = float(bars[i - 1].get('close') or 0)
        if pc <= 0:
            continue
        hi = float(bars[i].get('high') or 0)
        cl = float(bars[i].get('close') or 0)
        if touched[i] and not sealed[i]:
            kind = '炸板'
        elif chg[i] <= float(c['drop_pct']):
            kind = '大跌'
        elif (sealed[i - 1] and not sealed[i]
              and (chg[i] <= 0 or ((hi / pc - 1) * 100.0 >= 7.0 and chg[i] <= 3.0))):
            kind = '断板'
        else:
            continue
        divs.append({'date': bars[i].get('date', ''), 'kind': kind, 'chg': round(chg[i], 2),
                     'high': hi, 'low': float(bars[i].get('low') or 0)})
    if not divs:
        out['reason'] = 'no_divergence'
        return out
    out.update({'ok': True, 'reason': 'ok', 'divergences': divs})
    return out


def detect_trigger(cand: Dict, quote: Dict, c: Optional[Dict] = None) -> Optional[Dict]:
    """实时行情是否触发「分歧转一致」。cand 来自 analyze_history（ok=True），quote 是腾讯批量行情。

    reseal：现价 ≥ 涨停价−0.005（封板/回封）
    breakout：涨幅 ≥ 阈值(5%) 且 量比 ≥ 阈值(1.5) 且 现价 ≥ 今开（阳线）且 距涨停 ≥ 1%
              （2026-12-23 去掉原「站上近 N 日最高价」门槛，见模块 docstring）
    两者都要求 quote 的 tradeDate 是今天（盘前拿到的昨收快照由调用方先过滤）。
    """
    c = c or cfg()
    if not cand or not quote:
        return None
    try:
        price = float(quote.get('priceRaw') or quote.get('price') or 0)
        chg = float(quote.get('changePercent') or 0)
        vr = float(quote.get('volumeRatio') or 0)
        op = float(quote.get('openRaw') or quote.get('open') or 0)
        low = float(quote.get('lowRaw') or quote.get('low') or 0)
        pc = float(quote.get('prevCloseRaw') or quote.get('prevClose') or cand.get('prev_close') or 0)
    except (TypeError, ValueError):
        return None
    if price <= 0 or pc <= 0:
        return None
    code = cand.get('code') or cand.get('symbol') or ''
    lim = limit_up_price(pc, pct_for(code))
    base = {'symbol': cand.get('symbol'), 'code': (code or '')[-6:], 'name': cand.get('name'),
            'price': round(price, 3), 'change_pct': round(chg, 2), 'volume_ratio': round(vr, 2),
            'limit_price': lim, 'window_high': float(cand.get('window_high') or 0),
            'day_low': round(low, 3)}
    if price >= lim - 0.005:
        # 一字板：全天最低价都没离开涨停价（没有换手，也买不到）→ 不推；
        # 盘中开过板（low < 涨停价）又回封 = 换手回封/T 字板，照推（seal_kind=tboard）。
        if low > 0 and low >= lim - 0.005:
            return None
        base['trigger_type'] = 'reseal'
        base['seal_kind'] = 'tboard' if (op > 0 and op >= lim - 0.005) else 'reseal'
        base['opened_board'] = bool(low > 0 and low < lim - 0.005)
        return base
    # 半路确认（2026-12-23，用户「都涨停了才推，买不进去，能否涨停前就推」）：
    # 去掉「现价 ≥ 近 3 日最高价」这条硬门槛——深跌反包票的近 3 日高点（分歧前连板高点）
    # 常高于今日涨停价（实盘好当家 3.41>3.38、东信和平 20.20>18.98），导致半路永远不触发、
    # 只剩封板 reseal 才推。改为：涨幅 ≥ 半路阈值(5%) + 量比 ≥ 阈值(1.5) + 现价 ≥ 今开(阳线)
    # + 距涨停至少留 breakout_min_room_pct(1%) 空间（保证涨停前能买进、不推贴板/封板）。
    # 走到这里时 price < lim - 0.005（未封板）已由上面的 reseal 分支保证。
    room = lim * (1 - float(c['breakout_min_room_pct']) / 100.0)
    if (chg >= float(c['breakout_min_gain']) and vr >= float(c['breakout_min_vr'])
            and price <= room
            and (op <= 0 or price >= op)):
        base['trigger_type'] = 'breakout'
        base['seal_kind'] = ''
        base['room_to_limit_pct'] = round((lim - price) / price * 100.0, 2)
        return base
    return None


def _tmin(t: str) -> int:
    """HHMM → 交易分钟数（09:30 起算，扣掉 11:30~13:00 午休）。"""
    try:
        h, m = int(str(t)[:2]), int(str(t)[2:4])
    except (TypeError, ValueError):
        return 0
    v = h * 60 + m
    return v - 90 if v >= 13 * 60 else v


def minute_profile(bars: List[Dict], lim: float) -> Dict:
    """当日分时 → 首次封板 / 开板次数 / 最后一段开板时长 / 是否 ≤5 分钟快速回封。

    bars 来自 `intraday_dragon.fetch_minute_today`（`t=HHMM`、`price`），纯函数便于自测。
    返回 {} 表示无法判定（无数据或从未摸到涨停价）。开板回封（reopen_count≥1）即换手回封；
    最后一次开板到回封 ≤ QUICK_RESEAL_MIN 分钟时 quick_reseal=True。
    """
    if not bars or lim <= 0:
        return {}
    flags = [float(b.get('price') or 0) < lim - 0.005 for b in bars]
    first = next((i for i, b in enumerate(flags) if not b), None)
    if first is None:
        return {}
    opens: List[Tuple[int, Optional[int]]] = []
    i = first + 1
    while i < len(flags):
        if flags[i]:
            j = i
            while j < len(flags) and flags[j]:
                j += 1
            opens.append((i, j if j < len(flags) else None))
            i = j
        else:
            i += 1
    out: Dict = {'first_seal': str(bars[first].get('t') or ''), 'reopen_count': len(opens)}
    if opens:
        s, e = opens[-1]
        out['open_start'] = str(bars[s].get('t') or '')
        if e is not None:
            out['reseal_time'] = str(bars[e].get('t') or '')
            mins = max(0, _tmin(bars[e].get('t')) - _tmin(bars[s].get('t')))
            out['open_minutes'] = mins
            out['quick_reseal'] = mins <= QUICK_RESEAL_MIN
    return out


def _fetch_minute_profile(symbol: str, lim: float, day: Optional[str] = None) -> Dict:
    """抓单只当日分时算 minute_profile（仅实盘路径调用；失败返回 {}，不影响主判定）。"""
    try:
        from services.pick.intraday_dragon import fetch_minute_today
        date, bars = fetch_minute_today(symbol, 10.0)
    except Exception:
        return {}
    if not bars:
        return {}
    if day and date and date != day.replace('-', ''):
        return {}
    return minute_profile(bars, lim)


# ---------------- 读历史日K（只读） ----------------

def _read_history(today: str, need_days: int) -> Dict:
    """读 history_kline.db（mode=ro）：截至 today 之前 need_days 个交易日的日K + 名称。"""
    conn = sqlite3.connect(f'file:{KLINE_HISTORY_DB_PATH}?mode=ro', uri=True, timeout=15)
    try:
        dates = [r[0] for r in conn.execute(
            'SELECT DISTINCT date FROM stock_daily WHERE date < ? ORDER BY date DESC LIMIT ?',
            (today, int(need_days))).fetchall()]
        if not dates:
            return {'by_symbol': {}, 'names': {}, 'dates': []}
        dates = sorted(dates)
        rows = conn.execute(
            'SELECT symbol, date, open, high, low, close FROM stock_daily '
            'WHERE date >= ? AND date < ? ORDER BY symbol, date', (dates[0], today)).fetchall()
        try:
            names = dict(conn.execute('SELECT symbol, name FROM stock_basic').fetchall())
        except Exception:
            names = {}
            _quiet_swallow('services.pick.leader_reseal', '_read_history.names')
    finally:
        conn.close()
    by: Dict[str, List[Dict]] = {}
    for sym, d, o, h, l, cl in rows:
        by.setdefault(sym, []).append({'date': d, 'open': o, 'high': h, 'low': l, 'close': cl})
    return {'by_symbol': by, 'names': names, 'dates': dates}


def build_candidates(today: str, c: Optional[Dict] = None) -> Tuple[List[Dict], List[str]]:
    """扫全市场近 N 日最高连板 ≥ 门槛的龙头，再筛「昨日未封板 + 近 3 日有分歧」。"""
    c = c or cfg()
    need = max(int(c['lookback_days']), int(c['diverge_window'])) + 2
    h = _read_history(today, need)
    by, names, dates = h['by_symbol'], h['names'], h['dates']
    out: List[Dict] = []
    for sym, bars in by.items():
        code = (sym or '')[-6:]
        if not is_allowed_code(code):
            continue
        name = names.get(sym) or names.get(code) or ''
        if is_st_name(name):
            continue
        res = analyze_history(bars, code, c)
        if not res['ok']:
            continue
        out.append({'symbol': prefixed(code), 'code': code, 'name': name, **res})
    out.sort(key=lambda x: (-x['leader_height'], x['symbol']))
    days = list(dates) + [today]
    return out[:int(c['max_candidates'])], days


def _trade_gap(days: List[str], d1: str, d2: str) -> int:
    """d1 → d2 相隔几个交易日（days 升序且含两端）；缺日期时退化为日历日差。"""
    if days and d1 in days and d2 in days:
        return days.index(d2) - days.index(d1)
    try:
        return abs((datetime.strptime(d2, '%Y-%m-%d') - datetime.strptime(d1, '%Y-%m-%d')).days)
    except (TypeError, ValueError):
        return 999


# ---------------- 落库 / 推送 ----------------

def _ensure_table(conn) -> None:
    conn.execute(_DDL)
    # 老库补列（2026-12-19 加 seal_kind：reseal / tboard）
    cols = {r[1] for r in conn.execute('PRAGMA table_info(leader_reseal_log)').fetchall()}
    if 'seal_kind' not in cols:
        conn.execute('ALTER TABLE leader_reseal_log ADD COLUMN seal_kind TEXT')


def _fmt_markdown(hits: List[Dict], now: Optional[datetime] = None,
                  c: Optional[Dict] = None) -> str:
    """推送文案（markdown）。数字全部来自触发那一刻的行情/日K，不编数。"""
    c = c or cfg()
    now = now or datetime.now()
    lines = [f'**🐉 龙头分歧转一致 {now:%H:%M:%S}**', '']
    for i, h in enumerate(hits, 1):
        d = h.get('divergence') or {}
        mp = h.get('minute') or {}
        reopened = bool(mp.get('reopen_count')) or h.get('seal_kind') == 'tboard'
        if h['trigger_type'] == 'reseal':
            kind = '开板回封（换手板·打板确认）' if reopened else '反包封板（打板确认）'
        else:
            kind = '反包突破（半路确认）'
        stop = round(float(h['price']) * 0.97, 2)
        lines.append(f"{i}. **{h.get('name', '')}**（{h.get('code', '')}）· {kind}")
        lines.append(f"   💰 现价 {float(h['price']):.2f}｜涨幅 {float(h['change_pct']):+.2f}%｜"
                     f"量比 {float(h['volume_ratio']):.2f}｜涨停价 {float(h['limit_price']):.2f}")
        lines.append(f"   🐲 龙头高度：近 {c['lookback_days']} 日最高 {int(h.get('leader_height') or 0)} 连板")
        lines.append(f"   ⚡ 分歧日：{d.get('date', '—')} {d.get('kind', '—')} "
                     f"{float(d.get('chg') or 0):+.2f}%")
        if h['trigger_type'] == 'breakout':
            room_pct = float(h.get('room_to_limit_pct') or 0)
            lines.append(f"   📈 半路提醒：距涨停还有 {room_pct:.2f}%（尚未封板，仍有买入空间；"
                         f"反包前高 {float(h.get('window_high') or 0):.2f}）")
        else:
            lines.append(f"   📈 反包前高：{float(h.get('window_high') or 0):.2f}（封板价已越过）")
        if reopened:
            if mp.get('reseal_time'):
                _om = mp.get('open_minutes')
                _dur = f'开板 {_om} 分钟' if _om is not None else '刚回封'
                _tag = '｜≤5 分钟快速回封（换手弱转强）' if mp.get('quick_reseal') else ''
                lines.append(f"   🔄 分时：{mp.get('first_seal', '—')} 首封 → 开板 "
                             f"{int(mp.get('reopen_count') or 0)} 次 → {mp['reseal_time']} 回封"
                             f"（{_dur}{_tag}）")
            elif mp.get('reopen_count'):
                lines.append(f"   🔄 分时：{mp.get('first_seal', '—')} 首封 → 开板 "
                             f"{int(mp.get('reopen_count') or 0)} 次，当前在涨停价（换手回封）")
            else:
                lines.append("   🔄 盘口：盘中开过板后回封（换手板）")
        lines.append(f"   🛡 止损参考 {stop:.2f}（触发价 −3%，破位无条件走）｜"
                     f"建议轻仓试错（≤总仓 10%），不重仓")
    lines.append('')
    lines.append('⚠️ 分歧转一致属高波动龙头打法，炸板/次日大幅低开风险大；规则触发提示，不构成投资建议')
    return '\n'.join(lines)


def _default_push() -> Callable[[str], bool]:
    from services.support.push import push_wecom_markdown
    return push_wecom_markdown


async def _fetch_quotes(symbols: List[str]) -> List[Dict]:
    """腾讯批量行情（复用当日强势池同一个实现：100 只/批并发，单批失败只丢该批）。"""
    from services.pick.intraday_pool import _fetch_quotes as _iq
    return await _iq(symbols)


def _candidates_for(day: str, c: Dict) -> Tuple[List[Dict], List[str]]:
    if _CACHE['day'] != day:
        cands, days = build_candidates(day, c)
        _CACHE.update({'day': day, 'cands': cands, 'days': days})
    return _CACHE['cands'], _CACHE['days']


async def run_scan(now: Optional[datetime] = None, force: bool = False,
                   quotes: Optional[List[Dict]] = None,
                   push_fn: Optional[Callable[[str], bool]] = None) -> Dict:
    """扫一轮：读龙头候选 → 批量行情 → 判触发 → 去重/额度/冷却 → 推送并落库。

    返回 dict 只给日志/自测看；异常由调用方（scheduler 主循环）兜底。
    """
    now = now or datetime.now()
    c = cfg()
    day = now.strftime('%Y-%m-%d')
    if not c['enabled'] and not force:
        return {'ok': False, 'reason': 'disabled'}
    if not force:
        if not is_trading_day(day):
            return {'ok': False, 'reason': 'non_trading_day'}
        hm = now.strftime('%H:%M')
        if not (c['start'] <= hm <= c['end']):
            return {'ok': False, 'reason': 'outside_window'}
        if _LAST['ts'] and time.time() - _LAST['ts'] < int(c['interval_sec']):
            return {'ok': False, 'reason': 'throttled'}

    cands, days = _candidates_for(day, c)
    if not cands:
        _LAST.update({'ts': time.time(), 'day': day, 'cands': 0, 'hits': 0, 'pushed': 0})
        print(f'[龙头反包 {now:%H:%M:%S}] 无候选（近{c["lookback_days"]}日最高连板≥'
              f'{c["min_lianban"]} 且 近{c["diverge_window"]}日有分歧且昨日未封板）')
        return {'ok': True, 'day': day, 'candidates': 0, 'hits': [], 'pushed': 0}

    qs = quotes if quotes is not None else await _fetch_quotes([x['symbol'] for x in cands])
    qmap: Dict[str, Dict] = {}
    for q in (qs or []):
        s = (q.get('symbol') or '').lower()
        if s:
            qmap[s] = q

    hits: List[Dict] = []
    for cand in cands:
        q = qmap.get(cand['symbol'])
        if not q:
            continue
        td = q.get('tradeDate')
        if td and td != day:
            continue          # 盘前/停牌拿到的是旧交易日快照，不能当今日行情
        trg = detect_trigger(cand, q, c)
        if not trg:
            continue
        trg.update({'leader_height': cand['leader_height'],
                    'divergence': cand['divergences'][-1],
                    'window_high': cand['window_high']})
        hits.append(trg)
    hits.sort(key=lambda h: (0 if h['trigger_type'] == 'reseal' else 1, -h['leader_height']))
    # 实盘路径给封板命中补当日分时画像（首封/开板次数/回封时长）；自测注入 quotes 时不联网
    if quotes is None:
        for h in hits:
            if h['trigger_type'] != 'reseal':
                continue
            prof = _fetch_minute_profile(h['symbol'], h['limit_price'], day)
            if prof:
                h['minute'] = prof
                if prof.get('reopen_count'):
                    h['seal_kind'] = 'tboard'

    pushed = 0
    if hits:
        conn = get_db_conn()
        try:
            _ensure_table(conn)
            today_pushed = conn.execute(
                'SELECT COUNT(1) FROM leader_reseal_log WHERE push_date=? AND pushed=1',
                (day,)).fetchone()[0]
            left = max(0, int(c['daily_limit']) - today_pushed)
            to_push: List[Dict] = []
            blocked: List[Dict] = []
            for h in hits:
                row = conn.execute(
                    'SELECT pushed, reason FROM leader_reseal_log WHERE push_date=? AND symbol=?',
                    (day, h['symbol'])).fetchone()
                if row and (row[0] == 1 or row[1] != 'send_failed'):
                    continue      # 今天已推过，或已按额度/冷却记过
                reason = ''
                if row is None:
                    # 跨通道去重：主推送今天已经推过这只票 → 不再重复推
                    other = None
                    try:
                        other = conn.execute(
                            'SELECT 1 FROM push_sent_log WHERE push_date=? AND symbol=? LIMIT 1',
                            (day, h['symbol'])).fetchone()
                    except sqlite3.Error:
                        other = None
                    if other:
                        reason = 'pushed_other'
                    elif left <= 0:
                        reason = 'quota'
                    else:
                        last = conn.execute(
                            'SELECT MAX(push_date) FROM leader_reseal_log '
                            'WHERE symbol=? AND pushed=1 AND push_date<?',
                            (h['symbol'], day)).fetchone()[0]
                        if last and _trade_gap(days, last, day) < int(c['cooldown_days']):
                            reason = 'cooldown'
                if reason:
                    h['reason'] = reason
                    blocked.append(h)
                    continue
                to_push.append(h)
                left -= 1
            now_s = now.strftime('%Y-%m-%d %H:%M:%S')
            for h in blocked:
                d = h.get('divergence') or {}
                conn.execute(
                    'INSERT OR REPLACE INTO leader_reseal_log'
                    '(push_date,symbol,name,trigger_type,price,change_pct,volume_ratio,'
                    ' leader_height,diverge_date,diverge_kind,diverge_chg,window_high,'
                    ' pushed,reason,seal_kind,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (day, h['symbol'], h.get('name'), h['trigger_type'], h.get('price'),
                     h.get('change_pct'), h.get('volume_ratio'), h.get('leader_height'),
                     d.get('date'), d.get('kind'), d.get('chg'), h.get('window_high'),
                     0, h['reason'], h.get('seal_kind') or '', now_s))
            if to_push:
                content = _fmt_markdown(to_push, now, c)
                fn = push_fn or _default_push()
                try:
                    ok = bool(fn(content))
                except Exception as e:
                    ok = False
                    print(f'[龙头反包 {now:%H:%M:%S}] 推送发送异常: {type(e).__name__}: {e}')
                for h in to_push:
                    d = h.get('divergence') or {}
                    reason = 'pushed' if ok else 'send_failed'
                    if ok:
                        pushed += 1
                    conn.execute(
                        'INSERT OR REPLACE INTO leader_reseal_log'
                        '(push_date,symbol,name,trigger_type,price,change_pct,volume_ratio,'
                        ' leader_height,diverge_date,diverge_kind,diverge_chg,window_high,'
                        ' pushed,reason,seal_kind,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                        (day, h['symbol'], h.get('name'), h['trigger_type'], h.get('price'),
                         h.get('change_pct'), h.get('volume_ratio'), h.get('leader_height'),
                         d.get('date'), d.get('kind'), d.get('chg'), h.get('window_high'),
                         1 if ok else 0, reason, h.get('seal_kind') or '', now_s))
                conn.commit()
                if ok:
                    print(f'[龙头反包 {now:%H:%M:%S}] 已推送 {len(to_push)} 只: '
                          + '、'.join(f"{h.get('name')}（{h['trigger_type']} {h['change_pct']:+.2f}%）"
                                      for h in to_push))
                else:
                    print(f'[龙头反包 {now:%H:%M:%S}] 触发 {len(to_push)} 只但推送未发出'
                          f'（下一轮重试）: ' + '、'.join(str(h.get('name')) for h in to_push))
            else:
                conn.commit()
            if blocked:
                print(f'[龙头反包 {now:%H:%M:%S}] 触发但未推: '
                      + '、'.join(f"{h.get('name')}({h['reason']})" for h in blocked))
        finally:
            conn.close()

    _LAST.update({'ts': time.time(), 'day': day, 'cands': len(cands),
                  'hits': len(hits), 'pushed': pushed})
    return {'ok': True, 'day': day, 'candidates': len(cands),
            'hits': [{'symbol': h['symbol'], 'name': h.get('name'),
                      'trigger_type': h['trigger_type'], 'reason': h.get('reason', 'pushed')}
                     for h in hits],
            'pushed': pushed}


def status() -> Dict:
    """给日志/接口用的轻量状态。"""
    c = cfg()
    return {'enabled': c['enabled'], 'candidates': len(_CACHE['cands']) if _CACHE['day'] else 0,
            'last_ts': _LAST['ts'], 'last_day': _LAST['day'], 'last_hits': _LAST['hits'],
            'last_pushed': _LAST['pushed'], 'start': c['start'], 'end': c['end'],
            'interval_sec': c['interval_sec'], 'daily_limit': c['daily_limit']}

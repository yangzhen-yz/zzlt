"""candidate_pool.py - 盘前全市场海选候选池（2026-10-15）

为什么要有它
------------
改造前推荐池 = 东财**人气榜 444 只** + 固定底仓 28 只。人气榜是"散户此刻在搜什么"，
是滞后指标：一只票要先被散户搜到，才可能被系统看到。实测后果——

  九阳股份 002242：20 日 +103%、现价距历史高 -3.8%，
      不在热搜榜、不在趋势扫描、不在候选池 → 系统从头到尾没看过一眼。
  澳弘电子 605058：10-09 就被打分 72（当日第 3）、10-13 又 76（第 4），
      却因 Top3"概念分散"用一个只覆盖 55 只票的标签表去重而被挤掉，
      直到 10-15 涨停当天才成为推荐 —— 比它该被发现的时间晚了整整一个月。

本模块把入口从"热搜"换成"结构"：用本地日 K 库（**选股范围内 2462 只**：沪深主板 +
非ST/退 + 总市值≥35亿，盘后已同步）做一次向量化
海选，标准是欧奈尔趋势模板的 A 股短线版 —— 收盘 > MA20 > MA60、收盘距 60 日高点
8% 以内、当日上涨且量能不缩、20 日涨幅排进**当天选股范围**前 20%。

两个月的历史回放（2026-06-01 起）：每天选出 172 只（79~318），
九阳在 **2026-09-11** 命中（其后 +81.6%），澳弘在 **2026-09-14** 命中（其后 +74.9%）。

硬约束
------
  1. 只用本地库，不打任何外部接口 —— 盘前 9:00 是网络最脆的时间窗，不能把候选池
     挂在东方财富或腾讯上；
  2. **数据不新就不出池**：本地库最新交易日必须是"今天之前最近的交易日"，
     否则宁可用老的热搜池并大声告警。2026-10-14 那次 18:15 同步静默失败，
     如果当时有这条检查，前一晚就会被发现，而不是两周后查胜率才发现少一天；
  3. 只产出"进入评分的名单"，不改任何因子权重、不改 Top3 规则 —— 它是入口，不是判断。
"""
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

from app.config import (CANDIDATE_POOL_ENABLED, CANDIDATE_POOL_MAX, CANDIDATE_POOL_MIN_BARS,
                        CANDIDATE_POOL_RPS_TOP, CANDIDATE_POOL_NEAR_HIGH,
                        KLINE_HISTORY_DB_PATH, UNIVERSE_MAIN_BOARD_ONLY, KLINE_POOL_MIN_COVERAGE)
from db.database import get_db_conn
from services.data.trading_calendar import is_trading_day

_DDL = '''CREATE TABLE IF NOT EXISTS daily_candidate_pool (
    pool_date TEXT NOT NULL,
    symbol    TEXT NOT NULL,
    source    TEXT NOT NULL,
    r20       REAL,
    rank_pct  REAL,
    created_at TEXT,
    PRIMARY KEY (pool_date, symbol)
)'''

# ========== 降级可观测（2026-12-25） ==========
#
# 原来"无 pandas -> 退回热搜池"只 print 一行：不看日志就完全不知道入口已经换了口径。
# 而入口换口径 = 推荐范围从"全市场海选"缩回"人气榜"，能力悄悄少了大半 ——
# 与 2026-10-15"因子权重学习崩 40 天"同型事故：看起来一切正常，其实是能力少了。
#
# 现在把每一次结局记成可读状态，"正常->降级"的翻转那一刻推一次告警
#（限频通道每日上限 2 次，与写锁/自愈等真故障告警共用配额，不会刷屏）。
#
# 两份状态分开记，因为它们回答的是两个不同的问题：
#   * _RUN_STATE  = 海选**算**出来没有（build_pool 的结局）
#   * _LOAD_STATE = 消费方**实际拿到**的池子有多旧（load_pool 的结局）
# 池子过期/缺失也算降级，但**不告警**：周末与节假日会白烧掉每日配额。
_LOCK = threading.Lock()

_RUN_STATE: Dict[str, object] = {
    'ts': 0.0, 'ok': False, 'degraded': False, 'reason': '', 'detail': '',
    'poolDate': '', 'poolSize': 0, 'fallback': '', 'degradedSince': 0.0,
    'alerted': False, 'alertedAt': 0.0, 'runs': 0, 'degradeCount': 0,
}

_LOAD_STATE: Dict[str, object] = {
    'ts': 0.0, 'ok': False, 'degraded': False, 'reason': '', 'detail': '',
    'poolDate': '', 'poolSize': 0, 'ageDays': None, 'fallback': '', 'runs': 0,
}

# 原因 -> 人能直接照着做的下一步
_REASON_HINT = {
    'disabled': '候选池开关关闭（配置项 CANDIDATE_POOL_ENABLED），这是配置不是故障',
    'pandas_missing': '未安装 pandas：pip install -r server/requirements.txt',
    'kline_stale': '本地日K不够新：python server/scripts/backfill_kline.py --mode sync',
    'empty_kline': '本地日K区间内没有数据：同上重跑同步',
    'scope_empty': '选票范围过滤后一只不剩：检查股票范围配置与名录',
    'pool_missing': '库里没有海选池记录：等 09:00 盘前海选跑一次',
    'pool_bad_date': '池日期无法解析：查 daily_candidate_pool.pool_date',
    'pool_expired': '最近一次海选超过 5 天，视为过期不用：等 09:00 盘前海选补上',
    'exception': '海选执行异常：看日志里 [候选池] 那行',
}


def _import_pandas():
    """取 pandas。拿不到就返回 (None, 错误串) —— 调用方据此记账并降级，不静默。"""
    try:
        import pandas as pd
        return pd, ''
    except Exception as e:
        return None, '%s: %s' % (type(e).__name__, e)


def _alert_degrade(reason: str, detail: str, fallback: str) -> None:
    """降级告警：走共享限频通道（每日上限 2 次）。推不出去也不影响海选本身。"""
    hint = _REASON_HINT.get(reason, '')
    text = ('[候选池降级] 入口口径退回%s，原因：%s（%s）。%s。'
            '今日推荐范围会从"全市场海选"缩回"人气榜"，胜率统计口径也随之变化。'
            % (fallback or '热搜池', reason, detail or '无详情', hint))
    pushed = False
    try:
        from services.ops.alert_throttle import push_non_stock_alert
        pushed = bool(push_non_stock_alert(text, source='candidate_pool_degrade'))
    except Exception as e:
        print('[候选池] 降级告警推送失败（忽略）: %s: %s' % (type(e).__name__, e))
    with _LOCK:
        _RUN_STATE['alerted'] = pushed
        _RUN_STATE['alertedAt'] = time.time()
    if not pushed:
        print('[候选池] 降级告警本次未推送成功（限频配额已满或通道失败），'
              '状态仍可在 /api/candidate-pool/status 查到')


def _record_run(reason: str, degraded: bool, detail: str = '', pool_date: str = '',
                pool_size: int = 0, fallback: str = '', alert: bool = True) -> None:
    """记一次 build_pool 的结局；"正常->降级"翻转时推一次告警。"""
    now = time.time()
    first_degrade = False
    with _LOCK:
        prev = bool(_RUN_STATE.get('degraded'))
        st = _RUN_STATE
        st['ts'] = now
        st['runs'] = int(st.get('runs') or 0) + 1
        st['ok'] = (reason == 'ok')
        st['degraded'] = bool(degraded)
        st['reason'] = reason
        st['detail'] = (detail or '')[:300]
        st['poolDate'] = pool_date
        st['poolSize'] = pool_size
        st['fallback'] = fallback
        if degraded:
            if not prev:
                st['degradedSince'] = now
                st['degradeCount'] = int(st.get('degradeCount') or 0) + 1
                st['alerted'] = False
            first_degrade = (not prev)
        else:
            st['degradedSince'] = 0.0
    if first_degrade and alert:
        _alert_degrade(reason, detail, fallback)


def _record_load(reason: str, degraded: bool, detail: str = '', pool_date: str = '',
                 pool_size: int = 0, age_days=None, fallback: str = '') -> None:
    """记一次 load_pool 的结局（消费方实际拿到什么）。**不告警**。"""
    now = time.time()
    with _LOCK:
        st = _LOAD_STATE
        st['ts'] = now
        st['runs'] = int(st.get('runs') or 0) + 1
        st['ok'] = (reason == 'ok')
        st['degraded'] = bool(degraded)
        st['reason'] = reason
        st['detail'] = (detail or '')[:300]
        st['poolDate'] = pool_date
        st['poolSize'] = pool_size
        st['ageDays'] = age_days
        st['fallback'] = fallback


def last_run_info() -> Dict:
    """候选池的最近状态（只读快照）：接口与自测都读它。"""
    with _LOCK:
        build = dict(_RUN_STATE)
        load = dict(_LOAD_STATE)
    for st in (build, load):
        ts = float(st.get('ts') or 0)
        st['tsText'] = (datetime.fromtimestamp(ts).strftime('%Y-%m-%d %H:%M:%S')
                        if ts else '')
        st['reasonText'] = _REASON_HINT.get(st.get('reason') or '', '')
    degraded = bool(build.get('degraded')) or bool(load.get('degraded'))
    reason = (build.get('reason') if build.get('degraded')
              else (load.get('reason') if load.get('degraded') else build.get('reason')))
    return {
        'degraded': degraded,
        'reason': reason or '',
        'reasonText': _REASON_HINT.get(reason or '', ''),
        'since': build.get('degradedSince') or 0.0,
        'build': build,
        'load': load,
    }



def _set(key: str, cfg_name: str, default: float) -> float:
    """配置项现读：覆盖表(app_settings) 优先，读不到退回 app/config.py 的默认值。

    2026-10-17：这些门槛以前是导入时绑定的常量，界面改了不生效；
    复盘子页"口径与开关"要能当场改当场见效，所以取用时才读。
    """
    try:
        from services.support import app_settings
        v = app_settings.value(key)
        return v if v is not None else default
    except Exception:
        import app.config as _cfg
        return float(getattr(_cfg, cfg_name, default))


def min_coverage() -> float:
    return float(_set('kline_pool_min_coverage', 'KLINE_POOL_MIN_COVERAGE', 0.9)) / 100.0


def pool_max() -> int:
    return int(_set('candidate_pool_max', 'CANDIDATE_POOL_MAX', 250))


def rps_top_pct() -> float:
    return float(_set('candidate_rps_top_pct', 'CANDIDATE_POOL_RPS_TOP', 80))


def near_high_ratio() -> float:
    return float(_set('candidate_near_high_pct', 'CANDIDATE_POOL_NEAR_HIGH', 0.92)) / 100.0


def condition_masks(frame) -> Dict[str, object]:
    """海选四条门槛的逐条布尔掩码（2026-11-06 从 build_pool 里抽出来）。

    抽出来只有一个目的：**让影子层与线上筛选共用同一份表达式**。影子
    （`candidate_pool_shadow.record_day`）要按"被哪一条挡掉"归因，如果它自己再抄一遍条件，
    哪天这里改了阈值或加了条件，影子就会静默失真。自测里有一条逐元素等价断言守着它。
    掩码全部作用在含 close/ma20/ma60/hi60/v5/chg/rank_pct 的当天切片上。
    """
    return {
        'ma': (frame.close > frame.ma20) & (frame.ma20 > frame.ma60),
        'near': frame.close >= near_high_ratio() * frame.hi60,
        'chg': frame.chg > 0,
        'vol': frame.volume >= frame.v5,
        'rank': frame.rank_pct >= rps_top_pct(),
    }


def all_pass(masks: Dict[str, object]):
    """四条同时满足（与改造前的表达式逐元素等价，顺序无关）。"""
    keep = None
    for m in masks.values():
        keep = m if keep is None else (keep & m)
    return keep if keep is not None else None


def _prefixed(code: str) -> str:
    """本地日K库用裸 6 位码，推荐链路用 sh/sz 前缀码。北交所一律排除
    （下游 `^(sh|sz)\\d{6}$` 的正则本来也不认 bj）。"""
    if code.startswith('6'):
        return 'sh' + code
    if code.startswith(('0', '3')):
        return 'sz' + code
    return ''


def _latest_bar_date() -> str:
    conn = sqlite3.connect(KLINE_HISTORY_DB_PATH, timeout=30)
    try:
        return (conn.execute('SELECT MAX(date) FROM stock_daily').fetchone() or [''])[0] or ''
    finally:
        conn.close()


def _expected_trade_date(now: Optional[datetime] = None) -> str:
    """盘前海选应该用的数据日期 = 今天之前最近的交易日（盘前就是昨天）"""
    now = now or datetime.now()
    d = now.date()
    if now.hour < 15:      # 盘前/盘中：今天这根日线还没收
        d -= timedelta(days=1)
    for _ in range(12):
        try:
            if is_trading_day(d):
                return d.isoformat()
        except Exception:
            return d.isoformat()
        d -= timedelta(days=1)
    return ''


def _coverage_of(date_str: str) -> Tuple[int, int, float]:
    """某交易日的覆盖情况 → (当天有K线的可选股数, 选股范围总数, 比值)。

    分母是**选股范围**（主板 + 非ST/退 + 总市值≥下限），不是整库 5222。
    2026-10-16 用户原话："目前我不是增加了限制默认所有的选股条件：沪深主板、非ST和*ST、市值大于35亿"。
    用整库当分母有两个坏处：① 5222 里混着他永远买不了的创业板/科创/北证/ST，
    同一个"755 只"在两套分母下分别是 14% 和 31%，看日志的人判断不出严重程度；
    ② 同步清单收窄之后，整库分母只会让覆盖度永远上不了 90%，把正常状态报成故障。
    实测 2026-10-16：整库 5222 → 主板非ST 3051 → 市值≥35亿 **2462**，
    而 10-14/10-15 这两个完整交易日在 2462 口径下正好 100%（说明分母选得干净、没有退市股拖尾）。
    """
    try:
        conn = sqlite3.connect(KLINE_HISTORY_DB_PATH, timeout=30)
        try:
            day = {r[0] for r in conn.execute(
                'SELECT DISTINCT symbol FROM stock_daily WHERE date=?', (date_str,)).fetchall()}
        finally:
            conn.close()
        from services.data import universe
        denom = set(universe.eligible_symbols())
        if not denom:
            return 0, 0, 0.0
        covered = len(day & denom)
        return covered, len(denom), covered / len(denom)
    except Exception:
        return 0, 0, 0.0


def pool_is_fresh() -> Dict:
    """本地日K是否新到能出池。返回 {'ok','latest','expected','coverage','covered','universe'}。

    2026-10-16 补上覆盖度这一条：只看 `MAX(date)` 会被**半截的一天**骗过去 ——
    盘后增量同步是逐只写入的（今晚 18:15 那次跑到一半时 10-16 在选股范围里只有 1109/2462 只），
    这时 `MAX(date)` 已经等于今天，`ok=True`，明早 9:00 就会拿"只有半天的市场"当全市场海选，
    池子会静默变薄（今天 59 只 vs 昨天 87 只这种差异，一半是范围收窄、一半可能就是这个）。
    覆盖度不够就当作数据不新：宁可用老的热搜池并大声告警，也不要悄悄用半截数据。
    """
    latest = _latest_bar_date()
    expected = _expected_trade_date()
    covered, universe_n, cov = _coverage_of(latest) if latest else (0, 0, 0.0)
    ok = bool(latest) and bool(expected) and latest >= expected and cov >= min_coverage()
    return {'ok': ok, 'latest': latest, 'expected': expected, 'coverage': round(cov, 3),
            'covered': covered, 'universe': universe_n}


def build_pool(now: Optional[datetime] = None, persist: bool = True) -> List[Dict]:
    """向量化海选全市场，产出当日候选池。失败/数据不新返回 []（调用方退回热搜池）。

    2026-12-25：返回空池不再等于"静默换口径"。每跑一次都记下结局
    （正常 / 退化了 / 为什么退化），退化的那一刻推一次告警 ——
    详见本文件「降级可观测」一节与 last_run_info()。
    """
    if not CANDIDATE_POOL_ENABLED:
        _record_run('disabled', False, '候选池开关关闭（配置项 CANDIDATE_POOL_ENABLED）',
                    alert=False)
        return []
    # pandas 先查：没有它，数据再新也算不出池子。先查它能把"最可执行的原因"报出来
    #（装一个包就能修），而不是先撞上"日K不新"这种更泛的原因。
    pd, pd_err = _import_pandas()
    if pd is None:
        _record_run('pandas_missing', True, pd_err, fallback='热搜池')
        print('[候选池] 无 pandas，跳过海选（退回热搜池）：%s' % pd_err)
        return []
    fresh = pool_is_fresh()
    if not fresh['ok']:
        _why = (f"最新 {fresh['latest'] or '空'} 落后于应有交易日 {fresh['expected']}"
                if not (fresh['latest'] and fresh['expected'] and fresh['latest'] >= fresh['expected'])
                else f"最新 {fresh['latest']} 在选股范围里只覆盖 "
                     f"{fresh['covered']}/{fresh['universe']} 只 = {fresh['coverage']*100:.1f}% "
                     f"（< {min_coverage()*100:.0f}%，同步像跑到一半）")
        _record_run('kline_stale', True, _why, fallback='热搜池')
        print(f'[候选池] [警告] 本地日K不可用：{_why}，本次不出池（退回热搜池）。'
              f'请先补同步：python scripts/backfill_kline.py --mode sync')
        return []

    try:
        conn = sqlite3.connect(KLINE_HISTORY_DB_PATH, timeout=60)
        # 60 日高点 + MA60 + 20 日涨幅 + 5 日均量 → 至少需要 80 根；多取一些保证窗口完整
        since = (datetime.now() - timedelta(days=200)).strftime('%Y-%m-%d')
        df = pd.read_sql(
            'SELECT symbol, date, high, close, volume FROM stock_daily WHERE date >= ?',
            conn, params=(since,))
        conn.close()
        if df.empty:
            _record_run('empty_kline', True, '本地库区间内无数据（since=%s）' % since,
                        fallback='热搜池')
            print('[候选池] 本地库区间内无数据')
            return []
        # 用户口径 2026-10-16：只做沪深主板、剔除 ST/*ST、市值≥35亿，再叠三条流动性/价位门槛
        # （近20日日均成交额>8000万、日均换手>1.5%、价>3元）。整层过滤必须排在百分位排名**之前** ——
        # "20 日涨幅排进当天前 20%" 如果连买不动的票也参与排名，池子就会被创业板/北交所的暴涨票
        # 和零换手的死票挤掉，等于用他能买的名额去看他买到也出不来的一半。
        from services.data import universe
        before = df['symbol'].nunique()
        scope = set(universe.selectable_symbols())      # 选票范围（≈1094 只，非数据范围 2462）
        df = df[df['symbol'].astype(str).str.lower().isin(scope)]
        n_scope = df['symbol'].nunique()
        print(f'[候选池] 股票范围 {universe.describe_selectable()}：{before} → {n_scope} 只'
              f'（数据范围 {universe.eligible_count()} 只，同步与覆盖率仍按它算）')
        if df.empty:
            _record_run('scope_empty', True,
                        '选票范围过滤后一只都不剩（股票范围配置或名录缺失）',
                        fallback='热搜池')
            print('[候选池] [警告] 过滤后一只都不剩（股票范围配置或名录缺失），本次不出池')
            return []
        df = df.sort_values(['symbol', 'date'])
        g = df.groupby('symbol', group_keys=False)
        df['ma20'] = g['close'].transform(lambda s: s.rolling(20).mean())
        df['ma60'] = g['close'].transform(lambda s: s.rolling(60).mean())
        df['hi60'] = g['high'].transform(lambda s: s.rolling(60).max())
        df['v5'] = g['volume'].transform(lambda s: s.rolling(5).mean())
        df['r20'] = g['close'].transform(lambda s: (s / s.shift(20) - 1) * 100)
        df['chg'] = g['close'].transform(lambda s: (s / s.shift(1) - 1) * 100)
        bars = g['close'].transform('count')
        d = df[df['date'] == fresh['latest']].copy()
        d = d[bars.reindex(d.index).fillna(CANDIDATE_POOL_MIN_BARS) >= CANDIDATE_POOL_MIN_BARS]
        full = df.dropna(subset=['ma60', 'hi60', 'v5', 'r20', 'chg']).copy()
        full['rank_pct'] = full.groupby('date')['r20'].rank(pct=True) * 100
        day = full[full['date'] == fresh['latest']].copy()
        n_base = len(day)          # 当天指标齐全、进入海选的只数（= 选股范围内当天有K线的）
        day['near_high_pct'] = day['close'] / day['hi60'] * 100
        day['n_bars'] = bars.reindex(day.index).fillna(0).astype(int)
        masks = condition_masks(day)
        sel = day[all_pass(masks)].sort_values('r20', ascending=False).head(pool_max())
        pool = []
        for row in sel.itertuples():
            sym = _prefixed(str(row.symbol))
            if not re.match(r'^(sh|sz)\d{6}$', sym):
                continue
            pool.append({'symbol': sym, 'source': 'pool',
                         'r20': round(float(row.r20), 2), 'rank_pct': round(float(row.rank_pct), 1)})
        print(f"[候选池] {fresh['latest']} 海选 {len(pool)} 只：选股范围 {n_scope} 只 → "
              f"当天指标齐全 {n_base} 只 → 过趋势/量能/RPS 阈值 {len(sel)} 只（上限 {pool_max()}）")
        if persist and pool:
            _save_pool(fresh['latest'], pool)
        # 海选层影子（2026-11-06）：只写 candidate_pool_shadow，不参与任何判定。
        # 记录的是"当天全范围每只票被哪条挡掉"，不是"池子"。任何异常都不许影响海选本身。
        try:
            from services.pick import candidate_pool_shadow as _cps
            # persist=False 的调用（手工试算）不写池子，in_pool 也不能标 1
            _cps.record_day(fresh['latest'], day, masks,
                            in_pool={p['symbol'] for p in pool} if persist else set())
            _cps.fill_outcomes()
        except Exception as _e:
            print(f'[候选池影子] 记录/回填失败（不影响海选）: {type(_e).__name__}: {_e}')
        _record_run('ok', False, '', pool_date=fresh['latest'], pool_size=len(pool))
        return pool
    except Exception as e:
        _record_run('exception', True, '%s: %s' % (type(e).__name__, e), fallback='热搜池')
        print(f'[候选池] 海选异常（退回热搜池）: {type(e).__name__}: {e}')
        return []


def _save_pool(pool_date: str, pool: List[Dict]):
    conn = get_db_conn(wait_for_lock=True)
    try:
        conn.execute(_DDL)
        conn.execute('DELETE FROM daily_candidate_pool WHERE pool_date=?', (pool_date,))
        conn.executemany('INSERT OR REPLACE INTO daily_candidate_pool '
                         '(pool_date, symbol, source, r20, rank_pct, created_at) '
                         'VALUES (?,?,?,?,?,?)',
                        [(pool_date, p['symbol'], p['source'], p['r20'], p['rank_pct'],
                          datetime.now().strftime('%Y-%m-%d %H:%M:%S')) for p in pool])
        conn.commit()
    finally:
        conn.close()


def load_pool(limit: Optional[int] = None) -> List[Dict]:
    limit = limit or pool_max()      # 默认值不能写在签名里：那是导入时绑定的旧值
    """读最近一次海选结果（供 9:45/13:30/14:05 三次生成共用，避免重复计算）。

    只认"最近交易日"的池子：超过 5 个自然日没更新说明盘前任务又静默失败了，
    这种陈旧名单继续喂给推荐比不用更危险。
    """
    conn = get_db_conn()
    try:
        conn.execute(_DDL)
        latest = conn.execute('SELECT MAX(pool_date) FROM daily_candidate_pool').fetchone()[0]
        if not latest:
            _record_load('pool_missing', True, '库里没有海选池记录', fallback='热搜池')
            return []
        try:
            age = (datetime.now() - datetime.strptime(latest, '%Y-%m-%d')).days
        except ValueError:
            _record_load('pool_bad_date', True, '池日期无法解析：%s' % latest,
                         fallback='热搜池')
            return []
        if age > 5:
            _record_load('pool_expired', True, '最近一次海选是 %s（%s 天前）' % (latest, age),
                         fallback='热搜池')
            print(f'[候选池] 最近一次海选是 {latest}（{age} 天前），视为过期不用')
            return []
        rows = conn.execute(
            'SELECT symbol, source, r20, rank_pct FROM daily_candidate_pool '
            'WHERE pool_date=? ORDER BY r20 DESC LIMIT ?', (latest, limit)).fetchall()
        _record_load('ok', False, '', pool_date=latest, pool_size=len(rows), age_days=age)
        return [dict(r) for r in rows]
    except Exception as e:
        _record_load('exception', True, '%s: %s' % (type(e).__name__, e), fallback='热搜池')
        print(f'[候选池] 读取失败: {e}')
        return []
    finally:
        conn.close()

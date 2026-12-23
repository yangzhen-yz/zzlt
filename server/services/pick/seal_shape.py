# -*- coding: utf-8 -*-
"""seal_shape.py - 当日形态（收盘封死 / 触板未封住 / 未触板 / 一字买不到）的可见性与统计

一句话（2026-12-22）：**把"当日形态"这条实测上唯一有区分度的维度摆到每一笔成交与
今日推荐表上，再把它的历史胜率与前向对照一并端出来 —— 一行判据都不改。**

## 为什么做这件事（本机实测，不是推测）

调研口径（**引擎口径**，与 `services/pick/rec_sim.py` 同一套 `plan()/run()` 同源）：
主表推荐 316 笔 / 126 个交易日（2025-11-01~2026-12-22），尾盘买→次日开盘卖、
扣双边费 0.152%、一字板剔除、**一字跌停顺延**（`REC_SIM_DEFER_LIMIT_DOWN=True`，
卖不掉就顺延到下一根K线 —— 这条会让极少数笔的卖价变低，是与"裸K线口径"唯一的差异源）：

  · **收盘封死**  n=159  胜率 **66.7%**  均值 **+2.086%**  t=+5.31（91 个交易日）
  · **触板未封住（炸板）** n=28  胜率 **14.3%**  均值 **−4.022%**  t=−4.50（25 个交易日）
  · **未触板**    n=129  胜率 **33.3%**  均值 **−1.127%**  t=−3.95（79 个交易日）
  · 全体         n=316  胜率 48.4%  均值 +0.233%  t=+0.87
  （这里与 `HISTORY` 的 t 是**每笔 t**；`aggregate_by_shape()` 本窗口分档的 t 才是
  **按日聚类 t**，两把尺子不可直接比较。）

  形态的区分度远大于评分（评分 60~69 档 +0.473% t=1.30、≥70 档 +0.005% t=0.01，
  基本无区分度，已否证）。**唯一稳的正形态是"当日收盘封死"**，而它恰好是系统
  现在**不走**的那条路：现有口径"今日封板不追、改次日竞价"实测 42.0% / −1.11%，是差的那条。

  ⚠️ **两个口径别混**：上面这份是**引擎口径**（含跌停顺延）。同一批票在"裸K线口径"
  （卖出直接取次日开盘、不顺延）下是 +2.176% / −3.707% / −1.057% / +0.335%，
  差在 **3 笔一字跌停**（2026-11-18 sh601188、2026-05-29 sh603629、2026-09-01 sh605179）——
  引擎把它们顺延到下一根K线卖，卖价更低。**页面与本文档一律用引擎口径**，
  A/B 配对差那组数（封死 +3.40pp / 炸板 −4.41pp）是**裸K线口径**算的，已单独标注。

## 为什么不直接改成"只做收盘封死"

  · 那依赖"**尾盘排板真能成交**"——日K分辨不出涨停板上到底排到了没有，
    用日K算出的 66.7% 是**上界**（把买不到的那半天真算成了买得到）。
    11-28 已经否掉过一次"封板幻觉"，不能再来第二次。
  · 所以本次只做**可见性**：不改候选、不改评分、不改门槛、不改推送放行、
    不改下单口径、不改影子判据。把差异摆出来让人工决策有依据。
  · 要不要把"只做收盘封死"变成可执行路径，属于**判据改动**，必须走影子
    （`services/pick/seal_confirm_shadow.py` 那条前向样本钟）并由用户拍板，
    见 `docs/后续计划.md`。

## 本模块的三块

  · `SHAPES` / `HISTORY` —— 形态常量与上面那份历史实测（**带 asOf 与口径**，
    不是"拍脑袋的经验值"，也不是会随行情漂移的实时数）。
  · `aggregate_by_shape()` —— **纯函数**：把逐笔成交按形态分档算 n / 胜率 / 均值 /
    中位 / 按日聚类 t。回测页用它把当前窗口的真实形态分布摆出来。
  · `forward_stats()` —— 只读 `seal_confirm_shadow` 那条影子：前向样本里各形态的
    隔夜腿净收益与**配对日**样本钟进度（`paired_forward()`：当天封死与非封死都有
    已结算样本才算一个配对日）。**样本不足就明说"未裁决"**，不拿样本内的数当结论。

## 口径边界（如实写在这里）

  · 历史数取自"尾盘买→次日开盘卖"，**一字板买不到已剔除**；所以"收盘封死"这一档
    天然是"炸过板、收盘又封回去"的那部分（能排到、能成交），不是全天一字那种买不到的。
  · 影子腿的口径是"**推荐价→次日开盘**"（涨幅比值法），与回测页"买价→卖价（含费用）"
    **不是同一个口径**，两处数字不可直接相减，只各看各的方向。
  · 本模块**只读**：不写任何表、不改任何判据。
"""
import sqlite3
from collections import defaultdict
from typing import Dict, List, Optional

from services.support.quiet import swallow as _quiet_swallow

# 形态取值（与 rec_sim.classify_shape 同源，字符串必须一致）
SHAPE_SEALED = '收盘封死'
SHAPE_ZHABAN = '触板未封住'
SHAPE_NONE = '未触板'
SHAPE_YIZI = '一字买不到'
SHAPES = (SHAPE_SEALED, SHAPE_ZHABAN, SHAPE_NONE, SHAPE_YIZI)

# 前向样本钟：影子判据预注册的门槛（与 seal_confirm_shadow 同口径，不另立标准）
MIN_PAIRED_DAYS = 20
MIN_GAP_PP = 0.30
MIN_T = 2.0
ROUND_TRIP_FEE_PCT = 0.152      # 往返费用（与 exit_seal_shadow / rec_sim 同一把尺子）

# 历史实测（asOf 2026-12-22，**引擎口径**：与 rec_sim.plan()/run() 同源）
HISTORY_ASOF = '2026-12-22'
HISTORY_WINDOW = '2025-11-01~2026-12-22'
HISTORY_SOURCE = ('主表推荐 316 笔 / 126 个交易日；尾盘买→次日开盘卖；扣双边费 0.152%；'
                   '一字板剔除、一字跌停顺延（与 rec_sim 同一套 plan/run 同源）；'
                   't 为每笔 t 统计；复算脚本 analysis_out/shape_history_recheck.py')
# ⚠️ 口径提醒（2026-12-22）：早前调研会话记下的 +2.176 / −3.707 / −1.057 / +0.335
# 是**裸K线口径**（卖出直接取次日开盘、不做跌停顺延）；本文件这份是**引擎口径**
# （一字跌停顺延到下一根K线卖），差在 3 笔一字跌停（sh601188 / sh603629 / sh605179）。
# 状态判定逐条一致（0 条分歧），差的只是那 3 笔的卖价。
# **页面与所有文档一律用引擎口径这份**，别再抄裸K线口径的数。

HISTORY: Dict[str, Dict] = {
    SHAPE_SEALED: {'n': 159, 'winRate': 66.7, 'meanRet': 2.086, 'medianRet': 1.852,
                   'days': 91, 't': 5.31},
    SHAPE_ZHABAN: {'n': 28, 'winRate': 14.3, 'meanRet': -4.022, 'medianRet': -3.234,
                   'days': 25, 't': -4.5},
    SHAPE_NONE: {'n': 129, 'winRate': 33.3, 'meanRet': -1.127, 'medianRet': -0.807,
                 'days': 79, 't': -3.95},
    '全体': {'n': 316, 'winRate': 48.4, 'meanRet': 0.233, 'medianRet': -0.152,
             'days': 126, 't': 0.87},
}

# 形态说明（页面 tooltip 用；不写"必赚"这类话，形态只描述历史分布）
SHAPE_NOTE: Dict[str, str] = {
    SHAPE_SEALED: '当日收盘仍钉在涨停价（炸过板又封回去的那种能排到、能成交）',
    SHAPE_ZHABAN: '盘中摸到过涨停价但收盘没封住（炸板）',
    SHAPE_NONE: '当天压根没摸到涨停价',
    SHAPE_YIZI: '全天最低价就贴着涨停价（谁也买不到，按规则剔除）',
}


def history_table() -> Dict:
    """历史实测的形态分层（带口径与 asOf，给页面/tooltip 用）。"""
    return {
        'asOf': HISTORY_ASOF,
        'window': HISTORY_WINDOW,
        'source': HISTORY_SOURCE,
        # 口径提醒：历史表里的 t 是**每笔 t**（与复算脚本一致）；本窗口分档
        # `aggregate_by_shape()` 的 t 才是**按日聚类 t**，两者不可直接比较。
        'tKind': '每笔 t（未按日聚类）；本窗口分档的 t 才是按日聚类 t，两者不可直接比较',
        'rows': {k: dict(v) for k, v in HISTORY.items()},
        'note': ('形态的区分度远大于评分（评分 ≥70 档 t=0.01，已否证）；'
                 '唯一稳的正形态是"当日收盘封死"，但它依赖"尾盘排板真能成交"，'
                 '日K分辨不出，所以只摆事实、不改判据'),
    }


def _cluster_t(per_day: Dict[str, List[float]]) -> Dict:
    """按日聚类的 t 值（每天一个点，不是每笔一个点）+ 均值/胜率。"""
    if not per_day:
        return {'days': 0, 't': None, 'mean': None, 'winRate': None}
    days = [sum(v) / len(v) for v in per_day.values() if v]
    n = len(days)
    if n == 0:
        return {'days': 0, 't': None, 'mean': None, 'winRate': None}
    mean = sum(days) / n
    # 样本方差（n−1），与项目统一的 `auction_dip_shadow.cluster_stats` 同一把尺子；
    # 原先用总体方差（÷n）会把 t 算大一点点，且与别的影子口径不一致（2026-12-23 修）。
    sd = (sum((x - mean) ** 2 for x in days) / (n - 1)) ** 0.5 if n > 1 else 0.0
    t = mean / (sd / (n ** 0.5)) if sd > 0 and n > 1 else None
    return {'days': n, 't': round(t, 2) if t is not None else None,
            'mean': round(mean, 3), 'winRate': round(sum(1 for x in days if x > 0) / n * 100, 1)}


def aggregate_by_shape(rows: List[Dict]) -> Dict:
    """纯函数：把逐笔成交按当日形态分档统计。

    `rows` 用回测明细的行形状：每行有 `shape`（形态）与 `ret`（净收益率%）。
    持仓中的行 `ret` 为 None（卖出还没定）——**不进统计**，与头条口径一致。

    返回：`{'shapes': {形态: {n, winRate, meanRet, medianRet, days, t}}, 'total': {...}}`
    """
    per_shape: Dict[str, List[Dict]] = defaultdict(list)
    for r in rows or []:
        sh = r.get('shape')
        ret = r.get('ret')
        if not sh or ret is None:
            continue
        per_shape[sh].append({'d': r.get('buyDate') or r.get('recDate') or '', 'ret': float(ret)})

    out: Dict[str, Dict] = {}
    for sh, items in per_shape.items():
        rets = [x['ret'] for x in items]
        n = len(rets)
        if n == 0:
            continue
        by_day: Dict[str, List[float]] = defaultdict(list)
        for x in items:
            by_day[x['d']].append(x['ret'])
        cs = _cluster_t(by_day)
        srt = sorted(rets)
        mid = srt[n // 2] if n % 2 else (srt[n // 2 - 1] + srt[n // 2]) / 2
        out[sh] = {
            'n': n,
            'winRate': round(sum(1 for v in rets if v > 0) / n * 100, 1),
            'meanRet': round(sum(rets) / n, 3),
            'medianRet': round(mid, 3),
            'days': cs['days'],
            't': cs['t'],
            'dayMean': cs['mean'],
            'dayWinRate': cs['winRate'],
        }
    total_by_day: Dict[str, List[float]] = defaultdict(list)
    all_rets = [x['ret'] for items in per_shape.values() for x in items]
    for items in per_shape.values():
        for x in items:
            total_by_day[x['d']].append(x['ret'])
    cs = _cluster_t(total_by_day)
    total = {
        'n': len(all_rets),
        'winRate': round(sum(1 for v in all_rets if v > 0) / len(all_rets) * 100, 1) if all_rets else None,
        'meanRet': round(sum(all_rets) / len(all_rets), 3) if all_rets else None,
        'days': cs['days'],
        't': cs['t'],
    }
    return {'shapes': out, 'total': total,
            'note': '本窗口内的真实分布（净收益率含费用）；持仓中的笔不计入（卖出还没定）'}


def _read_shadow_rows() -> List[tuple]:
    """只读 `seal_confirm_shadow`：(rec_date, symbol, state, next_open_ret_pct)。"""
    try:
        from db.database import get_db_conn
        conn = get_db_conn()
        try:
            return conn.execute(
                'SELECT rec_date, symbol, state, next_open_ret_pct FROM seal_confirm_shadow'
            ).fetchall()
        finally:
            conn.close()
    except Exception as e:
        print(f'[形态前向] 影子表读取失败: {type(e).__name__}: {e}')
        return []


def paired_forward(rows: List[tuple]) -> Dict:
    """纯函数：按 `(rec_date, symbol, state, leg)` 算前向「封死 vs 非封死」的配对进度。

    · 只有 `leg` 非空（次日开盘已到）的行才算**已结算**；没到期的行不进任何统计；
    · **配对日**＝当天封死组与非封死组（触板未封住 / 未触板）都有已结算样本；
      只数「有封死、没有非封死」或反过来的一天，都不算配对日（2026-12-23 修：
      原先直接拿「有行的交易日数」当配对日，把 7 天算成 7/20，实际配对日只有 4 天）；
    · 差值＝当天封死组净均值 − 非封死组净均值（pp），t 用按日聚类的配对差值
      （`auction_dip_shadow.cluster_stats`，样本方差 n−1）。
    """
    from services.pick.auction_dip_shadow import cluster_stats
    by_day: Dict[str, Dict[str, List[float]]] = defaultdict(lambda: {'sealed': [], 'other': []})
    settled_days = set()
    for rec_date, _sym, state, leg in rows or []:
        if leg is None:
            continue
        d = str(rec_date)
        st = str(state or '')
        v = float(leg) - ROUND_TRIP_FEE_PCT
        settled_days.add(d)
        if st == 'sealed':
            by_day[d]['sealed'].append(v)
        elif st in ('zhaban', 'none'):
            by_day[d]['other'].append(v)
    diffs: List[float] = []
    paired_dates: List[str] = []
    for d in sorted(by_day):
        x = by_day[d]
        if x['sealed'] and x['other']:
            diffs.append(sum(x['sealed']) / len(x['sealed'])
                         - sum(x['other']) / len(x['other']))
            paired_dates.append(d)
    cs = cluster_stats(diffs)
    return {
        'pairedDays': len(paired_dates),
        'pairedDates': paired_dates,
        'settledDays': len(settled_days),
        'gapMeanPp': cs.get('mean'),
        'gapT': cs.get('t'),
        'gapPosDays': cs.get('pos_days'),
    }


def forward_stats(forward_from: Optional[str] = None) -> Dict:
    """前向对照：读影子表里各形态的隔夜腿净收益 + **样本钟进度**。

    口径提醒（不可混算）：影子腿＝**推荐价→次日开盘**（涨幅比值法，扣 0.152% 往返费），
    与回测页"买价→卖价"不是同一口径，只看各自方向。

    样本不足就**明说未裁决**：前向样本钟要求 ≥20 个**配对日**（当天封死与非封死都有
    已结算样本；沿用 `seal_confirm_shadow` 预注册门槛数值），不够就不给结论、
    不拿样本内的数冒充前向证据。配对日的算法见 `paired_forward()`。
    """
    rows = _read_shadow_rows()
    if forward_from:
        rows = [r for r in rows if str(r[0]) >= str(forward_from)]
    state_name = {'sealed': SHAPE_SEALED, 'zhaban': SHAPE_ZHABAN, 'none': SHAPE_NONE}
    per_state: Dict[str, List[Dict]] = defaultdict(list)
    for rec_date, _sym, state, leg in rows:
        key = state_name.get(str(state or ''), str(state or '未知'))
        per_state[key].append({'d': str(rec_date), 'leg': leg})
    out_states: Dict[str, Dict] = {}
    for st, items in per_state.items():
        legs = [float(x['leg']) - ROUND_TRIP_FEE_PCT for x in items if x['leg'] is not None]
        have = sum(1 for x in items if x['leg'] is not None)
        out_states[st] = {
            'rows': len(items),
            'legs': have,
            # 只数有已结算腿的交易日（原先连未到期的 12-22 也计进 sealed 的 days）
            'days': len({x['d'] for x in items if x['leg'] is not None}),
            'winRate': round(sum(1 for v in legs if v > 0) / len(legs) * 100, 1) if legs else None,
            'meanRet': round(sum(legs) / len(legs), 3) if legs else None,
        }
    days = len({str(r[0]) for r in rows})
    pf = paired_forward(rows)
    paired_days = pf['pairedDays']
    gap, t = pf['gapMeanPp'], pf['gapT']
    ready = paired_days >= MIN_PAIRED_DAYS
    passed = None
    if ready:
        passed = bool(gap is not None and gap >= MIN_GAP_PP and t is not None and t >= MIN_T)
        verdict = ('样本钟已到（%d/%d 个配对日）：封死−非封死净均值 %s、按日 t=%s → %s'
                   '（封死档按排板可成交性上界，只作前向描述）'
                   % (paired_days, MIN_PAIRED_DAYS,
                      ('%+.2fpp' % gap) if gap is not None else '—',
                      ('%.2f' % t) if t is not None else '—',
                      '通过' if passed else '未通过'))
    else:
        verdict = ('**未裁决**：前向配对样本 %d/%d 个交易日（共 %d 个交易日、已结算 %d 日），不够'
                   '（判据：≥%d 个配对日（当天封死与非封死都有已结算样本）'
                   ' + 封死−非封死净均值 ≥%.2fpp + 按日 t≥%.1f）'
                   % (paired_days, MIN_PAIRED_DAYS, days, pf['settledDays'],
                      MIN_PAIRED_DAYS, MIN_GAP_PP, MIN_T))
    return {
        'forwardFrom': forward_from or '',
        'rows': len(rows),
        'days': days,
        'settledDays': pf['settledDays'],
        'pairedDays': paired_days,
        'pairedDates': pf['pairedDates'],
        'gapMeanPp': gap,
        'gapT': t,
        'states': out_states,
        'ready': ready,
        'pass': passed,
        'verdict': verdict,
        'rule': '≥%d 个配对交易日（当天封死与非封死都有已结算样本）且 '
                '封死−非封死净均值 ≥%.2fpp 且按日 t≥%.1f（三条全过）'
                % (MIN_PAIRED_DAYS, MIN_GAP_PP, MIN_T),
        'caveat': ('影子腿口径＝推荐价→次日开盘（扣 0.152% 往返费），'
                   '与回测页「买价→卖价」不是同一口径，不可相减；'
                   '「收盘封死」能不能真排到成交，日K分辨不出，'
                   '所以这一档的收益是上界'),
    }

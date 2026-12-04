"""market_regime.py - 行情档位（2026-12-04）：把每个买入日分成强/中/弱三档。

为什么要它：用户看回测明细时问「仓位怎么不管行情好坏都在 1.8 万左右」。查下来
现状是 `rec_sim` 的 sizing v2 —— 每笔仓位 = 净值 × min(风险预算 1.5% ÷ 止损 8%, 单票 25%)
= **固定 18.75%**，10 万就是 1.875 万，跟行情毫无关系。要让仓位随行情动，先得有一份
**不含未来信息**的档位序列。

判据（只用买入日之前的信息）
--------------------------
买入日记作 T，档位一律用 **T-1 收盘**与 **T-1 的 MA20 / MA20 斜率**算：
T 日 14:45 下单时，T-1 的数据早已收盘确定，不存在偷看。三档：

  · strong  —— T-1 收盘 > MA20 且 MA20 上行（比 20 日前高）
  · weak    —— T-1 收盘 < MA20 且 MA20 下行
  · neutral —— 其余（站上但均线走平/下行、跌破但均线仍上行）

倍数只给三档、**不做参数搜索**：回测窗口里搜倍数必然过拟合，真实效果只能看前向。
当前是情景假设：
  strong  仓位 ×1.25，总敞口不放大（不借钱、不加杠杆）
  neutral 仓位 ×1.00
  weak    仓位 ×0.60，总敞口同时收到 60%（否则单票降了、多买几只又满仓）

实测（2026-09-02～12-04，108 笔真实成交，开盘卖口径）：strong 17 笔均 +1.56%、
neutral 14 笔均 +0.89%、weak 77 笔均 +0.03%。所以"行情好加仓"有依据；但 weak 占了
71% 的笔数、合计只亏 154 元 —— 弱势降仓主要是**省资金占用**，不是把亏损救回来。
"""
import sqlite3
from typing import Dict

from db.database import current_db_path

MA_DAYS = 20          # 均线周期
SLOPE_DAYS = 20       # 斜率对比的回看天数（MA20 与 20 日前的 MA20 比）
INDEX = 'sh000001'    # 上证指数：覆盖最长、口径最稳，不用创业板（波动大、样本期短）

# 三档的仓位倍数与总敞口倍数。改这里等于改策略口径，必须先跑对照再动。
LEVELS = {
    'strong': {'mult': 1.25, 'expoMult': 1.00, 'label': '强势'},
    'neutral': {'mult': 1.00, 'expoMult': 1.00, 'label': '中性'},
    'weak': {'mult': 0.60, 'expoMult': 0.60, 'label': '弱势'},
}


def _load_index(symbol: str = INDEX):
    """读指数日线（只读），返回 [(date, close), ...] 升序。"""
    path = current_db_path()
    conn = sqlite3.connect('file:' + str(path).replace('\\', '/') + '?mode=ro',
                           uri=True, timeout=10)
    try:
        rows = conn.execute(
            'SELECT date, close FROM index_daily WHERE symbol = ? ORDER BY date',
            (symbol,)).fetchall()
    finally:
        conn.close()
    return [(str(d), float(c)) for d, c in rows if c]


def series(since: str = '', symbol: str = INDEX,
           ma_days: int = MA_DAYS, slope_days: int = SLOPE_DAYS) -> Dict[str, Dict]:
    """按交易日给出档位，返回 `{date: {level, mult, expoMult, label, close, ma20, slope}}`。

    `since` 只用来截断输出（算 MA 仍用更早的数据），避免把整个历史都传给回测。
    每个 date 的档位用的是**该 date 之前最后一个交易日**的收盘与均线。
    """
    bars = _load_index(symbol)
    if len(bars) < ma_days + slope_days + 2:
        return {}
    dates = [d for d, _ in bars]
    closes = [c for _, c in bars]

    ma: Dict[str, float] = {}
    for i in range(ma_days - 1, len(closes)):
        ma[dates[i]] = sum(closes[i - ma_days + 1:i + 1]) / ma_days
    slope: Dict[str, float] = {}
    for i in range(ma_days - 1 + slope_days, len(closes)):
        prev = ma.get(dates[i - slope_days])
        if prev is not None:
            slope[dates[i]] = ma[dates[i]] - prev

    out: Dict[str, Dict] = {}
    for i in range(1, len(dates)):
        day, prev = dates[i], dates[i - 1]
        if prev not in ma or prev not in slope:
            continue
        if since and day < since:
            continue
        close, m, s = closes[i - 1], ma[prev], slope[prev]
        if close > m and s > 0:
            level = 'strong'
        elif close < m and s < 0:
            level = 'weak'
        else:
            level = 'neutral'
        cfg = LEVELS[level]
        out[day] = {'level': level, 'label': cfg['label'],
                    'mult': cfg['mult'], 'expoMult': cfg['expoMult'],
                    'close': round(close, 2), 'ma20': round(m, 2), 'slope': round(s, 2)}
    return out


def summary(regime: Dict[str, Dict]) -> Dict:
    """给页面/接口用的分布摘要：各档天数、以及当前（最后一个交易日）档位。"""
    counts = {'strong': 0, 'neutral': 0, 'weak': 0}
    for v in regime.values():
        counts[v['level']] = counts.get(v['level'], 0) + 1
    last = regime[max(regime)] if regime else None
    return {'days': counts, 'last': last,
            'levels': {k: {'label': v['label'], 'mult': v['mult'], 'expoMult': v['expoMult']}
                       for k, v in LEVELS.items()}}

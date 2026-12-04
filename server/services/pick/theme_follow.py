"""题材链 top1 跟随信号（2026-12-05 上线，可一键回滚）。

证据与边界（探针在 analysis_out/，不入库）：
  - theme_chain_validate.py：主板 35 亿非 ST、剔信号日收盘涨停，
    「T 日题材链 → T+1 开盘买 + 止盈止损」rank1 超额 +0.43%~+0.86%，
    rank1 > rank2 > rank3 单调，5 组参数里 4 组为正；
    但按日聚簇 t 仅 0.57~1.01、正号 11/23 天 —— 方向性成立、统计证据不足。
  - theme_lag_probe.py：**滞后一天就反转**。用 T-1 题材链 → T+1 开盘买，
    三档参数全负（−0.59%~−1.15%）。所以本模块只接受**当天**链，
    读不到当天链就宁可不加分，绝不退回库里的 T-1 数据。
  - 用户决定「直接改」：线上口径理论正、实际负，先接入唯一有方向性迹象的信号，
    同时把命中标签写进策略快照，之后按真实 T+1 结果继续验证。

机制：不是硬筛，只是温和加分（默认 +5 分）——样本只有 26 天，不足以一票否决；
已收盘封涨停的票直接跳过（买不到，且归因里本来就是剔掉的）。
"""
from datetime import datetime
from typing import Dict, List, Tuple

from app.cfg_recommend import THEME_FOLLOW_BONUS, THEME_FOLLOW_ENABLED


def _code(symbol: str) -> str:
    """带 sh/sz 前缀与裸码统一成 6 位裸码。"""
    s = str(symbol or '').strip().lower()
    return s[2:] if s[:2] in ('sh', 'sz', 'bj') else s


def _today() -> str:
    return datetime.now().date().isoformat()


def rank1() -> Tuple[Dict[str, str], str]:
    """返回 ({6位裸码: 题材链名}, 链日)。

    只认当天链。hot_chains.current() 在缓存为空时会退回 `theme_chain_daily`
    最近一天（T-1）——那条路是负期望口径，这里必须挡掉。
    """
    if not THEME_FOLLOW_ENABLED:
        return {}, ''
    try:
        from services.ops import hot_chains
        chains = hot_chains.current() or {}
    except Exception:
        return {}, ''
    day = ''
    members: List[Tuple[str, str]] = []
    for cfg in chains.values():
        if not isinstance(cfg, dict):
            continue
        d = str(cfg.get('day') or '')
        if d:
            day = day or d
        if int(cfg.get('rank') or 0) != 1:
            continue
        name = str(cfg.get('name') or cfg.get('plateName') or '')
        for item in (cfg.get('members') or []):
            if isinstance(item, (list, tuple)) and item:
                members.append((_code(item[0]), name))
            elif isinstance(item, dict):
                members.append((_code(item.get('symbol') or item.get('code')), name))
    # 同一只票可能在多条链里，只保留第一次（rank1 已唯一，防御重复）
    out: Dict[str, str] = {}
    for code, name in members:
        if code and code not in out:
            out[code] = name
    # 关键防线：链日必须是今天，否则整批放弃
    if not day or day != _today():
        return {}, day
    return out, day


def sealed(symbol: str, change_pct) -> bool:
    """信号日已封涨停 → 买不到，不参与加分（与归因口径一致）。"""
    try:
        from services.pick.rec_sim import _limit_pct
        chg = float(change_pct or 0)
        return chg >= _limit_pct(symbol) - 0.3
    except (TypeError, ValueError):
        return False


def attach(stocks: List[Dict]) -> Dict:
    """给命中当日 rank1 题材链的票加分并打标签。

    就地修改 `stocks` 里每只票的 `score['total']`，返回统计供日志与快照使用。
    开关关 / 链缺失 / 非当日链 → 一个字段都不写，逐字节等于改造前。
    """
    if not THEME_FOLLOW_ENABLED:
        return {'enabled': False, 'day': '', 'chain': '', 'hits': 0, 'skipped_sealed': 0}
    codes, day = rank1()
    if not codes:
        return {'enabled': True, 'day': day, 'chain': '', 'hits': 0, 'skipped_sealed': 0}
    chain_name = next(iter(codes.values()), '')
    hits = 0
    sealed_n = 0
    for s in stocks:
        if not isinstance(s, dict):
            continue
        sym = str(s.get('symbol') or '')
        code = _code(sym)
        if code not in codes:
            continue
        if sealed(sym, s.get('changePercent')):
            sealed_n += 1
            continue
        score = s.get('score')
        if not isinstance(score, dict):
            continue
        score['total'] = float(score.get('total') or 0) + float(THEME_FOLLOW_BONUS)
        score['theme_follow_bonus'] = float(THEME_FOLLOW_BONUS)
        s['themeFollow'] = {
            'rank': 1, 'chain': codes[code], 'day': day,
            'bonus': float(THEME_FOLLOW_BONUS), 'sealed': False,
        }
        hits += 1
    return {'enabled': True, 'day': day, 'chain': chain_name,
            'hits': hits, 'skipped_sealed': sealed_n}

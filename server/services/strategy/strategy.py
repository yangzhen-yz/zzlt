"""strategy.py - split from main.py"""
import asyncio
from typing import List, Dict, Optional
from datetime import date, timedelta
from app.config import (STRATEGY_BULL_THRESHOLD, STRATEGY_BEAR_THRESHOLD, STRATEGY_BACKTEST_PREDICTION_LIMIT, STRATEGY_SCORE_THRESHOLDS, STRATEGY_SCORE_VALUES, STRATEGY_WEBI_VERIFY, STRATEGY_MAIN_FORCE_SWEEP, STRATEGY_MAIN_FORCE_CONTROL, STRATEGY_PE_FILTER, STRATEGY_LABEL_THRESHOLDS, DEFAULT_WEIGHTS, STRATEGY_INDUSTRY_NEUTRALIZATION_ENABLED, STRATEGY_INDUSTRY_NEUTRAL_MIN_SAMPLE, STRATEGY_INDUSTRY_P80_BONUS, STRATEGY_INDUSTRY_P20_PENALTY, TREND_LIMIT_UP_THRESHOLD, RECOMMEND_TREND_STALE_DRIFT, RECOMMEND_TREND_STALE_FACTOR, TREND_GATE_ENABLED, TREND_GATE_LOW_SCORE, TREND_GATE_MIN_CHANGE, DEAD_CAT_BOUNCE_PENALTY, STRATEGY_ZERO_SAMPLE_EXCLUDE)
from db.database import (get_db_conn, load_strategy_factor_weights, save_strategy_factor_weights, save_predictions)
# 2026-10-14：IC 权重学习开关（bug 修复后默认先影子，见 config 注释）
from app.config import FACTOR_WEIGHT_LEARNING_ENABLED
from services.data.stock import fetch_stock_data, fetch_with_retry, parse_tencent_batch_data, get_kline_data
from services.support.quiet import swallow as _quiet_swallow


def _score_main_inflow(main_inflow_ratio: Optional[float]) -> float:
    """主力净流入因子评分（2026-06-30）

    基于主力净流入/流通市值占比(%)评分：
    - ≥3%（强力吸筹）→ 15 分
    - ≥1%（持续流入）→ 10 分
    - ≥0%（小幅流入）→ 7 分
    - ≥-1%（小幅流出）→ 4 分
    - <-1%（主力出逃）→ 2 分
    - None（无数据）→ 7 分（no_data 中档，避免无数据股票总分被拖累）

    与外盘占比、量比形成数据层防护：避免"价涨但主力出货"的诱多票被高分推荐。
    """
    vals = STRATEGY_SCORE_VALUES['main_capital_inflow']
    if main_inflow_ratio is None:
        return vals['no_data']
    thr = STRATEGY_SCORE_THRESHOLDS['main_capital_inflow']
    if main_inflow_ratio >= thr['high']:
        return vals['high']
    if main_inflow_ratio >= thr['mid']:
        return vals['mid']
    if main_inflow_ratio >= thr['low']:
        return vals['low']
    if main_inflow_ratio >= thr['negative']:
        return vals['low']  # 0~-1% 小幅流出，仍给 low 分
    return vals['negative']


def _score_holder_structure(holder_num: Optional[int], ratio: Optional[float]) -> float:
    """筹码集中度因子评分（2026-07-06，第 10 因子）

    基于股东人数绝对值 + 环比变化率(%)评分：
    - 户数少 + 环比减少 → 筹码集中，主力吸筹，看涨
    - 户数多 → 抛压重，难拉升
    - 环比增加 → 散户化，看跌

    判断优先级：无数据 → 散户化(≥+10%) → 抛压重(>20万) → 户数+环比组合分档
    与外盘占比、主力净流入形成筹码层防护：避免"散户扎堆+筹码分散"的票被高分推荐。
    """
    vals = STRATEGY_SCORE_VALUES['holder_structure']
    if holder_num is None or ratio is None:
        return vals['no_data']

    thr = STRATEGY_SCORE_THRESHOLDS['holder_structure']

    # 1. 散户化强烈信号（环比增加≥10%，不论户数，最优先）
    if ratio >= thr['dispersion_ratio']:
        return vals['negative']  # 2

    # 2. 大盘抛压重（户数>20万）：结合环比再细分
    if holder_num > thr['large_hold']:
        if ratio > 0:  # 大盘 + 散户化（0~10%）
            return vals['negative']  # 2
        return vals['low']  # 5：大盘但筹码趋稳/集中

    # 3. 小盘高度集中（户数<3万 且 环比减少≥10%）
    if holder_num < thr['tiny_hold'] and ratio <= thr['concentrate_ratio']:
        return vals['high']  # 15

    # 4. 小盘筹码趋集中（户数<3万 且 环比减少）
    if holder_num < thr['tiny_hold'] and ratio < 0:
        return vals['mid']  # 12

    # 5. 中小盘筹码集中（户数 3-8万 且 环比减少≥5%）
    if holder_num < thr['small_hold'] and ratio <= -thr['stable_range']:
        return vals['mid']  # 12

    # 6. 筹码稳定（户数<8万 且 环比±5%内）
    if holder_num < thr['small_hold'] and abs(ratio) <= thr['stable_range']:
        return vals['normal']  # 8

    # 7. 中大盘散户化（户数 8-20万 且 环比增加）
    if holder_num <= thr['large_hold'] and ratio > 0:
        return vals['low']  # 5

    # 8. 默认中性（修复：原缩进错误导致此行嵌套在 #7 的 if 块内，永不执行，
    #    函数对未命中任何条件的股票隐式返回 None，在 sum() 时抛 TypeError）
    return vals['normal']  # 8


def _score_rps(rps: Optional[float]) -> float:
    """RPS 相对强度因子评分（2026-07-16 新增，欧奈尔核心因子）

    基于个股区间涨幅在全市场的百分位排名(0~100)：
    - ≥90（强于90%个股，龙头候选）→ 15 分（high）
    - ≥80 → 10 分（mid）
    - ≥70 → 7 分（low）
    - ≥50 → 3 分（weak，中位附近）
    - <50 → 0 分（弱势，RPS 不及一半股票，明确低配）
    - None（无数据）→ 7 分（no_data 中档，避免无数据股票总分被拖累）

    与涨幅因子(change_percent)区别：change_percent 是"当日/短期涨幅"，
    RPS 是"相对全市场的区间强度排名"，是趋势市选龙头的关键维度。
    """
    vals = STRATEGY_SCORE_VALUES['rps']
    if rps is None:
        return vals['no_data']
    thr = STRATEGY_SCORE_THRESHOLDS['rps']
    if rps >= thr['high']:
        return vals['high']
    if rps >= thr['mid']:
        return vals['mid']
    if rps >= thr['low']:
        return vals['low']
    if rps >= thr['weak']:
        return vals['weak']
    return 0  # <50 偏弱，明确低配（不拖累也无虚高）


def _score_fundamental(roe: Optional[float], yoy: Optional[float]) -> float:
    """基本面质量因子评分（2026-07-16 P1a）

    基于 ROE(加权净资产收益率%) + 归母净利润同比%(SJLTZ)：
    - ROE≥15% 且 净利同比≥30% → 15 分（high，高质量成长）
    - ROE≥10% 且 净利同比≥15% → 11 分（mid，稳健优质）
    - ROE≥5% 且 净利同比≥0% → 8 分（low，及格）
    - ROE 在 0~5% 或 净利同比 -20%~0% → 4 分（weak，平庸/放缓）
    - ROE<0（亏损）或 净利同比<-20%（大幅下滑）→ 3 分（negative，质量差）
    - None（无数据）→ 8 分（no_data 中档，避免无数据股票总分被拖累）

    与主力净流入、筹码集中度形成"质量防护"：避免垃圾股仅靠资金面被高分推荐。
    """
    vals = STRATEGY_SCORE_VALUES['fundamental']
    if roe is None or yoy is None:
        return vals['no_data']
    thr = STRATEGY_SCORE_THRESHOLDS['fundamental']
    if roe < 0:
        return vals['negative']  # 亏损
    if yoy < -20:
        return vals['negative']  # 盈利大幅下滑
    if roe >= thr['roe_high'] and yoy >= thr['yoy_high']:
        return vals['high']
    if roe >= thr['roe_mid'] and yoy >= thr['yoy_mid']:
        return vals['mid']
    if roe >= 5 and yoy >= 0:
        return vals['low']
    return vals['weak']


def _score_smart_money(info: Optional[Dict]) -> float:
    """聪明钱因子评分（2026-07-16 P1b，纯加分信号）

    info: {'on_board': bool, 'net_amt': float(龙虎榜净买入元), 'appearances': int}
    - 上榜且净买入 ≥5000万 → 10 分（high，机构/游资强力介入）
    - 上榜且净买入 ≥1000万 → 6 分（mid，游资介入）
    - 上榜且净买入 >0 → 4 分（low，有资金关注）
    - 未上榜/净卖出 → 0 分（none，纯加分不扣分，无信号不虚高）

    设计核心：这是"Bonus"因子，无数据时给 0 而非中档分，避免拖累普通股票。
    """
    vals = STRATEGY_SCORE_VALUES['smart_money']
    if not info or not info.get('on_board'):
        return vals['none']
    net = float(info.get('net_amt') or 0)
    thr = STRATEGY_SCORE_THRESHOLDS['smart_money']
    if net >= thr['net_amt_high']:
        return vals['high']
    if net >= thr['net_amt_mid']:
        return vals['mid']
    if net > 0:
        return vals['low']
    return vals['none']


def calc_stock_score_v2(data: Dict, weights: Dict = None, market_change: float = 0.0,
                        trend_result: Dict = None,
                        fund_flow_data: Optional[Dict] = None,
                        holder_data: Optional[Dict] = None,
                        rps_data: Optional[Dict] = None,
                        fundamental_data: Optional[Dict] = None,
                        smart_money_data: Optional[Dict] = None) -> Dict:
    """使用动态权重的评分函数 V2 (V4.1 融合趋势评分 + 新增主力净流入因子)

    Args:
        data: 股票特征数据（实时行情/日内因子）
        weights: 策略因子权重
        market_change: 大盘涨跌幅，用于根据市场环境动态调整评分阈值
        trend_result: 趋势评分结果（来自 is_up_trend），包含 score(0-100) 等字段。
                      提供后，最终评分 = 50% 日内因子 + 50% 趋势因子
        fund_flow_data: 主力资金流向数据（新增），格式：
                        {'main_net_inflow': float(元), 'main_inflow_ratio': float(%),
                         'circ_mv': float(元)}
                        提供后，新增第9因子 main_capital_inflow 参与评分
        holder_data: 股东人数筹码面数据（新增），格式：
                     {'holder_total_num': int, 'total_num_ratio': float(%),
                      'avg_free_shares': float, 'avg_hold_amt': float, 'end_date': str}
                     提供后，新增第10因子 holder_structure 参与评分（月度数据，从 DB 缓存读取）
    """
    if weights is None:
        weights = load_strategy_factor_weights()

    # 趋势评分（若提供，后续与日内因子混合）
    trend_score = trend_result.get('score', 0) if trend_result else None
    # 趋势分新鲜度校验（2026-10-12）：趋势分来自"扫描时刻"的快照（checkPrice），
    # 若当前价已较扫描时明显下跌，说明趋势信号失真（典型案例：万向德农 9:35 触涨停时
    # 被扫描捕捉到 97.6 分，10:00 已炸板下跌，趋势分不再代表当下），按系数打折，
    # 防止"最强瞬间的快照分"给已走弱的股票背书。
    trend_stale = False
    if trend_score and trend_result:
        try:
            details = trend_result.get('details') or {}
            scan_price = float(details.get('checkPrice') or details.get('latestClose') or 0)
            cur_price = float(data.get('priceRaw') or data.get('price') or 0)
            if scan_price > 0 and cur_price > 0 and cur_price < scan_price * (1 - RECOMMEND_TREND_STALE_DRIFT):
                trend_score = round(trend_score * RECOMMEND_TREND_STALE_FACTOR, 1)
                trend_stale = True
        except (TypeError, ValueError):
            _quiet_swallow('services.strategy.strategy', '<module>')

    outer_ratio = data.get('outerRatio', 50)
    volume_ratio = data.get('volumeRatio', 0)
    turnover_rate = data.get('turnoverRate', 0)
    change_percent = data.get('changePercent', 0)
    weibi = data.get('weibi', 0)
    avg_price_deviation = data.get('avgPriceDeviation', 0)
    amplitude = data.get('amplitude', 0)
    pe = data.get('pe', 0)

    # 主力净流入占比（%）— 无数据时为 None，评分时给 no_data 中档分
    main_inflow_ratio = None
    if fund_flow_data:
        # 优先用已计算好的占比，否则用 main_net_inflow / circ_mv 现算
        if fund_flow_data.get('main_inflow_ratio') is not None:
            main_inflow_ratio = float(fund_flow_data['main_inflow_ratio'])
        elif fund_flow_data.get('main_net_inflow') is not None and fund_flow_data.get('circ_mv'):
            mv = float(fund_flow_data['circ_mv'])
            if mv > 0:
                main_inflow_ratio = float(fund_flow_data['main_net_inflow']) / mv * 100

    # 股东人数筹码面（户数 + 环比变化率%）— 无数据时给 no_data 中档分
    holder_num = None
    holder_ratio = None
    if holder_data:
        if holder_data.get('holder_total_num') is not None:
            holder_num = int(holder_data['holder_total_num'])
        if holder_data.get('total_num_ratio') is not None:
            holder_ratio = float(holder_data['total_num_ratio'])

    # RPS 相对强度（2026-07-16 新增）：个股 RPS 百分位(0~100)，无数据给 no_data 中档分
    rps_value = None
    if rps_data:
        if rps_data.get('rps') is not None:
            try:
                rps_value = float(rps_data['rps'])
            except (TypeError, ValueError):
                rps_value = None

    # 基本面质量（2026-07-16 P1a）：ROE(%) + 归母净利润同比(%)，无数据给 no_data 中档分
    fund_roe = None
    fund_yoy = None
    if fundamental_data:
        if fundamental_data.get('roe') is not None:
            try:
                fund_roe = float(fundamental_data['roe'])
            except (TypeError, ValueError):
                fund_roe = None
        if fundamental_data.get('net_profit_yoy') is not None:
            try:
                fund_yoy = float(fundamental_data['net_profit_yoy'])
            except (TypeError, ValueError):
                fund_yoy = None

    # 聪明钱（2026-07-16 P1b）：龙虎榜净买入等，无信号给 none(0 分，纯加分不拖累)
    sm_info = None
    if smart_money_data:
        sm_info = {
            'on_board': bool(smart_money_data.get('on_board', False)),
            'net_amt': float(smart_money_data.get('net_amt') or 0),
            'appearances': int(smart_money_data.get('appearances') or 0),
        }

    # 基础得分（与原逻辑一致）
    base_scores = {
        'outer_ratio': STRATEGY_SCORE_VALUES['outer_ratio']['high'] if outer_ratio >= STRATEGY_SCORE_THRESHOLDS['outer_ratio']['high'] else STRATEGY_SCORE_VALUES['outer_ratio']['mid'] if outer_ratio >= STRATEGY_SCORE_THRESHOLDS['outer_ratio']['mid'] else STRATEGY_SCORE_VALUES['outer_ratio']['low'],
        'volume_ratio': STRATEGY_SCORE_VALUES['volume_ratio']['high'] if volume_ratio >= STRATEGY_SCORE_THRESHOLDS['volume_ratio']['high'] else STRATEGY_SCORE_VALUES['volume_ratio']['mid'] if volume_ratio >= STRATEGY_SCORE_THRESHOLDS['volume_ratio']['mid'] else STRATEGY_SCORE_VALUES['volume_ratio']['normal'] if volume_ratio >= STRATEGY_SCORE_THRESHOLDS['volume_ratio']['low'] else STRATEGY_SCORE_VALUES['volume_ratio']['low'],
        'turnover_rate': STRATEGY_SCORE_VALUES['turnover_rate']['high'] if (STRATEGY_SCORE_THRESHOLDS['turnover_rate']['high'][0] <= turnover_rate <= STRATEGY_SCORE_THRESHOLDS['turnover_rate']['high'][1]) else STRATEGY_SCORE_VALUES['turnover_rate']['mid'] if (STRATEGY_SCORE_THRESHOLDS['turnover_rate']['mid'][0] <= turnover_rate < STRATEGY_SCORE_THRESHOLDS['turnover_rate']['mid'][1]) else STRATEGY_SCORE_VALUES['turnover_rate']['normal'] if turnover_rate > STRATEGY_SCORE_THRESHOLDS['turnover_rate']['high_penalty'] else STRATEGY_SCORE_VALUES['turnover_rate']['low'],
        'change_percent': STRATEGY_SCORE_VALUES['change_percent']['high'] if change_percent > STRATEGY_SCORE_THRESHOLDS['change_percent']['high'] else STRATEGY_SCORE_VALUES['change_percent']['mid'] if change_percent > STRATEGY_SCORE_THRESHOLDS['change_percent']['mid'] else STRATEGY_SCORE_VALUES['change_percent']['normal'] if change_percent > STRATEGY_SCORE_THRESHOLDS['change_percent']['low'] else STRATEGY_SCORE_VALUES['change_percent']['negative'] if change_percent > STRATEGY_SCORE_THRESHOLDS['change_percent']['negative'] else 0,
        'weibi': STRATEGY_SCORE_VALUES['weibi']['high'] if weibi > STRATEGY_SCORE_THRESHOLDS['weibi']['high'] else STRATEGY_SCORE_VALUES['weibi']['mid'] if weibi >= STRATEGY_SCORE_THRESHOLDS['weibi']['mid'] else STRATEGY_SCORE_VALUES['weibi']['low'] if weibi > STRATEGY_SCORE_THRESHOLDS['weibi']['low'] else STRATEGY_SCORE_VALUES['weibi']['negative'],
        'avg_price_deviation': STRATEGY_SCORE_VALUES['avg_price_deviation']['high'] if avg_price_deviation > STRATEGY_SCORE_THRESHOLDS['avg_price_deviation']['high'] else STRATEGY_SCORE_VALUES['avg_price_deviation']['mid'] if avg_price_deviation > STRATEGY_SCORE_THRESHOLDS['avg_price_deviation']['mid'] else STRATEGY_SCORE_VALUES['avg_price_deviation']['normal'] if avg_price_deviation > STRATEGY_SCORE_THRESHOLDS['avg_price_deviation']['low'] else STRATEGY_SCORE_VALUES['avg_price_deviation']['low'],
        'amplitude': STRATEGY_SCORE_VALUES['amplitude']['high'] if (STRATEGY_SCORE_THRESHOLDS['amplitude']['high'][0] < amplitude <= STRATEGY_SCORE_THRESHOLDS['amplitude']['high'][1]) else STRATEGY_SCORE_VALUES['amplitude']['mid'] if (STRATEGY_SCORE_THRESHOLDS['amplitude']['mid'][0] < amplitude <= STRATEGY_SCORE_THRESHOLDS['amplitude']['mid'][1]) else STRATEGY_SCORE_VALUES['amplitude']['low'],
        # 主力净流入因子（2026-06-30）：无数据给 no_data 中档分，避免拖累总分
        'main_capital_inflow': _score_main_inflow(main_inflow_ratio),
        # 股东人数筹码面因子（2026-07-06）：无数据给 no_data 中档分
        'holder_structure': _score_holder_structure(holder_num, holder_ratio),
        # RPS 相对强度因子（2026-07-16 新增）：无数据给 no_data 中档分
        'rps': _score_rps(rps_value),
        # 基本面质量因子（2026-07-16 P1a）：无数据给 no_data 中档分
        'fundamental': _score_fundamental(fund_roe, fund_yoy),
        # 聪明钱因子（2026-07-16 P1b）：纯加分，无信号给 none(0 分)
        'smart_money': _score_smart_money(sm_info),
    }
    # 2026-07-08 修复：涨停股振幅豁免。涨停股振幅必然>8%（开盘价~昨收→涨停价振幅10%），
    # 当前会被 amplitude > 8 扣到 low=2分，不合理。涨停时振幅≥5%按 high=5 给分。
    if change_percent >= TREND_LIMIT_UP_THRESHOLD and amplitude >= 5:
        base_scores['amplitude'] = STRATEGY_SCORE_VALUES['amplitude']['high']
    if weibi > STRATEGY_WEBI_VERIFY['weibi_high'] and change_percent < 0:
        base_scores['weibi'] = 3
    elif weibi > STRATEGY_WEBI_VERIFY['weibi_high'] and change_percent < STRATEGY_SCORE_THRESHOLDS['change_percent']['negative']:
        base_scores['weibi'] = 2
    elif weibi > STRATEGY_WEBI_VERIFY['weibi_high'] and outer_ratio < STRATEGY_WEBI_VERIFY['outer_ratio_low']:
        base_scores['weibi'] = 4
    elif weibi > STRATEGY_WEBI_VERIFY['weibi_high'] and volume_ratio < STRATEGY_WEBI_VERIFY['volume_ratio_low']:
        base_scores['weibi'] = 4
        
    # ====== 放量出货 / 诱多检测（分级：涨停/非涨停用不同阈值） ======
    # 
    # 核心原则：涨停板本身也可能是诱多出货（尾盘拉板、反复开板对倒、虚假封单），
    # 不能简单豁免。但涨停时的正常封板交易也会产生高量比+外盘≈50%，
    # 所以涨停股需要更高的"异常阈值"来区分真龙头 vs 涨停出货。
    #
    # 涨停股阈值：
    #   - 天量开板（vol>8x 且 outer<45%）→ 出货嫌疑，重罚 -5
    #   - 放量偏弱（vol>5x 且 outer<48%）→ 封板质量欠缺，轻罚 -3
    #   - 温和放量（vol≤5x）→ 正常封板，不罚
    # 非涨停股阈值：
    #   - 放量但外盘不占优（vol>3x 且 outer<50%）→ 诱多出货
    #   - 量比偏高 + 外盘不突出（vol>1.5x 且 outer<55%）→ 对倒嫌疑

    is_limit_up = change_percent >= TREND_LIMIT_UP_THRESHOLD

    if is_limit_up:
        # --- 涨停股：用更高的异常阈值区分封板质量 ---
        if volume_ratio > 8 and outer_ratio < 45:
            # 天量换手 + 卖盘占优：典型的涨停开板出货
            base_scores['outer_ratio'] = max(0, base_scores['outer_ratio'] - 5)
            base_scores['volume_ratio'] = max(0, base_scores['volume_ratio'] - 5)
        elif volume_ratio > 5 and outer_ratio < 48:
            # 放量封板但卖压偏大：封板质量存疑，减半惩罚
            base_scores['outer_ratio'] = max(0, base_scores['outer_ratio'] - 3)
            base_scores['volume_ratio'] = max(0, base_scores['volume_ratio'] - 3)
        # vol ≤ 5x 或 outer ≥ 48%：正常涨停交易特征，不罚
    else:
        # --- 非涨停股：保持原有规则 ---
        # 2026-07-08 优化：放量惩罚阈值从1.5提高到2.0，避免正常活跃交易(1.0-2.0)被误判为对倒
        if outer_ratio < 50 and volume_ratio > 3:
            base_scores['outer_ratio'] = max(0, base_scores['outer_ratio'] - 5)
            base_scores['volume_ratio'] = max(0, base_scores['volume_ratio'] - 5)
        if volume_ratio > 2.0 and outer_ratio < 55:
            base_scores['volume_ratio'] = max(0, base_scores['volume_ratio'] - 5)
            base_scores['outer_ratio'] = max(0, base_scores['outer_ratio'] - 5)
        
    # 2026-06-11 策略优化建议：不再盲目惩罚涨幅，而是区分"强势启动"与"力竭赶顶"
    # 2026-06-11 策略优化建议：拥抱强势龙头股。涨停不代表风险，往往代表次日的高溢价。
    # 涨停质量增强（2026-06-30）：用委比+换手+量比组合代理封板质量
    # 业界共识：封板质量是次日溢价的关键——强力封板次日高开概率高，烂板次日低开概率高
    # 分档：强力封板25 / 优质封板22 / 普通封板18 / 弱封板14 / 烂板8
    # 2026-07-14 修复：收盘后委比数据常归0或失真，涨停股不能简单判为烂板
    # 涨停本身是强势信号，需结合量能判断封板质量
    if change_percent > 9.5:
        if weibi > 95 and 2 <= turnover_rate <= 8 and volume_ratio < 3:
            base_scores['change_percent'] = STRATEGY_SCORE_VALUES['change_percent']['high']  # 强力封板（28分：一字/秒板委比极高压单小，次日高溢价）
        elif weibi > 80 and 2 <= turnover_rate <= 15:
            base_scores['change_percent'] = 25  # 优质封板（2026-07-08 22→25：真强势封板次日高溢价）
        elif weibi > 50 and turnover_rate <= 20:
            base_scores['change_percent'] = 20  # 普通封板（2026-07-08 18→20：封单一般，有换手但未爆量）
        elif weibi >= 0:
            base_scores['change_percent'] = 18  # 收盘委比归0或弱封板，仍给基础涨停分（2026-07-14 15→18）
        else:
            base_scores['change_percent'] = 12  # 烂板/开板（委比为负，封单被砸开；2026-07-14 8→12）
    elif change_percent > 7.0:
        if volume_ratio < 2.5:
            base_scores['change_percent'] = 18
        else:
            base_scores['change_percent'] = 11
    elif change_percent > 3.0:
        if 1.0 <= volume_ratio <= 2.2 and outer_ratio > 56:
            base_scores['change_percent'] = 18
        else:
            base_scores['change_percent'] = 14
    elif change_percent > 0:
        # 2026-08-31 评分优化：缩量上涨扣分（量价背离）。
        # 0<涨幅≤3% 且量比<0.6（明显缩量）= 无量推升，做多动能不足、持续性差，
        # 不给满额涨幅分，避免"无量微涨"混入强势梯队。
        if volume_ratio < 0.6:
            base_scores['change_percent'] = 12
        else:
            base_scores['change_percent'] = 16
    else:
        pass

    # ====== 2026-07-14 修复：涨停股反转惩罚不应因收盘委比归0而误触发 ======
    # 只有真实负委比或天量（量比>8）/低外盘才视为弱封板/烂板，需要额外惩罚
    if change_percent > 9.5:
        # 2026-08-31 评分优化：换手率>20%（天量换手）视为弱板信号。
        # 涨停当日 20% 以上筹码换手 = 大量获利盘/解套盘兑现，次日抛压显著，
        # 在大盘走弱时反转风险高，应与烂板同档处理。
        weak_board = (weibi < 0) or (volume_ratio > 8) or (outer_ratio < 45) or (turnover_rate > 20)
        if weak_board:
            if market_change < -0.5:
                # 大盘显著下跌：涨停股次日反转风险极高，重罚
                reversal_penalty = 10
            elif market_change < 0:
                # 大盘微跌：中等反转风险
                reversal_penalty = 6
            elif market_change < 0.3:
                # 大盘平盘：轻度反转风险
                reversal_penalty = 3
            else:
                # 大盘上涨：涨停股可能延续强势，不罚
                reversal_penalty = 0
            # 真烂板（委比为负且天量）额外加重惩罚
            if weibi < 0 and volume_ratio > 5:
                reversal_penalty += 3
            base_scores['change_percent'] = max(0, base_scores['change_percent'] - reversal_penalty)
        else:
            # 非弱封板：收盘委比归0或温和量能，保留基础涨停分，避免被反转惩罚直接抹零
            base_scores['change_percent'] = max(15, base_scores['change_percent'])

    # 2026-06-11 策略优化建议：大盘上涨时的优选策略
    # 当大盘上涨（market_change > 0）时，优先选择“外盘占比 > 60% 且 量比 < 1.5”的股票（缩量稳步上涨，非对倒放量）。
    if market_change > 0 and outer_ratio > 60 and volume_ratio < 1.5:
        base_scores['outer_ratio'] += 5
        base_scores['volume_ratio'] += 5

    # 2026-06-11 策略优化建议：虚假封单过滤 (委比 100% 陷阱)
    # 误判样本如旭光电子、昊华科技在委比 100% 时实际下跌，说明封单可能是诱多虚假单。
    # 2026-07-08 修复：涨停股豁免此规则——涨停+100%委比恰恰是真强势封板的特征，
    # 不应触发诱多过滤。涨停股已经在 line 185-195 用更严格的"天量开板/封板质量"判定出货嫌疑。
    if weibi > 99 and not is_limit_up:
        # 如果委比接近 100% 但外盘占比并未同步处于高位（>60%），则该委比可信度极低。
        if outer_ratio < 60:
            base_scores['weibi'] = 0
            base_scores['outer_ratio'] = max(0, base_scores['outer_ratio'] - 5)

    # ====== P1-4 主力扫货识别（2026-07-07）======
    # 核心场景：急拉 + 负委比（卖盘被吃光）+ 高外盘 + 温和量能 = 主力扫货
    # 时间无关：上午/午后/尾盘急拉扫货均可命中，关键是组合特征而非发生时刻
    # 例：002384 东山精密 急拉6.79% / 委比-26.67% / 外盘55.7% / 量比1.17 / 换手4.9%
    # 原逻辑仅按委比阈值给 4 分（low），完全漏掉"主力吃光卖盘"的强看涨信号
    if (change_percent >= STRATEGY_MAIN_FORCE_SWEEP['change_percent_min']
        and weibi <= STRATEGY_MAIN_FORCE_SWEEP['weibi_negative_max']
        and outer_ratio >= STRATEGY_MAIN_FORCE_SWEEP['outer_ratio_min']
        and volume_ratio <= STRATEGY_MAIN_FORCE_SWEEP['volume_ratio_max']
        and turnover_rate >= STRATEGY_MAIN_FORCE_SWEEP['turnover_rate_min']):
        base_scores['weibi'] = max(base_scores['weibi'], STRATEGY_MAIN_FORCE_SWEEP['weibi_bonus_score'])
        base_scores['volume_ratio'] = max(base_scores['volume_ratio'], STRATEGY_MAIN_FORCE_SWEEP['volume_ratio_bonus_score'])

    # ====== P1-4 主力控盘识别（2026-07-07）======
    # 核心场景：低量比 + 急拉 + 高换手 + 高外盘 = 主力控盘锁仓拉升
    # 时间无关：任何时段的控盘锁仓拉升均可命中
    # 低量比不代表弱势，可能是主力高度控盘后用少量资金快速拉升
    if (change_percent >= STRATEGY_MAIN_FORCE_CONTROL['change_percent_min']
        and volume_ratio <= STRATEGY_MAIN_FORCE_CONTROL['volume_ratio_max']
        and turnover_rate >= STRATEGY_MAIN_FORCE_CONTROL['turnover_rate_min']
        and outer_ratio >= STRATEGY_MAIN_FORCE_CONTROL['outer_ratio_min']):
        base_scores['volume_ratio'] = max(base_scores['volume_ratio'], STRATEGY_MAIN_FORCE_CONTROL['volume_ratio_bonus_score'])

    cp = abs(change_percent)
    if cp > STRATEGY_PE_FILTER['pe_high'] or (pe > 0 and pe > STRATEGY_PE_FILTER['pe_max']):
        base_scores['position'] = 5
    elif cp < 1 and pe > 0 and pe < 50:
        base_scores['position'] = 15
    else:
        base_scores['position'] = 10

    # 应用动态权重 + 归一化到 100 分（动态计算各因子满分总和，支持因子扩展）
    # 2026-07-08 修复：归一化公式从 sum(max)*avg(w) 改为正确的 sum(max[f]*w[f])
    def _factor_max(f: str) -> float:
        """从 STRATEGY_SCORE_VALUES 提取该因子的最大档位分值"""
        vals = STRATEGY_SCORE_VALUES.get(f, {})
        # 过滤掉非数值的 key（如 'no_data'）后取最大
        numeric_vals = [v for v in vals.values() if isinstance(v, (int, float))]
        return max(numeric_vals) if numeric_vals else 0

    # ====== 修②（2026-11-03，影子）：零样本三因子从归一化分母摘掉 ======
    # rps/fundamental/smart_money 三因子的数据源从未产出过样本（strategy_factor_weights
    # 里 sample_count=0），每只票都吃 no_data 中档分，却占归一化分母 ~29%：
    # 分子 +21×w、分母 +40×w，等效于把所有票的总分系统性压低三成。
    # 摘掉 = 该票这三因子无真实数据时，不进分子（no_data 分也不加）也不进分母；
    # 有真实数据照旧参与。独立开关 STRATEGY_ZERO_SAMPLE_EXCLUDE 默认关（逐字节等于现状）；
    # 影子臂 alt_total 恒算（纯算术零 IO），随 score dict 进 recommendation_batches.stocks_json
    # 留痕，供 20 个交易日后按可成交净期望 + 最深回撤裁决。
    # 注意：alt_total 不含行业中性化后处理（industryAdjust 只改主链 total），对照时已知此口径差。
    _ZERO_SAMPLE_FACTORS = ('rps', 'fundamental', 'smart_money')
    # P0-①（2026-12-27）RPS 门控：数据接上了，但**默认不计入总分**。
    # 影子裁决未达线（44 个配对日：strong 日均超额差 -0.02pp/t=-0.06；
    # strong+shrink +0.63pp/t=+1.45；仅 recommended 子样本 rps>=90 +2.00pp/t=+1.84 仍 <2），
    # 判据线是“差≥0.30pp 且按日 t≥2”——没到就不许改线上推荐。
    # 开关 STRATEGY_RPS_FACTOR_IN_SCORE=True 时 RPS 按权重 1.1 计入总分（**会改变推荐结果**）。
    # 注意：factor_values['rps'] 始终是真实值（落库 + IC 评价用），与是否计入总分无关。
    try:
        from app.cfg_strategy import STRATEGY_RPS_FACTOR_IN_SCORE as _RPS_IN_SCORE
    except Exception:
        _RPS_IN_SCORE = False
    _zs_has_data = {
        'rps': (rps_value is not None) and bool(_RPS_IN_SCORE),
        'fundamental': fund_roe is not None and fund_yoy is not None,
        'smart_money': sm_info is not None,
    }

    def _aggregate(exclude_zero_sample: bool) -> int:
        items = list(base_scores.items())
        if exclude_zero_sample:
            items = [(f, v) for f, v in items
                     if not (f in _ZERO_SAMPLE_FACTORS and not _zs_has_data[f])]
        num = sum(v * weights.get(f, {}).get('weight', 1.0) for f, v in items)
        den = sum(_factor_max(f) * weights.get(f, {}).get('weight', 1.0) for f, _ in items)
        if den > 0:
            num = round(num / den * 100)
        return min(100, max(0, num))

    total = _aggregate(STRATEGY_ZERO_SAMPLE_EXCLUDE)
    alt_intraday = _aggregate(not STRATEGY_ZERO_SAMPLE_EXCLUDE)

    label = ''
    
    # AI回测优化建议规则2: 考虑大盘环境因素，当大盘下跌时降低策略的看涨阈值或增加惩罚
    bull_threshold = STRATEGY_BULL_THRESHOLD
    strong_bull_threshold = STRATEGY_LABEL_THRESHOLDS['strong_bull']
    label_bull_threshold = STRATEGY_LABEL_THRESHOLDS['bull']
    
    if market_change < 0:
        # 2026-07-14 修复：降低大盘下跌惩罚，避免涨停股等强势信号被误标为观望
        # 原公式 min(25, |change*15|) 过于严苛，导致收盘后强势票被系统性压低
        # 新公式：只影响方向预测阈值，标签阈值保持固定，保证用户看到稳定的信号强度
        penalty = min(15, int(abs(market_change) * 8))
        bull_threshold += penalty
        # 标签阈值保持固定（≥70 偏多看涨 / ≥80 强烈看涨），不再随大盘下跌而上调
        # strong_bull_threshold 和 label_bull_threshold 不再 += penalty

    if total >= strong_bull_threshold:
        label = '强烈看涨'
    elif total >= label_bull_threshold:
        label = '偏多看涨'
    elif total >= 45:
        label = '震荡观望'
    elif total >= 30:
        label = '偏空看跌'
    else:
        label = '强烈看跌'

    predict_direction = 'bull' if total >= bull_threshold else 'bear' if total < STRATEGY_BEAR_THRESHOLD else 'neutral'

    # V4.2: 自适应融合趋势评分（权重随大盘状态动态调整），仅当 trend_result 提供时生效
    # 优化（2026-08-03）：原 V4.1 固定 50/50 融合，不适应不同市场状态：
    #   - 牛市（market_change > 0.5%）：趋势延续性强，趋势分权重更高 → 40% 日内 + 60% 趋势
    #   - 熊市（market_change < -0.5%）：趋势信号易被熊市反弹误导，日内分权重更高 → 60% 日内 + 40% 趋势
    #   - 震荡市（-0.5% ~ 0.5%）：两者均重要 → 50/50
    # 另修复：趋势分=0（被强制排除的股票）不应直接 50% 融合拖累日内分，
    #         改为仅取日内分的 70%（轻度折价但不过度惩罚）
    intraday_score = total
    # 死猫反弹门控（2026-10-13）：趋势处于下行区(<TREND_GATE_LOW_SCORE)且当日大涨(≥3%)，
    # 属"下跌中继反弹"，日内动量分(change_percent/outer_ratio等)不可信，融合前打折，
    # 避免反弹股凭单日暴涨在纯日内口径下反超趋势良好股。
    dead_cat_bounce = False

    def _fuse(v_intraday: float) -> int:
        """融合趋势分（主链与影子臂 alt_total 共用同一套口径，2026-11-03 抽出）"""
        nonlocal dead_cat_bounce
        v = v_intraday
        if trend_score is not None:
            if TREND_GATE_ENABLED and 0 < trend_score < TREND_GATE_LOW_SCORE and change_percent >= TREND_GATE_MIN_CHANGE:
                dead_cat_bounce = True
                v = round(v * (1 - DEAD_CAT_BOUNCE_PENALTY))
            if trend_score == 0:
                # 趋势评分=0 意味着股票被强制排除（ST/利空/RSI超买等），
                # 轻度折价而非直接拉到 0
                v = round(v * 0.7)
            else:
                # 自适应权重：根据大盘涨跌幅动态调整
                if market_change > 0.5:
                    trend_weight = 0.6   # 牛市：趋势分更可信
                elif market_change < -0.5:
                    trend_weight = 0.4   # 熊市：日内分更敏感
                else:
                    trend_weight = 0.5   # 震荡：均衡
                v = round(v * (1 - trend_weight) + trend_score * trend_weight)
        return min(100, max(0, v))

    total = _fuse(intraday_score)
    # 影子臂（修②）：摘掉零样本分母后的同一套融合，随 score dict 进批次留痕供对照
    alt_total = _fuse(alt_intraday)
    # 融合后重新判定标签和方向
    if total >= strong_bull_threshold:
        label = '强烈看涨'
    elif total >= label_bull_threshold:
        label = '偏多看涨'
    elif total >= 45:
        label = '震荡观望'
    elif total >= 30:
        label = '偏空看跌'
    else:
        label = '强烈看跌'
    predict_direction = 'bull' if total >= bull_threshold else 'bear' if total < STRATEGY_BEAR_THRESHOLD else 'neutral'

    return {
        'total': total,
        'alt_total': alt_total,           # 修②影子臂：零样本三因子摘分母后的同口径总分
        'label': label,
        'predict_direction': predict_direction,
        'base_scores': base_scores,
        'intraday_score': intraday_score,  # V4.1: 日内原始分
        'trend_score': trend_score,         # V4.1: 趋势分（2026-10-12 起为新鲜度校验后的值）
        'trend_stale': trend_stale,         # 2026-10-12: 趋势分是否因现价低于扫描价被打折
        'dead_cat_bounce': dead_cat_bounce, # 2026-10-13: 是否触发死猫反弹门控（下跌趋势单日大涨被抑制）
        'factor_values': {
            'outer_ratio': outer_ratio,
            'volume_ratio': volume_ratio,
            'turnover_rate': turnover_rate,
            'change_percent': change_percent,
            'weibi': weibi,
            'avg_price_deviation': avg_price_deviation,
            'amplitude': amplitude,
            'main_capital_inflow': main_inflow_ratio,  # : 主力净流入占比(%)，None=无数据
            'holder_structure': {'holder_num': holder_num, 'ratio': holder_ratio},  # : 股东人数+环比%，None=无数据
            'rps': rps_value,  # : RPS 相对强度百分位(0~100)，None=无数据
            'fundamental': {'roe': fund_roe, 'net_profit_yoy': fund_yoy},  # : ROE% + 净利同比%，None=无数据
            'smart_money': sm_info,  # : 聪明钱 {on_board,net_amt,appearances}，None=无信号
        }
    }


def apply_industry_neutralization(stocks: List[Dict], industry_map: Dict[str, str]) -> None:
    """行业中性化：按行业分位数调整 strategy_score.total（原地修改，2026-06-30）

    对 calc_stock_score_v2 输出的 total 做后处理，避免热门行业股票因整体高
    volume_ratio/turnover/change 而集体虚高。trend_score 已有 sector_factor 做环境修正，
    不再叠加，避免双重修正。

    Args:
        stocks: 待评分股票列表，每个元素须含 stock['score']['total'] 和 stock['symbol']。
                score 须是 dict（calc_stock_score_v2 的返回值）。
        industry_map: {symbol_lower: industry_name}，来自 fetch_batch_fund_flow 的 f100 字段。
                      industry 为空字符串归入 '其他'。

    原则：
      - 单行业样本 < STRATEGY_INDUSTRY_NEUTRAL_MIN_SAMPLE(5) → 跳过（统计无意义）
      - 行业内总分 ≥ P80 → +STRATEGY_INDUSTRY_P80_BONUS(2)
      - 行业内总分 ≤ P20 → +STRATEGY_INDUSTRY_P20_PENALTY(-2)
      - 中间不动
      - 原地写回 stock['score']['total']（钳制 0-100），并记录 stock['score']['industryAdjust']
    """
    if not STRATEGY_INDUSTRY_NEUTRALIZATION_ENABLED or not stocks or not industry_map:
        # 未启用或无行业数据：所有 stock 标记 industryAdjust=0，保持一致性
        for s in stocks:
            if isinstance(s.get('score'), dict):
                s['score']['industryAdjust'] = 0
        return

    # 1. 按 industry 分组收集 (stock_ref, total)
    groups: Dict[str, List[Dict]] = {}
    for s in stocks:
        if not isinstance(s.get('score'), dict):
            continue
        sym = (s.get('symbol') or '').lower()
        ind = industry_map.get(sym, '') or '其他'
        if not ind:
            ind = '其他'
        groups.setdefault(ind, []).append(s)

    # 2. 每个行业计算 p20/p80 并调整
    for ind, members in groups.items():
        # 默认 industryAdjust=0
        for m in members:
            m['score']['industryAdjust'] = 0
        if len(members) < STRATEGY_INDUSTRY_NEUTRAL_MIN_SAMPLE:
            continue  # 样本不足，不调整
        totals = sorted(m['score']['total'] for m in members)
        # 分位数：用线性插值近似（index = pct × (n-1)）
        n = len(totals)
        def _quantile(p: float) -> float:
            if n == 1:
                return totals[0]
            pos = p * (n - 1)
            lo = int(pos)
            hi = min(lo + 1, n - 1)
            frac = pos - lo
            return totals[lo] * (1 - frac) + totals[hi] * frac
        p20 = _quantile(0.20)
        p80 = _quantile(0.80)
        for m in members:
            t = m['score']['total']
            if t >= p80:
                adj = STRATEGY_INDUSTRY_P80_BONUS
            elif t <= p20:
                adj = STRATEGY_INDUSTRY_P20_PENALTY
            else:
                adj = 0
            m['score']['industryAdjust'] = adj
            m['score']['total'] = max(0, min(100, t + adj))


# ========== P0-②（2026-12-27）锚定交易日 + 次日取数口径 ==================
# 三个帮子：
#  1) 锚定交易日：非交易日（周六/节假日的手工批次）用的是
#     **上一个交易日的收盘快照**，它们的“次日”实际是锚定交易日的下一个交易日。
#     不归一的后果：同一批收盘预测会被当成三个（周五/周六/周日）截面日重复计入 IC。
#  2) 停牌不编数：锚定日是交易日、但这票当天没有 bar（停牌/日K未同步）时，
#     旧实现会退到“最后一根 ≤ 预测日”再取下一根，算出来的是**跨 2 日甚至跨 12 日**的涨跌，
#     却被当成“次日涨跌”写进准确率、IC 与权重学习。
#  3) 日期间隔上限：次日 bar 与锚定日隔开太久（长期停牌）不是“次日”。

_ANCHOR_CACHE = {}


def _is_trading_day_str(d: str) -> bool:
    """是否 A 股交易日。交易日历只覆盖 2026 年，其余年份按工作日近似。"""
    if not d:
        return False
    if d in _ANCHOR_CACHE:
        return _ANCHOR_CACHE[d]
    ok = False
    try:
        from services.data.trading_calendar import is_trading_day
        ok = bool(is_trading_day(d))
    except Exception:
        _quiet_swallow('services.strategy.strategy', '<module>')
        try:
            from datetime import datetime as _dt
            ok = _dt.strptime(str(d)[:10], '%Y-%m-%d').weekday() < 5
        except Exception:
            ok = False
    _ANCHOR_CACHE[d] = ok
    return ok


def _predict_anchor_date(pred_date: str) -> str:
    """预测日的“锚定交易日”：交易日就是它本身，非交易日向前找最近的交易日。"""
    if not pred_date:
        return pred_date
    if _is_trading_day_str(pred_date):
        return pred_date
    try:
        from datetime import datetime as _dt, timedelta as _td
        d = _dt.strptime(str(pred_date)[:10], '%Y-%m-%d').date()
        for i in range(1, 15):
            cand = (d - _td(days=i)).isoformat()
            if _is_trading_day_str(cand):
                return cand
    except Exception:
        _quiet_swallow('services.strategy.strategy', '<module>')
    return pred_date


def _cal_gap_days(d1: str, d2: str) -> int:
    """两个 'YYYY-MM-DD' 之间的自然日天数（d2 - d1）；解析失败返回 999（当“间隔过大”处理）。"""
    try:
        from datetime import datetime as _dt
        a = _dt.strptime(str(d1)[:10], '%Y-%m-%d').date()
        b = _dt.strptime(str(d2)[:10], '%Y-%m-%d').date()
        return (b - a).days
    except Exception:
        return 999


def _next_day_change_from_series(kline, pred_date: str):
    """纯函数：从 K 线序列算“锚定交易日 → 次日”的涨跌幅。

    返回 (value, reason)：
      value 非 None → 涨跌幅(%)，reason 为 ''；
      value 为 None → 取不到，原因：
        'no_bar'    序列里连锚定日都没有；
        'suspended' 锚定日是交易日但这票当天没有 bar（停牌 / 日K未同步）→ **不编数**；
        'no_next'   次日 bar 还没进库（当天 15:20 核验的常态，留待补验）；
        'gap'       次日 bar 与锚定日相隔超过上限（长期停牌，不是“次日”）。
    """
    try:
        from app.cfg_strategy import STRATEGY_PREDICT_NEXT_GAP_MAX_DAYS as _GAP_MAX
    except Exception:
        _GAP_MAX = 10
    anchor = _predict_anchor_date(pred_date)
    base_idx = -1
    for i, k in enumerate(kline):
        if k[0] == anchor:
            base_idx = i
            break
    if base_idx < 0:
        for i, k in enumerate(kline):
            if k[0] <= anchor:
                base_idx = i
            else:
                break
        if base_idx < 0:
            return None, 'no_bar'
        if kline[base_idx][0] != anchor and _is_trading_day_str(anchor):
            # 锚定日是交易日、这票当天没有 bar → 停牌或日K未同步，不编跨日数
            return None, 'suspended'
    if base_idx + 1 >= len(kline):
        return None, 'no_next'
    nxt = kline[base_idx + 1]
    try:
        if _cal_gap_days(kline[base_idx][0], nxt[0]) > int(_GAP_MAX):
            return None, 'gap'
    except Exception:
        _quiet_swallow('services.strategy.strategy', '<module>')
    try:
        base_close = float(kline[base_idx][2])
        next_close = float(nxt[2])
    except (TypeError, ValueError):
        return None, 'no_bar'
    if base_close <= 0:
        return None, 'no_bar'
    return round((next_close - base_close) / base_close * 100, 2), ''


async def _get_next_day_change_from_kline(symbol: str, pred_date: str) -> Optional[float]:
    """从K线数据获取预测日次日的涨跌幅（P0-② 2026-12-27 重写 bar 选取口径）

    口径：
      · 次日 ＝ **严格晚于锚定交易日的第一根 bar**；
      · 锚定交易日 ＝ 预测日是交易日就用它，否则向前找最近的交易日（周六批 → 周五收盘批）；
      · 预测日是交易日但该票当天没有 bar（停牌/日K未同步）→ 不编数，返回 None；
      · 次日 bar 与锚定日间隔 > STRATEGY_PREDICT_NEXT_GAP_MAX_DAYS（默认 10 天，覆盖国庆长假）→ 长期停牌，返回 None。

    返回 None 的含义是“这条暂时核不了”（调用方本来就会跳过），
    **不再拿跨日涨跌冒充“次日”**。
    """
    try:
        kline = None
        if str(symbol).lower() == 'sh000001':
            # 2026-12-01：大盘历史序列改读 index_daily（本地缺预测日则回退外部）。
            # 实时现价类调用方不在这里，不会被切成滞后一天的判据。
            try:
                from services.data import index_daily as _idx
                kline = _idx.get_kline_tencent_format('sh000001', 700,
                                                      as_of=pred_date)
            except Exception as _le:
                print(f'  [补验] 本地指数日K不可用，回退外部 {symbol}: '
                      f'{type(_le).__name__}: {_le}')
                kline = None
        else:
            try:
                from services.data.kline_history import get_engine
                kline = get_engine().get_kline_tencent_format(symbol.lower(), 640)
            except Exception as _le:
                print(f'  [补验] 本地日K不可用，回退外部 {symbol}: '
                      f'{type(_le).__name__}: {_le}')
                kline = None
        if not kline or len(kline) < 2:
            kline = await get_kline_data(symbol.lower())
        if not kline or len(kline) < 2:
            return None
        # 2026-11-23：本地只留最近 N 根，预测日可能早于最早一根。此时本地
        # 算不出“次日”，必须回退外部拿更长历史，不能硬拿最早一根冒充。
        if kline and pred_date < kline[0][0]:
            kline = await get_kline_data(symbol.lower())
            if not kline or len(kline) < 2:
                return None

        val, reason = _next_day_change_from_series(kline, pred_date)
        if val is None and reason == 'suspended':
            # 本地日K可能还没同步到锚定日（盘后同步在 18:15），再试一次外部源
            try:
                ext = await get_kline_data(symbol.lower())
            except Exception:
                ext = None
            if ext and len(ext) >= 2:
                val2, _r2 = _next_day_change_from_series(ext, pred_date)
                if val2 is not None:
                    val = val2
        return val
    except Exception as e:
        print(f'  [补验] K线获取失败 {symbol}: {e}')
        return None



def _rec_verify_use_kline() -> bool:
    """预测验证走哪个口径取"次日涨跌"（2026-11-03 修①，覆盖表 `rec_verify_use_kline` 热改）。

    True（默认）＝与补验路径同一口径：从 K 线取"严格晚于预测日的第一根"算次日涨跌。
    False＝回到改造前的实时行情口径（`actual_change_map`），逐字节等于旧行为。

    为什么要换：旧口径取的是**调用那一刻**的实时涨跌。15:20 定时跑没问题；但这个函数还有
    一个 `POST /api/strategy/backtest`（"手动触发回测验证"）的直接入口，**没有交易日守卫**，
    周末/节假日或非次日时段再调一次时，腾讯的 changePercent 仍是上一个交易日的，于是把
    "预测日自己"的涨跌写成了"次日"涨跌。实测 2410 条已验证记录里 **167 条（6.9%）对不上
    "次日收盘"**：93 条等于预测日自己当天的涨跌（集中在周五的 predict_date：06-05/06-26/
    07-03/07-17），35 条与前后任何一根都对不上（盘中快照值），39 条跨多根歧义（平盘/窄幅）。
    这些行同时喂给准确率统计与因子权重学习，是"分数与收益脱节"里最不该有的那部分噪声。
    判据自测 `analysis_out/verify_kline_selftest.py`。
    """
    try:
        from services.support import app_settings
        if 'rec_verify_use_kline' in [s['key'] for s in app_settings.SPEC]:
            return bool(app_settings.value('rec_verify_use_kline'))
    except Exception:
        _quiet_swallow('services.strategy.strategy', '<module>')
    import app.config as _cfg
    return bool(getattr(_cfg, 'REC_VERIFY_USE_KLINE', True))


# ========== P0-②（2026-12-27）回测报告口径：按锚定交易日聚合 + 每次都刷新 ==========
def _anchor_dedup_enabled() -> bool:
    """是否按 (锚定交易日, symbol) 去重（cfg STRATEGY_PREDICT_ANCHOR_DEDUP，默认 True）。"""
    try:
        from app.cfg_strategy import STRATEGY_PREDICT_ANCHOR_DEDUP
        return bool(STRATEGY_PREDICT_ANCHOR_DEDUP)
    except Exception:
        return True


def _aggregate_report_rows(cursor, report_date: str) -> Dict:
    """按锚定交易日聚合某日的已核验预测行（回测报告的唯一口径）。

    用 COALESCE(anchor_date, predict_date) 而不是 predict_date：周六/周日批次是“周五收盘的预测”，
    归到周五计数，不再同时算进周五、周六、周日三个截面日（重复计入 IC）。

    复查修正（2026-12-27）：原来只按日期过滤、**没按 symbol 去重** —— 周末批次与周五那批
    是同一份收盘预测，实测 2026-12-18 锚定日 18 行 / 16 只票（2 只票重复计 2 次），
    与 IC 侧 dedupe_by_anchor 口径不一致。现在同一 (锚定日, symbol) 只保留 predict_date 最新的一行。
    """
    cursor.execute(
        "SELECT * FROM strategy_predict_records "
        "WHERE verified = 1 AND COALESCE(anchor_date, predict_date) = ?",
        (report_date,))
    rows = [dict(r) for r in cursor.fetchall()]
    if _anchor_dedup_enabled() and rows:
        try:
            from services.strategy.factor_ic import dedupe_by_anchor
            rows = dedupe_by_anchor(rows)
        except Exception:
            _quiet_swallow('services.strategy.strategy', '_aggregate_report_rows')
    correct = sum(1 for r in rows if r['is_correct'] == 1)
    bull_rows = [r for r in rows if r['predict_direction'] == 'bull']
    bear_rows = [r for r in rows if r['predict_direction'] == 'bear']
    bull_correct = sum(1 for r in bull_rows if r['is_correct'] == 1)
    bear_correct = sum(1 for r in bear_rows if r['is_correct'] == 1)
    bull_misjudge = []
    bear_misjudge = []
    for r in rows:
        if r['is_correct'] == 1:
            continue
        item = {
            'symbol': r['symbol'],
            'name': r['name'],
            'score': r['score'],
            'predict_change': float(r['change_percent']),
            'actual_change': float(r['actual_change']),
            'outer_ratio': float(r['outer_ratio']),
            'volume_ratio': float(r['volume_ratio']),
            'weibi': float(r['weibi']),
        }
        if r['predict_direction'] == 'bull':
            bull_misjudge.append(item)
        else:
            bear_misjudge.append(item)
    return {
        'rows': rows,
        'total': len(rows),
        'correct': correct,
        'accuracy': round(correct / len(rows) * 100, 2) if rows else 0,
        'bull_total': len(bull_rows),
        'bull_accuracy': round(bull_correct / len(bull_rows) * 100, 2) if bull_rows else 0,
        'bear_total': len(bear_rows),
        'bear_accuracy': round(bear_correct / len(bear_rows) * 100, 2) if bear_rows else 0,
        'bull_misjudge': bull_misjudge,
        'bear_misjudge': bear_misjudge,
    }


def _write_backtest_report(cursor, conn, report_date: str, market_change: float,
                            misjudge_analysis, weight_adjustments) -> Dict:
    """写/刷 strategy_backtest_reports（幂等：同一天反复调用 = 刷新成最新口径）。"""
    agg = _aggregate_report_rows(cursor, report_date)
    import json as _json
    _wa = (weight_adjustments if isinstance(weight_adjustments, str)
           else _json.dumps(weight_adjustments or [], ensure_ascii=False))
    _sql = ("INSERT OR REPLACE INTO strategy_backtest_reports "
            "(backtest_date, market_change, total_predictions, correct_count, accuracy, "
            "bull_accuracy, bear_accuracy, bull_misjudge_count, bear_misjudge_count, "
            "misjudge_analysis, weight_adjustments) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)")
    cursor.execute(
        _sql,
        (report_date, market_change, agg['total'], agg['correct'], agg['accuracy'],
         agg['bull_accuracy'], agg['bear_accuracy'],
         len(agg['bull_misjudge']), len(agg['bear_misjudge']),
         _json.dumps(misjudge_analysis, ensure_ascii=False), _wa))
    conn.commit()
    return agg


def backfill_anchor_dates(cursor) -> int:
    """把已有行的 anchor_date 补齐（幂等）。

    历史行里的非交易日批次（周六/周日手工运行）原本没有 anchor_date，
    补齐后评价口径（报告/IC）就能把它们归到锚定交易日，不再重复计数。
    """
    cursor.execute('SELECT DISTINCT predict_date FROM strategy_predict_records WHERE anchor_date IS NULL')
    dates = [r['predict_date'] for r in cursor.fetchall()]
    if not dates:
        return 0
    n = 0
    for d in dates:
        cursor.execute(
            'UPDATE strategy_predict_records SET anchor_date = ? '
            'WHERE predict_date = ? AND anchor_date IS NULL',
            (_predict_anchor_date(d), d))
        n += 1
    return n



async def backtest_yesterday_predictions() -> Dict:
    """回溯验证未验证的预测，计算准确率，调整权重
    
    优先回测最近一个交易日的预测，同时补验所有历史未验证的预测。
    """
    try:
        today = date.today()
        # 确定最近一个交易日（跳过周末）
        if today.weekday() == 0:  # 周一 → 回测上周五
            latest_trading_day = (today - timedelta(days=3))
        elif today.weekday() == 6:  # 周日 → 回测上周五
            latest_trading_day = (today - timedelta(days=2))
        elif today.weekday() == 5:  # 周六 → 回测上周五
            latest_trading_day = (today - timedelta(days=1))
        else:
            latest_trading_day = (today - timedelta(days=1))
        
        yesterday = latest_trading_day.isoformat()

        conn = get_db_conn(wait_for_lock=True)
        cursor = conn.cursor()

        # P0-②（2026-12-27）：把历史行的 anchor_date 补齐（幂等）——
        # 非交易日批次（周六/周日手工运行）归到锚定交易日，
        # 评价口径（报告/IC）才有统一的“锚定交易日”。
        _anchored = backfill_anchor_dates(cursor)
        if _anchored:
            conn.commit()
            print(f'[回测] 补齐 {_anchored} 个日期的 anchor_date'
                  f'（非交易日批次归到锚定交易日）')

        # 先补验所有历史未验证的预测（非今日）
        from datetime import datetime as _dt
        today_str = today.isoformat()
        cursor.execute(
            'SELECT DISTINCT predict_date FROM strategy_predict_records WHERE verified = 0 AND predict_date < ? ORDER BY predict_date',
            (today_str,)
        )
        unverified_dates = [row['predict_date'] for row in cursor.fetchall()]
        
        backfilled_count = 0
        for ud in unverified_dates:
            if ud == yesterday:
                continue  # 昨天的在主流程中处理
            # 跳过周末：周六/周日不生成回测报告（但仍验证预测记录）
            try:
                ud_weekday = _dt.strptime(ud, '%Y-%m-%d').weekday()
            except Exception:
                ud_weekday = 0
            is_weekend = ud_weekday >= 5
            
            cursor.execute(
                'SELECT * FROM strategy_predict_records WHERE predict_date = ? AND verified = 0',
                (ud,)
            )
            old_preds = cursor.fetchall()
            for pred in old_preds:
                try:
                    # 2026-07-08 修复：用K线数据获取预测日次日的涨跌幅
                    # 原代码用 fetch_stock_data 获取今天的实时涨跌，对历史预测完全错误
                    actual_change = await _get_next_day_change_from_kline(pred['symbol'], ud)
                    if actual_change is None:
                        continue
                    actual_dir = 'bull' if actual_change > 0 else 'bear' if actual_change < 0 else 'neutral'
                    is_correct = pred['predict_direction'] == actual_dir
                    cursor.execute(
                        '''UPDATE strategy_predict_records
                           SET verified=1, actual_change=?, actual_direction=?, is_correct=?,
                               anchor_date=?
                           WHERE predict_date=? AND symbol=?''',
                        (actual_change, actual_dir, 1 if is_correct else 0,
                         _predict_anchor_date(ud), ud, pred['symbol'])
                    )
                    # 锁外等待（2026-11-03）：写完这条立刻提交，把 WAL 写锁交还出去。
                    # 原来整个补验循环共用一个事务：第一条 UPDATE 起就一直持锁，而循环里
                    # 每只票还要 await 一次 _get_next_day_change_from_kline（外部源拿不到时
                    # 一等都是几十秒）。实测 2026-11-03 16:51:08 的"定时任务自愈"补跑把
                    # server/gupiao.db 的写锁连续占了 1 小时以上——gupiao.db-wal 停在
                    # 16:22:25 之后没再前进，全库写排队 busy_timeout=30000 超时，
                    # 页面请求出现 8~30 秒抖动甚至直接超时。
                    conn.commit()
                    backfilled_count += 1
                except Exception:
                    continue
            
            if is_weekend:
                # 周末不单独生成回测报告（P0-②：周末批次的行归到锚定交易日那份）
                print(f'[回测] 跳过周末日期 {ud}（不单独生成回测报告，行归到锚定交易日）')

            # 为补验日期生成/刷新回测报告
            # P0-②（2026-12-27）：报告必须**刷新**，不能只在“不存在时”建。
            # 旧逻辑的坑：报告是在“次日 bar 还没进库”那一刻建的（那一刻一行都核验不了，
            # 于是 total_predictions=0）；等数据到齐后补验把行核验了，报告却因为“已存在”再也不更新 →
            # 实测 2026-11-24~12-24 连续 27 份报告恒为 0/accuracy=0，而同日期已核验行有 4~41 条。
            report_date = _predict_anchor_date(ud)
            agg = _aggregate_report_rows(cursor, report_date)
            if agg['total']:
                # 调用分析函数生成误判分析
                # 2026-07-08 修复：用K线获取补验日次日的大盘涨跌，而非今天的实时数据
                ud_market_change = 0.0
                try:
                    idx_change = await _get_next_day_change_from_kline('sh000001', ud)
                    if idx_change is not None:
                        ud_market_change = idx_change
                except Exception:
                    _quiet_swallow('services.strategy.strategy', '<module>')
                weights_bk = load_strategy_factor_weights()
                misjudge_analysis = await _analyze_misjudgments(agg['bull_misjudge'],
                                                                agg['bear_misjudge'],
                                                                ud_market_change, weights_bk)
                _write_backtest_report(cursor, conn, report_date, ud_market_change,
                                       misjudge_analysis, [])
        
        if backfilled_count > 0:
            print(f'[回测] 补验了 {backfilled_count} 条历史未验证预测（日期：{", ".join(unverified_dates)}）')
            conn.commit()

        # 获取最近交易日（按锚定交易日）未验证的预测
        # 复查修正（2026-12-27）：原来按 predict_date = yesterday 取，周末批次（周六/周日跑的，
        # 锚定到周五）会漏掉；现在统一按 COALESCE(anchor_date, predict_date) 取。
        _anchor_today = _predict_anchor_date(yesterday)
        cursor.execute(
            'SELECT * FROM strategy_predict_records '
            'WHERE COALESCE(anchor_date, predict_date) = ? AND verified = 0',
            (_anchor_today,)
        )
        predictions = cursor.fetchall()

        if not predictions:
            # 没有未验证的预测：
            # P0-②（2026-12-27）不再直接 return——旧逻辑在这里直接返回，
            # 那会让“建在数据到齐之前的 0 报告”永远刷不回来。
            # 现在统一走下面的“按锚定交易日的全部已核验行聚合”口径。
            cursor.execute(
                'SELECT id FROM strategy_backtest_reports WHERE backtest_date = ?',
                (_anchor_today,)
            )
            existing = cursor.fetchone()
            if existing:
                print(f'[回测] {_anchor_today} 无待验证预测，按已核验行刷新报告')

            # 从已验证预测继续（同样按锚定交易日取，含周末批次）
            cursor.execute(
                'SELECT * FROM strategy_predict_records '
                'WHERE COALESCE(anchor_date, predict_date) = ? AND verified = 1',
                (_anchor_today,)
            )
            predictions = cursor.fetchall()
            if not predictions:
                conn.close()
                return {'date': yesterday, 'message': '无待验证的预测记录', 'backfilled': backfilled_count}

        # 获取昨日大盘涨跌
        market_change = 0.0
        try:
            idx_data = await fetch_stock_data('sh000001')
            if idx_data:
                market_change = idx_data.get('parsed', {}).get('changePercent', 0)
        except Exception:
            _quiet_swallow('services.strategy.strategy', '<module>')

        # 性能优化（2026-07-02）：收集所有未验证的 symbols，一次性批量拉取行情（消除 N+1）
        # 修①（2026-11-03）：默认口径改成"K 线次日"，此时**不再拉这批实时行情**（省一次全量请求）；
        # 开关关掉时下面的批量拉取与改造前完全一致。
        _verify_kline = _rec_verify_use_kline()
        unverified_preds = [p for p in predictions if not (p['verified'] and p['actual_change'] is not None)]
        unverified_symbols = list({p['symbol'] for p in unverified_preds})
        actual_change_map: Dict[str, float] = {}
        if unverified_symbols and not _verify_kline:
            # 分批拉取（每批最多100只）
            _b_size = 100
            async def _fetch_batch(syms):
                try:
                    _raw = await fetch_with_retry(','.join(syms))
                    return parse_tencent_batch_data(_raw)
                except Exception as e:
                    print(f'  [回测] 批量拉取失败({len(syms)}只): {e}')
                    return []
            _b_tasks = [
                _fetch_batch(unverified_symbols[i:i + _b_size])
                for i in range(0, len(unverified_symbols), _b_size)
            ]
            _b_results = await asyncio.gather(*_b_tasks, return_exceptions=True)
            for r in _b_results:
                if isinstance(r, Exception) or not r:
                    continue
                for s in r:
                    sym = s.get('symbol', '').lower()
                    if sym:
                        actual_change_map[sym] = s.get('changePercent', 0)

            # 兜底（2026-07-03 修复）：如果批量拉取后 map 为空（如非交易时间被 except 吞掉），
            # 降级为单只串行拉取，确保 0% 准确率 bug 不再出现
            if not actual_change_map and unverified_symbols:
                print(f'  [回测] 批量拉取返回空，降级为单只串行拉取({len(unverified_symbols)}只)...')
                for sym in unverified_symbols:
                    try:
                        _raw = await fetch_with_retry(sym)
                        _parsed = parse_tencent_batch_data(_raw)
                        if _parsed:
                            actual_change_map[_parsed[0]['symbol'].lower()] = _parsed[0].get('changePercent', 0)
                    except Exception:
                        _quiet_swallow('services.strategy.strategy', '<module>')
                print(f'  [回测] 降级拉取完成，actual_change_map 填充 {len(actual_change_map)} 条')

        # 逐个验证（用 actual_change_map 替代 N+1 await）
        # 2026-07-08 修复：accuracy 分母使用实际验证数(bull_total)而非全部预测数(total_count)
        # 原代码 total_count = len(predictions) 包含行情拉取失败被 continue 跳过的记录
        # 导致 accuracy 被系统性拉低
        correct_count = 0
        verified_count = 0  # 实际验证的预测数（替代 total_count 作为分母）
        bull_correct = 0
        bull_total = 0
        bull_misjudge = []
        # 2026-07-14：补充 bear 计数（保持与原硬编码 0 一致 — 暂未按 predict_dir 分桶，避免改动既有 bull_accuracy 语义）
        bear_correct = 0
        bear_total = 0
        bear_misjudge = []

        for pred in predictions:
            symbol = pred['symbol']
            predict_dir = pred['predict_direction']
            # 复查修正（2026-12-27）：predictions 现在按锚定交易日取，行自身的 predict_date
            # 可能是周末批次（与 yesterday 不同）→ 取次日与 UPDATE 必须用行自己的 predict_date。
            _row_pd = pred['predict_date'] or yesterday
            
            if pred['verified'] and pred['actual_change'] is not None:
                actual_change = float(pred['actual_change'])
                actual_dir = pred['actual_direction'] if pred['actual_direction'] else ('bull' if actual_change > 0 else 'bear' if actual_change < 0 else 'neutral')
                is_correct = bool(pred['is_correct'])
            else:
                if _verify_kline:
                    # 修①：与补验路径同一口径（K 线里严格晚于预测日的第一根）。
                    # 取不到就**不写**，留给下一轮或补验——绝不拿"当天/盘中快照"冒充次日收盘。
                    # 代价：这里恢复成逐只 await（每只命中当天 kline_cache，日预测 ≤29 条），
                    # 换掉的是 2026-07-02 那次为省请求做的批量实时行情。
                    actual_change = await _get_next_day_change_from_kline(symbol, _row_pd)
                    if actual_change is None or actual_change == 0:
                        continue
                else:
                    # 性能优化（2026-07-02）：从 actual_change_map 取值，不再 N+1 await
                    actual_change = actual_change_map.get(symbol.lower(), 0)
                    # 2026-07-08 修复：停牌/零涨跌的股票也跳过（changePercent=0 几乎一定是数据异常）
                    if symbol.lower() not in actual_change_map or actual_change == 0:
                        continue  # 拉取失败或停牌的跳过

                actual_dir = 'bull' if actual_change > 0 else 'bear' if actual_change < 0 else 'neutral'
                is_correct = predict_dir == actual_dir

                cursor.execute(
                    '''UPDATE strategy_predict_records
                       SET verified=1, actual_change=?, actual_direction=?, is_correct=?,
                           anchor_date=?
                       WHERE predict_date=? AND symbol=?''',
                    (actual_change, actual_dir, 1 if is_correct else 0,
                     _predict_anchor_date(_row_pd), _row_pd, symbol)
                )
                # 同上：修①（2026-11-03）之后这里也变成逐只 await K 线，写完即提交，
                # 别让日预测这 ≤29 条全部压在同一个持锁事务里
                conn.commit()

            verified_count += 1
            if is_correct:
                correct_count += 1

            bull_total += 1
            if is_correct:
                bull_correct += 1
            else:
                bull_misjudge.append({
                    'symbol': symbol, 'name': pred['name'],
                    'score': pred['score'], 'predict_change': float(pred['change_percent']),
                    'actual_change': actual_change,
                    'outer_ratio': float(pred['outer_ratio']),
                    'volume_ratio': float(pred['volume_ratio']),
                    'weibi': float(pred['weibi']),
                })

        conn.commit()

        # 计算各因子准确率并调整权重
        weights = load_strategy_factor_weights()
        weight_adjustments = _adjust_weights(predictions, weights, cursor)

        # P1-④（2026-12-27）：权重学习影子——**滞后一天 A/B 对照**。
        # 训练集只用 anchor_date 严格早于本次锚定日的行（不含当天），评估集就是本次锚定日的行；
        # 同一批行分别用「表里现权重」和「滞后一天学出的候选权重」各打一次分，比方向命中率。
        # **只写影子表 strategy_weight_learning_shadow，绝不碰 strategy_factor_weights**。
        try:
            from services.strategy.weight_shadow import (lag1_compare as _ws_cmp,
                                                      load_rows as _ws_rows,
                                                      write_shadow as _ws_write)
            _ws_frozen = load_strategy_factor_weights()
            _ws_res = _ws_cmp(_ws_rows(days=60), _predict_anchor_date(yesterday), _ws_frozen)
            if _ws_res.get('factors'):
                _ws_n = _ws_write(conn, _ws_res)
                print(f'[回测][权重影子] 滞后一天对照：{_ws_res["note"]}（落 {_ws_n} 行）')
        except Exception:
            _quiet_swallow('services.strategy.strategy', 'weight_shadow')

        # 保存更新后的权重
        # 2026-11-24 用户拍板翻 True（cfg_strategy.py:398）：**权重学习现在是开着的**，
        # auto_optimizer 持续改写线上 13 因子权重（最近一次 2026-12-25 15:20:06）。
        # 下面这个分支保留：关掉时只算调整明细、写进回测报告供对照，不落库。
        # P1-④（2026-12-27）新增**滞后一天 A/B 影子对照**（weight_shadow.py），
        # 用来量"开着到底有没有用"，只写影子表，不改变这个开关。
        if FACTOR_WEIGHT_LEARNING_ENABLED:
            save_strategy_factor_weights(weights)
        else:
            for _a in weight_adjustments:
                _a['applied'] = False
            _moved = sum(1 for _a in weight_adjustments if _a.get('action') != 'keep')
            print(f'[回测] 权重学习=影子：{_moved}/{len(weight_adjustments)} 个因子本应调整，'
                  f'未写入 strategy_factor_weights（FACTOR_WEIGHT_LEARNING_ENABLED=False）')

        # P0-②（2026-12-27）：报告口径改成“该锚定交易日的全部已核验行”，
        # 不再是“本次循环核了几条”，并且**每次都刷新**（INSERT OR REPLACE）。
        # 旧口径的坑：报告是在“次日 bar 还没进库”那一刻写的（那一刻一行都核不了 → total=0），
        # 数据到齐后补验把行核验了，报告却因为“已存在”再也不更新 →
        # 实测 2026-11-24~12-24 连续 27 份报告恒为 0/accuracy=0，而同日期已核验行有 4~41 条。
        report_date = _predict_anchor_date(yesterday)
        agg = _aggregate_report_rows(cursor, report_date)
        verified_count = agg['total']
        correct_count = agg['correct']
        accuracy = agg['accuracy']
        bull_accuracy = agg['bull_accuracy']
        bear_accuracy = agg['bear_accuracy']
        bull_misjudge = agg['bull_misjudge']
        bear_misjudge = agg['bear_misjudge']

        # 生成误判分析（与报告同一套聚合口径）
        misjudge_analysis = await _analyze_misjudgments(bull_misjudge, bear_misjudge,
                                                        market_change, weights)

        # 保存回测报告（同一天反复调用 = 刷新成最新口径）
        _write_backtest_report(cursor, conn, report_date, market_change,
                               misjudge_analysis, weight_adjustments)

        # P0-②：补刷历史报告——两类都要重算（幂等，改完不再命中）：
        #  ① 报告建在数据到齐之前（total_predictions=0，补验后没人回刷）；
        #  ② 口径升级后与现存行对不上（按锚定交易日聚合 + 按 symbol 去重，实测 12-18 报告
        #     18 行 vs 去重后 16 只票；旧口径下周末批次与周五批次被重复计数）。
        try:
            cursor.execute(
                "SELECT backtest_date, total_predictions, weight_adjustments "
                "FROM strategy_backtest_reports ORDER BY backtest_date")
            all_reports = cursor.fetchall()[:300]
        except Exception:
            all_reports = []
        repaired = 0
        for zr in all_reports:
            zd = zr['backtest_date']
            z_agg = _aggregate_report_rows(cursor, zd)
            if not z_agg['total']:
                continue
            if int(zr['total_predictions'] or 0) == int(z_agg['total']):
                continue
            z_mkt = 0.0
            try:
                z_idx = await _get_next_day_change_from_kline('sh000001', zd)
                if z_idx is not None:
                    z_mkt = z_idx
            except Exception:
                _quiet_swallow('services.strategy.strategy', '<module>')
            z_mj = await _analyze_misjudgments(z_agg['bull_misjudge'], z_agg['bear_misjudge'],
                                               z_mkt, load_strategy_factor_weights())
            _write_backtest_report(cursor, conn, zd, z_mkt, z_mj,
                                   zr['weight_adjustments'] or '[]')
            repaired += 1
        if repaired:
            print(f'[回测] 补刷历史报告 {repaired} 份'
                  f'（原报告建在次日 bar 到库之前，或与锚定日去重口径不一致）')

        conn.close()

        return {
            'date': yesterday,
            'market_change': market_change,
            'total': verified_count,
            'correct': correct_count,
            'accuracy': accuracy,
            'bull_accuracy': bull_accuracy,
            'bear_accuracy': bear_accuracy,  # 2026-07-14 修复：补齐字段，scheduler 调度需要
            'bull_misjudge': bull_misjudge,
            'bear_misjudge': bear_misjudge,  # 2026-07-14 修复：补齐字段，便于前端展示
            'misjudge_analysis': misjudge_analysis,
            'weight_adjustments': weight_adjustments,
        }
    except Exception as error:
        print(f'回测验证失败: {str(error)}')
        import traceback
        traceback.print_exc()
        return {'error': str(error)}
def _adjust_weights(predictions: List[Dict], weights: Dict, cursor) -> List[Dict]:
    """根据预测准确性调整各因子权重（2026-09-04 升级：IC/IC_IR 引擎优先，中位数区分度法兜底）

    V2（IC 引擎，对标华泰金工/米筐多因子体系）：
      - 对每个截面日计算"因子值 vs 次日超额收益"的 Spearman Rank IC
      - IC_IR = IC均值/IC标准差 作为因子质量核心指标
      - IC_IR > +0.30 → 增权（×1.05，上限2.0）；< -0.30 → 降权（×0.95，下限0.3）
      - 方向一致占比 < 50% 的因子不增权（避免噪声驱动），反向且占比 < 40% 额外压低
      - 截面日 < 5 个时该因子回退"中位数区分度"旧逻辑（冷启动兼容）

    旧逻辑（V1 区分度）保留为兜底：高因子值组 vs 低因子值组的预测准确率差异。
    """
    from services.strategy.factor_ic import FACTOR_COLUMNS, compute_factor_ic_stats, adjust_weights_by_ic_ir

    adjustments = []

    db_columns = set(FACTOR_COLUMNS)
    # rps/fundamental/smart_money 尚未持久化到 strategy_predict_records，跳过权重调整

    # 一次性拉取近30天已验证记录（所有因子列共用，消除逐因子 N 次查询）
    rows = []
    ic_error = ''
    try:
        cursor.execute(
            f'''SELECT predict_date, anchor_date, symbol, predict_direction, actual_change, is_correct,
                        market_change, {', '.join(FACTOR_COLUMNS)}
           FROM strategy_predict_records
           WHERE verified = 1 AND predict_date >= date('now', '-30 days')
           ORDER BY predict_date DESC LIMIT {STRATEGY_BACKTEST_PREDICTION_LIMIT}'''
        )
        # 2026-10-14 修复（P0）：必须转成 dict。sqlite3.Row 没有 .get()，
        # 而 compute_factor_ic_stats 第一行就 r.get('predict_date') —— 2026-09-04
        # IC 引擎上线当天起，这里每天都抛 AttributeError，异常一路冒泡到
        # backtest_yesterday_predictions 的外层 try，导致：
        #   ① 回测报告 INSERT 永远跑不到（strategy_backtest_reports 只剩零星几天）；
        #   ② save_strategy_factor_weights 曾经跑不到（**注：11-24 起该开关已被用户打开**，
        #      现在权重是活的、会持续被改写；这条注释留作那次事故的证据）；
        #   ③ 连"IC 样本不足回退 legacy 区分度"这条兜底路径都没机会执行。
        # 下面再把 IC 计算单独包一层 try：一个可选子步骤不该废掉整条回测。
        rows = [dict(r) for r in cursor.fetchall()]
    except Exception:
        rows = []

    # P0-②：按 (锚定交易日, symbol) 去重——周末批次与周五那批是同一份收盘预测，
    # 不去重会把它们当成两个截面日重复计入 IC（样本虚高、截面变薄）。
    if _anchor_dedup_enabled():
        try:
            from services.strategy.factor_ic import dedupe_by_anchor
            rows = dedupe_by_anchor(rows)
        except Exception:
            _quiet_swallow('services.strategy.strategy', '_adjust_weights')

    # ---- 主路径：IC/IC_IR 引擎 ----
    try:
        ic_stats = compute_factor_ic_stats(rows) if rows else {}
    except Exception as e:
        ic_stats = {}
        ic_error = f'{type(e).__name__}: {e}'
        print(f'[回测] IC 引擎异常，本轮回退区分度兜底: {ic_error}')
    if ic_stats:
        adjustments.extend(adjust_weights_by_ic_ir(weights, ic_stats))
        # 记录引擎标识，便于回测报告区分新旧逻辑
        for a in adjustments:
            a['engine'] = 'ic_ir'

    # ---- 兜底 + 补齐：IC 截面不足或无数据的因子走旧区分度逻辑 ----
    for factor_name in DEFAULT_WEIGHTS.keys():
        if factor_name in ic_stats:
            # 权重元数据沿用 IC 口径
            weights[factor_name]['sample_count'] = ic_stats[factor_name]['n_total']
            continue
        if factor_name not in db_columns:
            adjustments.append({'factor': factor_name, 'action': 'keep', 'reason': '非数据库因子', 'engine': 'ic_ir' if ic_stats else 'legacy'})
            continue

        recent = rows
        if len(recent) < 10:
            adjustments.append({'factor': factor_name, 'action': 'keep', 'reason': f'样本不足({len(recent)})', 'engine': 'ic_ir' if ic_stats else 'legacy'})
            continue

        # 计算该因子在预测正确和错误样本中的分布差异
        correct_samples = [r for r in recent if r['is_correct'] == 1]
        wrong_samples = [r for r in recent if r['is_correct'] == 0]

        if not correct_samples or not wrong_samples:
            adjustments.append({'factor': factor_name, 'action': 'keep', 'reason': '无错误样本', 'engine': 'ic_ir' if ic_stats else 'legacy'})
            continue

        # 中位数区分度——高因子值样本组 vs 低因子值样本组的准确率差异
        factor_vals = [r[factor_name] for r in recent if r[factor_name] is not None and r[factor_name] != 0]
        if len(factor_vals) < 5:
            adjustments.append({'factor': factor_name, 'action': 'keep', 'reason': '因子值有效样本不足', 'engine': 'ic_ir' if ic_stats else 'legacy'})
            continue

        median_val = sorted(factor_vals)[len(factor_vals) // 2]
        high_group = [r for r in recent if r[factor_name] is not None and r[factor_name] > median_val]
        low_group = [r for r in recent if r[factor_name] is not None and r[factor_name] <= median_val]

        if not high_group or not low_group:
            adjustments.append({'factor': factor_name, 'action': 'keep', 'reason': '分组后样本为空', 'engine': 'ic_ir' if ic_stats else 'legacy'})
            continue

        high_correct = sum(1 for r in high_group if r['is_correct'] == 1)
        low_correct = sum(1 for r in low_group if r['is_correct'] == 1)
        high_accuracy = high_correct / len(high_group) * 100
        low_accuracy = low_correct / len(low_group) * 100

        discrimination = high_accuracy - low_accuracy
        factor_accuracy = (high_accuracy + low_accuracy) / 2

        current_weight = weights[factor_name]['weight']
        sample_count = len(recent)
        correct_count = len(correct_samples)

        # 更新权重元数据
        weights[factor_name]['accuracy'] = round(factor_accuracy, 2)
        weights[factor_name]['sample_count'] = sample_count
        weights[factor_name]['correct_count'] = correct_count
        weights[factor_name]['discrimination'] = round(discrimination, 2)

        old_weight = current_weight
        if discrimination > 10:
            new_weight = min(2.0, current_weight * 1.05)
            action = 'increase'
            reason = f'区分度{discrimination:.1f}%(高组{high_accuracy:.0f}%>低组{low_accuracy:.0f}%)，权重{old_weight:.3f}→{new_weight:.3f}'
        elif discrimination < -10:
            new_weight = max(0.3, current_weight * 0.95)
            action = 'decrease'
            reason = f'区分度{discrimination:.1f}%(高组{high_accuracy:.0f}%<低组{low_accuracy:.0f}%)，权重{old_weight:.3f}→{new_weight:.3f}'
        else:
            new_weight = current_weight
            action = 'keep'
            reason = f'区分度{discrimination:.1f}%在±10%内，权重保持{old_weight:.3f}'

        weights[factor_name]['weight'] = round(new_weight, 4)
        adjustments.append({'factor': factor_name, 'action': action, 'old_weight': round(old_weight, 4),
                            'new_weight': round(new_weight, 4), 'reason': reason,
                            'discrimination': round(discrimination, 2),
                            'high_accuracy': round(high_accuracy, 2), 'low_accuracy': round(low_accuracy, 2),
                            'engine': 'ic_ir' if ic_stats else 'legacy'})

    return adjustments

async def _analyze_misjudgments(bull_misjudge: List[Dict], bear_misjudge: List[Dict],
                                market_change: float, weights: Dict) -> Dict:
    """分析误判原因"""
    analysis = {
        'market_context': '',
        'bull_misjudge_analysis': '',
        'bear_misjudge_analysis': '',
        'suggestions': [],
    }

    # 大盘环境分析
    if market_change > 0:
        analysis['market_context'] = f'大盘上涨{market_change:.2f}%'
    elif market_change < 0:
        analysis['market_context'] = f'大盘下跌{market_change:.2f}%'
    else:
        analysis['market_context'] = '大盘平盘'

    # 看涨误判基础数据统计
    if bull_misjudge:
        avg_predict_change = sum(s['predict_change'] for s in bull_misjudge) / len(bull_misjudge)
        avg_actual_change = sum(s['actual_change'] for s in bull_misjudge) / len(bull_misjudge)
        avg_outer = sum(s.get('outer_ratio', 50) for s in bull_misjudge) / len(bull_misjudge)
        avg_weibi = sum(s.get('weibi', 0) for s in bull_misjudge) / len(bull_misjudge)
        avg_vol = sum(s.get('volume_ratio', 1) for s in bull_misjudge) / len(bull_misjudge)
        
        # 规则分析（2026-10-20：原"先试 AI 再回退规则"的 AI 分支随豆包/ARK 一起下线，
        # 规则路径原样保留——顺带修掉旧结构里"没配 key 时 try 正常走完、except 不触发、
        # 误判分析整段为空"的隐性 bug：现在规则分析无条件执行）
        patterns = []
        if market_change > 0 and bull_misjudge:
            patterns.append('大盘上涨但个股下跌，可能是个股基本面问题或行业轮动')
        if avg_outer > STRATEGY_SCORE_THRESHOLDS['outer_ratio']['high']:
            patterns.append('外盘占比偏高但下跌，可能存在主力对倒出货')
        if avg_weibi > 20:
            patterns.append('委比偏高但下跌，可能是虚假委托（挂大买单不成交）')

        analysis['bull_misjudge_analysis'] = (
            f'共{len(bull_misjudge)}只看涨误判，'
            f'预测时平均涨幅{avg_predict_change:.2f}%，实际平均跌幅{avg_actual_change:.2f}%。'
            + '；'.join(patterns) if patterns else ''
        )

        if avg_outer > STRATEGY_SCORE_THRESHOLDS['outer_ratio']['high']:
            analysis['suggestions'].append('外盘占比指标的可靠性下降，建议降低该因子权重')
        if avg_weibi > 20:
            analysis['suggestions'].append(f'委比指标可能存在虚假信号，已增加交叉验证：委比>{STRATEGY_WEBI_VERIFY["weibi_high"]}但股价下跌时降分，委比高但外盘占比<{STRATEGY_WEBI_VERIFY["outer_ratio_low"]}%或量比<{STRATEGY_WEBI_VERIFY["volume_ratio_low"]}时降分')

    # 看跌误判分析（预测跌但实际涨）
    if bear_misjudge:
        avg_actual_change = sum(s['actual_change'] for s in bear_misjudge) / len(bear_misjudge)
        analysis['bear_misjudge_analysis'] = (
            f'共{len(bear_misjudge)}只看跌误判，实际平均涨幅{avg_actual_change:.2f}%。'
            f'{"大盘上涨带动反弹，属于系统性机会" if market_change > 1 else "可能低估了超跌反弹动能"}'
        )

    if not analysis['suggestions']:
        if bull_misjudge or bear_misjudge:
            analysis['suggestions'].append('建议持续观察，积累更多样本后优化权重')
        else:
            analysis['suggestions'].append('当前策略表现良好，维持现有权重')

    return analysis

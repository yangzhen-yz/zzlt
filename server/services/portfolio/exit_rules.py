"""exit_rules.py - 统一卖出规则（2026-10-22，P1）

为什么需要它
------------
系统里同时存在三套止损口径，互相对不上：
  1. `risk_control.calc_risk_control` 按评分/波动给的止损价；
  2. `position.py` 按当日振幅再兜一层，并叠加浮盈后的移动止盈线；
  3. `review` 的"明日计划"又按自己的规则写一遍。
结果是同一只票在三个页面能看到三个止损价，用户不知道该信哪个。

本模块只做一件事：把三条**互相独立**的卖出机制放在同一张计划里，逐条给出是否触发：
  · 固定止损：现价跌破"有效止损线"（风控止损与移动止盈线取高者）；
  · 逻辑止损：现价跌破 MA20（趋势逻辑坏了，不再等固定百分比）；
  · 时间止损：持有满 N 个自然日，浮盈仍不到 X% —— 资金占用也是成本，该换股。

三种模式（默认最保守）
----------------------
  · `exit_rules_shadow_enabled`：只把计划挂到 `exit_plan` 字段给页面看，不改任何动作；
  · `exit_rules_live_enabled`：计划触发时覆盖 `diagnose_position` 的动作与推送；
  · 两个都关 = 本模块完全不参与，持仓页与改造前逐字节一致。

注意：这是**卖出侧**规则，不修改选股/推荐；历史推荐不回溯补算，避免用未来数据。
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Dict, Optional
from services.support.quiet import swallow as _quiet_swallow


def _set(key: str, cfg_name: str, default):
    try:
        from services.support import app_settings
        v = app_settings.value(key)
        return v if v is not None else default
    except Exception:
        import app.config as _cfg
        return getattr(_cfg, cfg_name, default)


def _enabled() -> bool:
    return bool(_set('exit_rules_shadow_enabled', 'EXIT_RULES_SHADOW_ENABLED', True))


def _live() -> bool:
    return bool(_set('exit_rules_live_enabled', 'EXIT_RULES_LIVE_ENABLED', False))


def _global_on() -> bool:
    """总开关：config 的 EXIT_RULES_ENABLED 且（影子 或 实盘）至少开一个。"""
    try:
        import app.config as _cfg
        master = bool(getattr(_cfg, 'EXIT_RULES_ENABLED', True))
    except Exception:
        master = True
    return master and (_enabled() or _live())


def plan_exit(*, symbol: str, cost: float, price: float, buy_date: str = '',
              stop_price: Optional[float] = None, target_price: Optional[float] = None,
              trailing: Optional[Dict] = None, trend_result: Optional[Dict] = None,
              today: Optional[date] = None,
              yest_limit_up: bool = False, vol_today: Optional[float] = None,
              vol_yest: Optional[float] = None, day_gain_pct: Optional[float] = None,
              now_hm: Optional[str] = None, late_spike: bool = False,
              limit_down: Optional[bool] = None, market_down: bool = False,
              sector_down: bool = False) -> Dict:
    """生成统一卖出计划。所有入参都由 `position.py` 已经算好的值传入，本函数不再取数。

    返回：
      {enabled, live, action: 'exit'|'hold', action_label, reason, hit,
       mechanisms: [{id,label,hit,line,detail,available}], stop, ma20, daysHeld}
    调用方只在 `action == 'exit'` 且 `live == True` 时覆盖动作；否则只展示。
    """
    if not _global_on():
        return {'enabled': False}
    if not cost or not price or cost <= 0 or price <= 0:
        return {'enabled': False, 'why': '成本价/现价缺失'}

    days_cfg = int(_set('exit_rules_time_stop_days', 'EXIT_RULES_TIME_STOP_DAYS', 5))
    min_pnl = float(_set('exit_rules_time_stop_min_pnl', 'EXIT_RULES_TIME_STOP_MIN_PNL', 3.0))
    ma_days = int(_set('exit_rules_logic_ma_days', 'EXIT_RULES_LOGIC_MA_DAYS', 20))
    live = _live()
    pnl = (price - cost) / cost * 100.0

    # 固定止损：风控线 vs 移动止盈线，取更高的一条（让盈利单的线只上不下）
    fixed_line = float(stop_price or 0) or None
    trail_line = None
    if isinstance(trailing, dict) and trailing.get('enabled') and trailing.get('line'):
        trail_line = float(trailing['line'])
    effective_stop = max([x for x in (fixed_line, trail_line) if x], default=None)
    fixed_hit = bool(effective_stop and price <= effective_stop)
    fixed_detail = (f'现价{price:.2f} ≤ 有效止损{effective_stop:.2f}'
                    f'（风控{_fmt(fixed_line)} / 移动止盈{_fmt(trail_line)}）'
                    if fixed_hit else
                    f'现价{price:.2f} > 有效止损{_fmt(effective_stop)}，未触发')

    # 逻辑止损：跌破 MA20。trend_result['ma20'] 是最近 10 根 MA20，最后一根是当前值。
    ma20 = None
    ma_series = (trend_result or {}).get('ma20') or []
    if ma_series:
        try:
            ma20 = float(ma_series[-1]) if ma_series[-1] is not None else None
        except (TypeError, ValueError):
            ma20 = None
    logic_hit = bool(ma20 and price < ma20)
    logic_detail = (f'现价{price:.2f} < MA{ma_days} {ma20:.2f}，趋势逻辑已破'
                    if logic_hit else
                    (f'现价{price:.2f} ≥ MA{ma_days} {ma20:.2f}，趋势逻辑未破' if ma20 else
                     f'MA{ma_days} 不可用（本地日K不足），本条不计'))

    # 时间止损：持有满 N 个自然日且浮盈未达及格线
    days_held = None
    if buy_date:
        try:
            bd = datetime.strptime(str(buy_date)[:10], '%Y-%m-%d').date()
            days_held = ((today or date.today()) - bd).days
        except ValueError:
            days_held = None
    time_hit = bool(days_held is not None and days_held >= days_cfg and pnl < min_pnl)
    time_detail = (f'持有{days_held}天（≥{days_cfg}）收益{pnl:+.1f}% < {min_pnl:.0f}%，'
                   f'资金效率不合格' if time_hit else
                   (f'持有{days_held}天，未到时间止损条件' if days_held is not None else
                    '买入日期缺失，时间止损不计'))

    # ---------- 用户 4 条卖点（2026-11-08，影子先行）----------
    # 每条独立、缺数据则 available=False（绝不误触发），与既有三机制并列；
    # 只算计划不动作，仅 exit_rules_live_enabled=True 才接管（见 position.py 映射）。
    user4_on = bool(_set('exit_rules_user4_enabled', 'EXIT_RULES_USER4_ENABLED', True))
    # P0-⑤（2026-12-27）u1/u2 影子门控（默认关）。
    # u1（放量滞涨）原来因量能 key 不匹配恒不触发、u2（尾盘偷袭）原来没有生产调用方，
    # 这两条在线上**从未产生过任何可验证样本**（exit_signal_log 从来 0 行）。
    # 按影子纪律（先记录后裁决）：这次把数据接通、让命中可见，但**不接管动作**；
    # 等攒够配对样本后由用户拍板再打开。u3/u4 维持现状不变。
    _u12_live = bool(_set('exit_rules_user4_u12_live_enabled',
                          'EXIT_RULES_USER4_U12_LIVE_ENABLED', False))
    _now = (now_hm or datetime.now().strftime('%H:%M'))
    _market_down = bool(market_down)
    _day_gain = day_gain_pct  # 今日涨跌幅%；缺失则相关规则不可用，严禁回落到持仓盈亏

    # 规则1：昨涨停 + 今量≥2倍昨 + 涨幅<5% → 放量滞涨/出货
    u1_avail, u1_hit, u1_detail = False, False, '数据缺失（需昨涨停标记+今/昨量能）'
    if user4_on and yest_limit_up and vol_today and vol_yest and vol_yest > 0 and _day_gain is not None:
        u1_avail = True
        u1_ratio = vol_today / vol_yest
        u1_hit = (u1_ratio >= 2.0) and (_day_gain < 5.0)
        u1_detail = (f'昨涨停+今量{u1_ratio:.1f}×昨(≥2)但涨幅{_day_gain:+.1f}%<5%，放量滞涨疑似出货'
                     if u1_hit else
                     f'昨涨停+今量{u1_ratio:.1f}×昨、涨幅{_day_gain:+.1f}%，未触发滞涨')

    # 规则2：14:00 后突然拉升 → 尾盘偷袭（需调用方给出 late_spike 检测）
    u2_avail, u2_hit, u2_detail = False, False, '数据缺失（需尾盘拉升检测 late_spike）'
    if user4_on and late_spike:
        u2_avail = True
        u2_hit = _now >= '14:00'
        u2_detail = (f'{_now} 尾盘拉升→减仓信号' if u2_hit else
                     f'{_now} 早于14:00，尾盘偷袭不触发')

    # 规则3：持仓（非当日买入）跌停 → 能走一定要走（T+1 纪律）
    u3_avail, u3_hit, u3_detail = False, False, '数据缺失（需跌停标记）'
    if user4_on and limit_down is not None:
        u3_avail = True
        if limit_down:
            if days_held is not None and days_held >= 1:
                u3_hit = True
                u3_detail = '持仓跌停且为前日买入，T+1 可卖，立即离场'
            else:
                u3_detail = '当日买入跌停，T+1 无法卖出，次日再处理'
        else:
            u3_detail = (f'现价未跌停（{_day_gain:+.1f}%），不触发'
                         if _day_gain is not None else '现价未跌停，不触发')

    # 规则4：大盘下跌 + 个股红盘但涨幅<5% → 逆势抗跌，防次日补跌
    u4_avail, u4_hit, u4_detail = False, False, '大盘方向缺失'
    if user4_on and _market_down and _day_gain is not None:
        u4_avail = True
        # 用户规则4 = 大盘+板块“都下跌”才走。板块方向已知时严格按双跌判定；
        # 未知时按大盘弱近似（保守不误杀：只有板块明确未跌才放行为不触发）。
        if sector_down is True:
            _sector_note = '板块同步下跌，'
            u4_hit = (0.0 < _day_gain < 5.0)
        elif sector_down is False:
            _sector_note = '但板块未下跌（与规则不符），'
            u4_hit = False
        else:
            _sector_note = '板块方向未接入（暂按大盘弱近似），'
            u4_hit = (0.0 < _day_gain < 5.0)
        u4_detail = (f'大盘下跌+个股红盘{_day_gain:+.1f}%<5%：{_sector_note}次日补跌概率大'
                     if u4_hit else
                     f'大盘下跌但个股{_day_gain:+.1f}%（非“红盘小涨”区间，或板块未同跌），不触发')

    mechs = [
        {'id': 'fixed', 'label': '固定止损', 'hit': fixed_hit,
         'line': _round(effective_stop), 'detail': fixed_detail, 'available': bool(effective_stop)},
        {'id': 'logic', 'label': f'逻辑止损(MA{ma_days})', 'hit': logic_hit,
         'line': _round(ma20), 'detail': logic_detail, 'available': bool(ma20)},
        {'id': 'time', 'label': '时间止损', 'hit': time_hit,
         'line': None, 'detail': time_detail, 'available': days_held is not None},
        {'id': 'u1', 'label': '放量滞涨', 'hit': u1_hit,
         'line': None, 'detail': u1_detail, 'available': u1_avail},
        {'id': 'u2', 'label': '尾盘偷袭', 'hit': u2_hit,
         'line': None, 'detail': u2_detail, 'available': u2_avail},
        {'id': 'u3', 'label': '持仓跌停', 'hit': u3_hit,
         'line': None, 'detail': u3_detail, 'available': u3_avail},
        {'id': 'u4', 'label': '逆势抗跌', 'hit': u4_hit,
         'line': None, 'detail': u4_detail, 'available': u4_avail},
    ]
    # P0-⑤：u1/u2 在门控关闭时只做展示，不参与“哪条机制命中”的判定
    _act_mechs = [m for m in mechs if _u12_live or m['id'] not in ('u1', 'u2')]
    for _m in mechs:
        if _m['id'] in ('u1', 'u2'):
            _m['shadow'] = not _u12_live
            if _m['hit'] and not _u12_live:
                _m['detail'] = f"{_m['detail']}（影子：只记录不接管）"
    # ===== P1-②（2026-12-27）卖出评分：把多机制命中压成一个可比的连续量 =====
    # 只是**解释性数字**：不参与 action 判定、不改推送、不改优先级。
    # 之所以要它：机制是"布尔命中"，没法比"离止损还差 1%"和"已经跌破 3%"谁更该走。
    _MECH_PTS = {'fixed': 35, 'logic': 25, 'time': 15,
                 'u1': 20, 'u2': 20, 'u3': 30, 'u4': 15}
    _parts: Dict[str, float] = {}
    for _m in mechs:
        # 复查修正（2026-12-27）：影子机制（u1/u2 门控关时）**不计入 sellScore** ——
        # 它们不接管动作，计进分数会出现“评分高但不卖”的自相矛盾。
        # 影子命中单独列在 shadowHits 里，供观察用。
        if _m.get('hit') and _m.get('available') and not _m.get('shadow'):
            _parts[_m['id']] = float(_MECH_PTS.get(_m['id'], 0))
    # 贴近止损线的连续项：离止损线越近分越高（0~20 分，按距止损 0%~5% 线性）
    _prox = 0.0
    if effective_stop and price and float(price) > 0:
        _dist_pct = (float(price) - float(effective_stop)) / float(price) * 100.0
        _prox = max(0.0, min(20.0, (1.0 - max(0.0, _dist_pct) / 5.0) * 20.0))
        _parts['proximity'] = round(_prox, 2)
    # 时间压力：持有已过时间止损门槛的天数（0~10 分，每天 2 分）
    _timep = 0.0
    if days_held is not None and days_held > days_cfg:
        _timep = min(10.0, (days_held - days_cfg) * 2.0)
        _parts['timePressure'] = round(_timep, 2)
    sell_score = round(min(100.0, sum(_parts.values())), 1)

    hit = next((m['id'] for m in _act_mechs if m['hit']), '')
    labels = {'fixed': '止损离场', 'logic': f'逻辑离场（跌破MA{ma_days}）',
              'time': '时间止损（持有到期未达标）',
              'u1': '出货离场（放量滞涨）', 'u2': '尾盘减仓（偷袭）',
              'u3': '跌停离场', 'u4': '逆势减仓（防补跌）'}
    out = {
        'enabled': True,
        'live': live,
        'action': 'exit' if hit else 'hold',
        'action_label': labels.get(hit, '继续持有'),
        'hit': hit,
        'reason': next((m['detail'] for m in _act_mechs if m['hit']), '三条机制均未触发'),
        'mechanisms': mechs,
        'stop': _round(effective_stop),
        'ma20': _round(ma20),
        'daysHeld': days_held,
        'pnlPct': round(pnl, 2),
        'sellScore': sell_score,
        'sellScoreParts': _parts,
        'shadowHits': [m['id'] for m in mechs if m.get('shadow') and m.get('hit')],
        'asOf': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
    }
    if target_price:
        out['target'] = _round(float(target_price))
    return out


def _detect_late_spike(quote: Optional[dict]):
    '''尾盘偷袭检测（P0-⑤ 2026-12-27）：给 u2 产生调用方。

    本地没有可用的“逐笔/分时”数据：5 分钟库（history_minute.db）只覆盖推荐池的活跃票，
    且是盘后前向采集的，盘中拿不到。所以只能用**日内形态**近似“尾盘冲高”：
      · 当日涨幅 ≥ 3%（真涨起来了，不是平盘磨上去）；
      · 现价贴日内最高价（距最高 ≤ 0.5%）→ 是冲到顶的，不是慢慢磨上去的；
      · 站上当日均价（avgPriceDeviation > 0）→ 买盘在把价推上去；
      · **排除涨停**（涨幅 ≥ 9.5%）：涨停板不是“偷袭”，是封板，不能用它触发减仓。
    数据不足一律返回 False（缺数据不误触发）。返回 (late_spike, note)。
    '''
    if not isinstance(quote, dict):
        return False, '行情缺失'

    def _f(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    price = _f(quote.get('priceRaw') or quote.get('price'))
    high = _f(quote.get('highRaw') or quote.get('high'))
    chg = _f(quote.get('changePercent'))
    dev = _f(quote.get('avgPriceDeviation'))
    if price is None or high is None or chg is None:
        return False, '日内高点/现价/涨幅缺失'
    if chg >= 9.5:
        return False, f'涨停({chg:+.1f}%)不算尾盘偷袭'
    if chg < 3.0:
        return False, f'当日涨幅 {chg:+.1f}% < 3%，没有冲高'
    if high <= 0 or price < high * 0.995:
        return False, f'现价{price:.2f}距日内高点{high:.2f}还差 {max(0.0, 100*(1-price/high)):.1f}%，不是贴顶'
    if dev is not None and dev <= 0:
        return False, f'现价未站上均价（偏离 {dev:+.2f}%），不是尾盘推价'
    return True, f'尾盘冲高：涨幅{chg:+.1f}%、现价{price:.2f}贴日高{high:.2f}'


def _limit_up_pct(symbol: str, name: str = '') -> float:
    """涨停板幅（%），与 position._limit_down_pct 同口径。

    主板 10% / 主板 ST 5% / 创业板·科创板 20%（ST 同为 20%）/ 北交所 30%。
    缺名称时无法识别 ST，按 10% 处理（宁可判不出涨停，也不误判成涨停触发 u1）。
    """
    sym = (symbol or '').lower()
    code = sym[-6:] if len(sym) >= 6 else sym
    nm = (name or '').upper().replace(' ', '')
    if code.startswith(('300', '301', '688', '689')):
        return 20.0
    if code.startswith(('4', '8')):
        return 30.0
    if ('ST' in nm) or ('退' in nm):
        return 5.0
    return 10.0


def gather_sell_context(symbol: str, quote: Optional[dict] = None) -> Dict:
    """为 u1/u4 准备真实数据（best-effort，缺数据即返回空，绝不误触发）。

    返回 {yest_limit_up, vol_today, vol_yest, sector_down, late_spike, late_spike_note}：
      · yest_limit_up：昨日收盘 ≈ round(前一日收盘 × (1+板幅), 2)（板幅按板块/ST 算，
        见 `_limit_up_pct`；quote 带 name 才能识别 ST）；
      · vol_today/vol_yest：今量/昨量（手），u1 量比用；
      · sector_down：板块当日方向（best-effort；本地暂缺实时板块涨跌缓存 → 恒为 None，
        由 u4 逻辑按“未知则按大盘弱近似”处理，不会因未知而误触发）；
      · late_spike：尾盘偷袭近似检测（见 `_detect_late_spike`，u2 用）。
    仅在持仓诊断（position.py）调用，单票少、本地只读 kline_cache，开销可忽略。
    """
    out = {'yest_limit_up': False, 'vol_today': None, 'vol_yest': None, 'sector_down': None}
    if not symbol:
        return out
    # 今日成交量（实时 quote）
    # P0-⑤（2026-12-27）**key 修复**：原来只试 ('volume','vol','volume_hand')，
    # 而行情 dict 里实际的键是 **volumeRaw**（腾讯行情原生字段），
    # 所以 u1（放量滞涨）的 vol_today 恒为 None、规则永远不可用。
    # 单位：腾讯行情 volumeRaw 与 kline_cache 的 volume 都是**手**（已核：600258 11-25 两边
    # 216831 手 vs 21683100 股，比例恰好 100），u1 的量比不会因单位错配而失效。
    if isinstance(quote, dict):
        for k in ('volumeRaw', 'volume', 'vol', 'volume_hand'):
            v = quote.get(k)
            if v is not None:
                try:
                    out['vol_today'] = float(v)
                except (TypeError, ValueError):
                    out['vol_today'] = None
                break
    # 昨日 K 线（本地 kline_cache，日级，盘后更新）
    try:
        import json as _json
        from datetime import date as _date
        from db.dal_state import get_db_conn
        conn = get_db_conn()
        cur = conn.cursor()
        cur.execute("SELECT kline_json FROM kline_cache WHERE symbol=?", (symbol,))
        row = cur.fetchone()
        if row and row[0]:
            arr = _json.loads(row[0])
            if len(arr) >= 1:
                today = _date.today().strftime('%Y-%m-%d')
                # 取严格早于今日的最近一根 = 昨日（若缓存已含今日则用前一根，避免用错日）
                y_idx = None
                for i in range(len(arr) - 1, -1, -1):
                    if arr[i][0] < today:
                        y_idx = i
                        break
                if y_idx is None:
                    y_idx = len(arr) - 1
                yest = arr[y_idx]
                out['vol_yest'] = float(yest[5])        # 昨量(手)
                # 复查修正（2026-12-27）：原判据是 `prec = 昨收; lim = round(prec*1.1,2);
                # abs(prec - lim) < 0.011` —— 拿昨收和“昨收×1.1”比，**永远为 False** →
                # 就算这次把量能 key 修对了，u1 的 yest_limit_up 仍恒 False、规则仍不可用。
                # 正确判据：昨日收盘 ≈ round(前一日收盘 × (1+板幅), 2)。
                # 板幅按板块/ST 算（主板 10% / 双创 20% / 北交所 30% / ST 5%）。
                if y_idx >= 1:
                    y_close = float(yest[2])
                    prev_close = float(arr[y_idx - 1][2])
                    _nm = (quote or {}).get('name') if isinstance(quote, dict) else ''
                    _pct = _limit_up_pct(symbol, _nm or '')
                    lim = round(prev_close * (1.0 + _pct / 100.0) + 1e-9, 2)
                    out['yest_limit_up'] = abs(y_close - lim) < 0.011
    except Exception:
        # 任何取数异常都不应让卖出判定误触发：保持默认空值
        _quiet_swallow('services.portfolio.exit_rules', '<module>')
    # P0-⑤：u2（尾盘偷袭）的生产调用方——原来这个参数没人传，u2 永远不可用。
    out['late_spike'], out['late_spike_note'] = _detect_late_spike(quote)
    return out


def _round(v):
    return round(float(v), 2) if v is not None else None


def _fmt(v) -> str:
    return f'{v:.2f}' if v else '—'

"""sim_sell_push.py - 模拟账户卖出成交的企业微信通知（2026-12-22 新增）

背景：模拟盘在持仓诊断触发止盈/止损/减仓后会自动生成卖单并成交，但此前只写
sim_orders 审计日志，用户在企业微信里收不到，只能事后打开页面才知道卖了哪只、
卖价多少、依据是什么。用户要求：卖出时推企微，且必须和选股/持仓快反区分开，
标题明确写「模拟账户卖出」。

约束：
  - 只在**成交后**推送（pending 未成交不推，避免"说了卖其实没卖"）；
  - 走 send_to_user(user_id, ..., personal=True) 按账号隔离，谁的模拟盘发给谁，
    没绑通道时不回落公共群；
  - 推送失败只打日志，绝不反向影响模拟成交；
  - 文案全部来自成交订单本身（价格/数量/成本/诊断 reason），不编造数字。
"""
from datetime import datetime
from typing import Dict, Optional, Tuple

_SOURCE_LABEL = {
    'diagnosis': '持仓诊断',
    'manual': '手动卖出',
}


def parse_diagnosis_reason(reason: str) -> Tuple[str, str, str]:
    """拆「诊断动作：{label}（{detail}）{suffix}」→ (label, detail, suffix)。

    detail 里可能还有括号（例如「逆势减仓（防补跌）（大盘下跌+…）」），
    所以 detail 用贪婪匹配，只在最后一个「）」处收口。
    """
    text = (reason or '').strip()
    if not text:
        return '', '', ''
    if not text.startswith('诊断动作：'):
        return '', text, ''
    body = text[len('诊断动作：'):]
    lp = body.find('（')
    if lp < 0:
        return body, '', ''
    label = body[:lp].strip()
    rest = body[lp + 1:]
    rp = rest.rfind('）')
    if rp < 0:
        return label, rest.strip(), ''
    return label, rest[:rp].strip(), rest[rp + 1:].strip().lstrip('；;').strip()


def _code6(symbol: str) -> str:
    s = (symbol or '').strip().lower()
    if s.startswith(('sh', 'sz', 'bj')) and len(s) > 2:
        return s[2:]
    return s


def format_sell_message(order: Dict, price: float, cost_price: Optional[float] = None,
                        filled_at: Optional[str] = None) -> str:
    """生成一条模拟账户卖出通知文案（纯函数，便于自测）。"""
    name = order.get('name') or ''
    symbol = order.get('symbol') or ''
    qty = int(order.get('proposed_qty') or 0)
    source = (order.get('source') or '').strip()
    reason = order.get('reason') or order.get('reject_reason') or ''
    label, detail, suffix = parse_diagnosis_reason(reason)
    if source == 'diagnosis':
        label = label or '诊断卖出'
    else:
        label = _SOURCE_LABEL.get(source) or label or '卖出'
    price = float(price or 0)
    amount = price * qty

    lines = [f'📕 模拟账户卖出｜{label}', f'{name}（{_code6(symbol)}）']
    lines.append(f'卖出价 {price:.2f} × {qty} 股｜成交额 {amount:,.0f} 元')
    try:
        cost = float(cost_price or 0)
    except (TypeError, ValueError):
        cost = 0.0
    if cost > 0 and qty > 0:
        pnl_amt = (price - cost) * qty
        pnl_pct = (price - cost) / cost * 100
        lines.append(f'成本 {cost:.2f}｜盈亏 {pnl_pct:+.2f}%（{pnl_amt:+,.0f} 元）')
    if detail:
        lines.append(f'依据：{detail}')
    if suffix:
        lines.append(f'说明：{suffix}')
    when = filled_at or datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    lines.append(f'来源：{_SOURCE_LABEL.get(source, source or "模拟盘")}｜成交 {when}')
    lines.append('（纯模拟盘记账，不涉及真实资金）')
    return '\n'.join(lines)


def push_sell_filled(user_id: int, order: Dict, price: float,
                     cost_price: Optional[float] = None,
                     filled_at: Optional[str] = None) -> bool:
    """成交后推送企微；任何异常只打日志不抛出，返回是否送达。"""
    try:
        from services.support.push_channel import send_to_user
        content = format_sell_message(order, price, cost_price, filled_at)
        res = send_to_user(user_id, content, personal=True)
        if res.get('ok'):
            print(f"[模拟盘] 卖出通知已推送（账号{user_id}，通道={res.get('via')}）: "
                  f"{order.get('name')}({order.get('symbol')}) @ {price}")
            return True
        print(f"[模拟盘] 卖出通知未送达（账号{user_id}，via={res.get('via')}）: "
              f"{res.get('errors')}")
        return False
    except Exception as e:
        print(f'[模拟盘] 卖出通知异常（不影响成交）: {type(e).__name__}: {e}')
        return False

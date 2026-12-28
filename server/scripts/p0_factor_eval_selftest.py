"""p0_factor_eval_selftest.py - P0 \u516d\u9879\u6539\u9020\u7684\u957f\u671f\u56de\u5f52\u81ea\u6d4b\uff082026-12-27\uff09

\u5b88\u7684\u662f\u8fd9\u51e0\u4e2a\u7ebf\u4e0a\u4e0d\u53d8\u91cf\uff08\u6539\u4e86\u5c31\u8981\u62a5\u8fdb\u6765\uff09\uff1a
  1) "\u6b21\u65e5\u6da8\u8dcc"\u7684\u53e3\u5f84\uff1a\u951a\u5b9a\u4ea4\u6613\u65e5 + \u505c\u724c\u4e0d\u7f16\u6570 + \u957f\u95f4\u9694\u4e0d\u5192\u5145\u6b21\u65e5\uff1b
  2) IC/\u62a5\u544a\u53e3\u5f84\uff1a\u540c\u4e00 (\u951a\u5b9a\u4ea4\u6613\u65e5, symbol) \u53ea\u7b97\u4e00\u6761\uff0c\u5468\u672b\u6279\u6b21\u5f52\u5230\u5468\u4e94\uff1b
  3) RPS \u95e8\u63a7\uff1a\u9ed8\u8ba4**\u4e0d\u8ba1\u5165\u603b\u5206**\uff08\u63a8\u8350\u4e0d\u53d8\uff09\uff0c\u4f46\u771f\u5b9e\u503c\u8fdb factor_values\uff08\u843d\u5e93/IC \u7528\uff09\uff1b
  4) u1/u2\uff1a\u91cf\u80fd key \u63a5\u901a\u3001\u5c3e\u76d8\u5077\u88ad\u68c0\u6d4b\u7684\u8fb9\u754c\u3001\u5f71\u5b50\u95e8\u63a7\u4e0d\u63a5\u7ba1\u52a8\u4f5c\uff1b
  5) \u56e0\u5b50\u4f53\u68c0\u9762\u677f\u56db\u4e2a\u677f\u5757\u80fd\u7b97\u51fa\u6765\uff08\u8986\u76d6\u7387/\u5854\u8fb9/\u76f8\u5173\u6027/decay\uff09\u3002

\u8fd0\u884c\uff1apython server/scripts/p0_factor_eval_selftest.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

PASS = 0
FAIL = 0


def ck(cond, msg, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("PASS", msg)
    else:
        FAIL += 1
        print("FAIL", msg, extra)


def _kline(rows):
    """rows: [(date, close), ...] -> \u817e\u8baf\u540c\u6784 K \u7ebf"""
    return [[d, c, c, c, c, 100] for d, c in rows]


print("=" * 60)
print("[1] \u951a\u5b9a\u4ea4\u6613\u65e5")
from services.strategy.strategy import (_next_day_change_from_series,  # noqa: E402
                                         _predict_anchor_date)

ck(_predict_anchor_date("2026-06-11") == "2026-06-11", "\u4ea4\u6613\u65e5\u951a\u5b9a\u5230\u81ea\u5df1")
ck(_predict_anchor_date("2026-06-13") == "2026-06-12", "\u5468\u516d\u6279\u6b21\u951a\u5b9a\u5230\u5468\u4e94", _predict_anchor_date("2026-06-13"))
ck(_predict_anchor_date("2026-06-14") == "2026-06-12", "\u5468\u65e5\u6279\u6b21\u951a\u5b9a\u5230\u5468\u4e94", _predict_anchor_date("2026-06-14"))
ck(_predict_anchor_date("2026-10-02") == "2026-09-30", "\u56fd\u5e86\u5047\u671f\u951a\u5b9a\u5230 09-30", _predict_anchor_date("2026-10-02"))

print("=" * 60)
print("[2] \u6b21\u65e5\u53d6\u6570\uff1a\u951a\u5b9a + \u505c\u724c + \u95f4\u9694")
kl = _kline([("2026-06-10", 10.0), ("2026-06-11", 11.0), ("2026-06-12", 12.0)])
v, r = _next_day_change_from_series(kl, "2026-06-11")
ck(v is not None and abs(v - 9.09) < 0.01, "\u7cbe\u786e\u547d\u4e2d\u951a\u5b9a\u65e5\u2192\u6b21\u65e5\u6da8\u8dcc", (v, r))
v, r = _next_day_change_from_series(kl, "2026-06-13")
ck(v is None and r == "no_next", "\u5468\u516d\u6279\u6b21\u951a\u5b9a\u5468\u4e94\u540e\u53d6\u4e0b\u4e00\u6839", (v, r))
kl_gap = _kline([("2026-06-10", 10.0), ("2026-06-11", 9.0), ("2026-06-12", 9.5)])
v, r = _next_day_change_from_series(kl_gap, "2026-06-11")
ck(v is not None and abs(v - 5.56) < 0.02, "11\u219212 \u6b63\u5e38\u53d6\u503c", (v, r))
kl_sus = _kline([("2026-06-10", 10.0), ("2026-06-12", 12.0)])
v, r = _next_day_change_from_series(kl_sus, "2026-06-11")
ck(v is None and r == "suspended", "\u4ea4\u6613\u65e5\u7f3a bar\uff08\u505c\u724c/\u672a\u540c\u6b65\uff09\u2192\u4e0d\u7f16\u8de8\u65e5\u6570", (v, r))
kl_long = _kline([("2026-06-10", 10.0), ("2026-06-25", 9.0)])
v, r = _next_day_change_from_series(kl_long, "2026-06-10")
ck(v is None and r == "gap", "\u957f\u95f4\u9694\uff0815 \u5929\uff09\u2192\u4e0d\u5192\u5145\u6b21\u65e5", (v, r))

print("=" * 60)
print("[3] \u951a\u5b9a\u53bb\u91cd")
from services.strategy.factor_ic import FACTOR_COLUMNS, dedupe_by_anchor  # noqa: E402
ck(len(FACTOR_COLUMNS) == 14, "IC \u56e0\u5b50\u5217\u6269\u5230 14 \u5217", len(FACTOR_COLUMNS))
for _c in ("rps", "fundamental_roe", "fundamental_yoy", "smart_money_net_amt"):
    ck(_c in FACTOR_COLUMNS, "\u65b0\u56e0\u5b50\u5217\u5728\u5217\u8868\u91cc: " + _c)
_rows = [
    {"predict_date": "2026-06-12", "anchor_date": "2026-06-12", "symbol": "sh600258", "actual_change": 1.0},
    {"predict_date": "2026-06-13", "anchor_date": "2026-06-12", "symbol": "sh600258", "actual_change": 1.0},
    {"predict_date": "2026-06-13", "anchor_date": "2026-06-12", "symbol": "sh600259", "actual_change": 2.0},
    {"predict_date": "2026-06-12", "anchor_date": "2026-06-12", "symbol": "sz000001", "actual_change": 3.0},
]
_out = dedupe_by_anchor(_rows)
ck(len(_out) == 3, "\u540c\u951a\u5b9a\u65e5\u540c\u7968\u53bb\u91cd\uff083\u6761\u21923\u6761\uff09", len(_out))
ck(any(r["symbol"] == "sh600258" and r["predict_date"] == "2026-06-13" for r in _out),
   "\u540c\u7968\u4fdd\u7559 predict_date \u6700\u65b0\u7684\u4e00\u6761")

print("=" * 60)
print("[4] RPS \u95e8\u63a7\uff1a\u9ed8\u8ba4\u4e0d\u8ba1\u5165\u603b\u5206")
import app.cfg_strategy as _cs  # noqa: E402
from app.cfg_strategy import DEFAULT_WEIGHTS  # noqa: E402
from services.strategy.strategy import calc_stock_score_v2  # noqa: E402

_w = {k: {"weight": v} for k, v in DEFAULT_WEIGHTS.items()}
_stock = {"priceRaw": 10.0, "outerRatio": 55, "volumeRatio": 1.2, "turnoverRate": 2.0,
          "changePercent": 3.0, "weibi": 10, "avgPriceDeviation": 0.5, "amplitude": 4.0, "pe": 20}
_old = _cs.STRATEGY_RPS_FACTOR_IN_SCORE
try:
    _cs.STRATEGY_RPS_FACTOR_IN_SCORE = False
    _no_rps = calc_stock_score_v2(_stock, weights=_w)
    _with_rps = calc_stock_score_v2(_stock, weights=_w, rps_data={"rps": 92.5})
    ck(_no_rps["total"] == _with_rps["total"],
       "\u5f00\u5173\u5173\u95ed\u65f6 RPS \u4e0d\u8ba1\u5165\u603b\u5206\uff08\u63a8\u8350\u4e0d\u53d8\uff09",
       (_no_rps["total"], _with_rps["total"]))
    ck(_with_rps["factor_values"]["rps"] == 92.5,
       "\u5f00\u5173\u5173\u95ed\u65f6 \u771f\u5b9e RPS \u4ecd\u8fdb factor_values",
       _with_rps["factor_values"]["rps"])
    _cs.STRATEGY_RPS_FACTOR_IN_SCORE = True
    _on = calc_stock_score_v2(_stock, weights=_w, rps_data={"rps": 92.5})
    ck(_on["total"] != _no_rps["total"], "\u5f00\u5173\u6253\u5f00\u65f6 RPS \u6309\u6743\u91cd\u8ba1\u5165\u603b\u5206",
       (_on["total"], _no_rps["total"]))
finally:
    _cs.STRATEGY_RPS_FACTOR_IN_SCORE = _old

print("=" * 60)
print("[5] u1/u2 \u63a5\u7ebf")
from services.portfolio.exit_rules import (_detect_late_spike,  # noqa: E402
                                           gather_sell_context, plan_exit)
_ctx = gather_sell_context("sh600258", {"volumeRaw": 216831.0, "priceRaw": 13.49,
                                        "highRaw": 13.61, "changePercent": 2.0,
                                        "avgPriceDeviation": 0.5})
ck(_ctx["vol_today"] == 216831.0, "u1 \u91cf\u80fd key \u4fee\u590d\uff1a\u8bfb volumeRaw", _ctx["vol_today"])
_ctx2 = gather_sell_context("sh600258", {"volume": 100.0})
ck(_ctx2["vol_today"] == 100.0, "\u65e7 key\uff08volume\uff09\u4ecd\u517c\u5bb9", _ctx2["vol_today"])
_ls, _note = _detect_late_spike({"priceRaw": 13.60, "highRaw": 13.61, "changePercent": 5.0,
                                  "avgPriceDeviation": 0.8})
ck(_ls is True, "u2 \u68c0\u6d4b\uff1a\u6da8\u5e45 5% + \u8d34\u65e5\u9ad8 + \u7ad9\u4e0a\u5747\u4ef7 \u2192 \u547d\u4e2d", _note)
_ls, _note = _detect_late_spike({"priceRaw": 13.60, "highRaw": 13.61, "changePercent": 10.0,
                                  "avgPriceDeviation": 0.8})
ck(_ls is False, "u2 \u68c0\u6d4b\uff1a\u6da8\u505c\u4e0d\u7b97\u5c3e\u76d8\u5077\u88ad", _note)
_ls, _note = _detect_late_spike({"priceRaw": 13.60, "highRaw": 13.61, "changePercent": 1.0,
                                  "avgPriceDeviation": 0.8})
ck(_ls is False, "u2 \u68c0\u6d4b\uff1a\u6da8\u5e45 <3% \u4e0d\u547d\u4e2d", _note)
_ls, _note = _detect_late_spike({"priceRaw": 13.00, "highRaw": 13.61, "changePercent": 5.0,
                                  "avgPriceDeviation": 0.8})
ck(_ls is False, "u2 \u68c0\u6d4b\uff1a\u4e0d\u8d34\u65e5\u9ad8\u4e0d\u547d\u4e2d", _note)
_ls, _note = _detect_late_spike({"priceRaw": 13.60})
ck(_ls is False, "u2 \u68c0\u6d4b\uff1a\u884c\u60c5\u4e0d\u5168\u4e0d\u547d\u4e2d", _note)

_plan = plan_exit(symbol="X", cost=10, price=10.3, buy_date="2026-06-10",
                  yest_limit_up=True, vol_today=250000.0, vol_yest=100000.0,
                  day_gain_pct=3.0, today=None)
_u1 = next(m for m in _plan["mechanisms"] if m["id"] == "u1")
ck(_u1["hit"] is True, "u1 \u547d\u4e2d\u4ecd\u7136\u8ba1\u7b97\u5e76\u53ef\u89c1", _u1)
ck(_plan["hit"] != "u1", "\u5f71\u5b50\u95e8\u63a7\uff1au1 \u547d\u4e2d\u4e0d\u63a5\u7ba1\u52a8\u4f5c", _plan["hit"])
ck(_u1.get("shadow") is True, "u1 \u673a\u5236\u6807\u4e3a shadow", _u1)

print("=" * 60)
print("[6] \u56e0\u5b50\u4f53\u68c0\u9762\u677f\u56db\u677f\u5757\u53ef\u7b97")
from services.strategy.factor_health import (_coverage, _correlation,  # noqa: E402
                                              _weight_collapse)
_cov_rows = []
for _d in ("2026-06-10", "2026-06-11", "2026-06-12"):
    for _i in range(12):
        _cov_rows.append({
            "predict_date": _d, "anchor_date": _d, "symbol": "sh60000" + str(_i),
            "actual_change": _i * 0.5 - 3.0, "market_change": 0.0,
            "outer_ratio": 50 + _i, "volume_ratio": 1.0 + _i / 10, "turnover_rate": 2.0,
            "change_percent": _i / 2, "weibi": 10, "avg_price_deviation": 0.2,
            "amplitude": 3.0, "position": 10, "main_capital_inflow": 0.5,
            "holder_structure": 8, "rps": 70 + _i, "fundamental_roe": 8.0,
            "fundamental_yoy": 12.0, "smart_money_net_amt": None,
        })
_cov = _coverage(_cov_rows, {})
ck(len(_cov) == 14, "\u8986\u76d6\u7387\u8868\u53ef\u7b97\uff0814 \u4e2a\u56e0\u5b50\u5217\uff09", len(_cov))
_rps_row = next(c for c in _cov if c["column"] == "rps")
ck(_rps_row["nonZeroRate"] == 100.0, "rps \u843d\u5e93\u7387\u8ba1\u7b97\u6b63\u5e38", _rps_row["nonZeroRate"])
_sm_row = next(c for c in _cov if c["column"] == "smart_money_net_amt")
ck(_sm_row["nonZeroRate"] == 0.0, "smart_money \u65e0\u6570\u636e\u65f6\u843d\u5e93\u7387\u4e3a 0", _sm_row)
_corr = _correlation(_cov_rows)
ck(isinstance(_corr.get("matrix"), dict) and len(_corr["matrix"]) > 0,
   "\u76f8\u5173\u6027\u77e9\u9635\u53ef\u7b97", len(_corr.get("matrix") or {}))
_collapse = _weight_collapse()
ck(isinstance(_collapse.get("items"), list) and _collapse.get("top3Share") is not None,
   "\u6743\u91cd\u5854\u8fb9\u544a\u8b66\u53ef\u7b97", _collapse.get("top3Share"))
# 复查补测（2026-12-27）：_fwd 原用 `d not in series` 判 str in list[tuple] 恒真 →
# IC decay 恒空；这里用纯函数 _fwd_ret 守“按日期逐项比对”。
from services.strategy.factor_health import _fwd_ret  # noqa: E402

_ser = [("2026-06-10", 10.0), ("2026-06-11", 11.0), ("2026-06-12", 12.1)]
ck(_fwd_ret(_ser, "2026-06-11", 1) is not None
   and abs(_fwd_ret(_ser, "2026-06-11", 1) - 10.0) < 0.01,
   "IC decay 前向收益：锚定日命中→取后 h 根", _fwd_ret(_ser, "2026-06-11", 1))
ck(_fwd_ret(_ser, "2026-06-12", 1) is None, "IC decay：后面没有 bar 返回 None", _fwd_ret(_ser, "2026-06-12", 1))
ck(_fwd_ret(_ser, "2026-06-09", 1) is None, "IC decay：锚定日早于序列起点返回 None")
ck(_fwd_ret([], "2026-06-11", 1) is None, "IC decay：空序列返回 None")

print("=" * 60)
print("[7] 跌停阈值按板块算（u3 不再误触发）")
from services.portfolio.position import _limit_down_pct  # noqa: E402

ck(_limit_down_pct("sh600000", "浦发银行") == -9.5, "主板非 ST 仍是 -9.5%")
ck(_limit_down_pct("sz300750", "宁德时代") == -19.5, "创业板是 -19.5%")
ck(_limit_down_pct("sh688981", "中芯国际") == -19.5, "科创板是 -19.5%")
ck(_limit_down_pct("sz000001", "*ST平安") == -4.5, "主板 ST 是 -4.5%")
ck(_limit_down_pct("bj430047", "诺思兰德") == -30.0, "北交所是 -30%")
ck(_limit_down_pct("sz300750", "ST宁德") == -19.5, "创业板 ST 仍是 -19.5%（20% 板幅）")
ck(_limit_down_pct("", "") == -9.5, "缺代码时退回主板口径")
ck(_limit_down_pct("sz300750", "宁德时代") < _limit_down_pct("sh600000", "浦发银行"),
   "双创板板幅更宽、阈值更负（-19.5 < -9.5）")
ck((not (-12.0 <= _limit_down_pct("sz300750", "宁德时代")))
   and (-12.0 <= _limit_down_pct("sh600000", "浦发银行")),
   "同一跌幅 -12%：双创不算跌停、主板算（修前两者都算，就是误触发来源）")

print("=" * 60)
print("\u901a\u8fc7 " + str(PASS) + " / \u5931\u8d25 " + str(FAIL))
sys.exit(1 if FAIL else 0)

"""p1_shadow_eval_selftest.py - P1 五项改造的长期回归自测（2026-12-27）

守的是这五个线上不变量（改了就要报出来）：
  1) 校准曲线：分数段胜率/样本量算得对，单调性判断不错，样本不足不报胜率。
  2) 多重检验：t 分布双尾 p 值对得上教科书值；BH 校正后 q 值单调且更保守。
  3) 卖出评分：是**连续解释量**，加了它**不能改变 action**（否则就是把新判据偷偷上线了）。
  4) 组合层三件套：总敞口/同题材/回撤刹车各自能算出违规与建议，且**只读**。
  5) 权重影子：滞后一天 A/B 能跑，且**绝不写 strategy_factor_weights**。

运行：python server/scripts/p1_shadow_eval_selftest.py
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


print("=" * 60)
print("[1] 分数→胜率校准")
from services.strategy.calibration import (bucket_of, calibration_curve,  # noqa: E402
                                           enrich_items, lookup)

ck(bucket_of(85) == "80-89", "分数落段正确", bucket_of(85))
ck(bucket_of(95) == "90-100", "最高段闭合", bucket_of(95))
ck(bucket_of(59.9) == "0-59", "最低段", bucket_of(59.9))
ck(bucket_of("x") is None, "非数字不落段", bucket_of("x"))

_up = [{"score": 65, "actual_change": 1.0}] * 30 + [{"score": 75, "actual_change": -1.0}] * 30
_c = calibration_curve(_up)
ck(_c["total"] == 60, "总样本数对", _c["total"])
ck(_c["buckets"][1]["winRate"] == 100.0, "60-69 段胜率 100%", _c["buckets"][1])
ck(_c["buckets"][2]["winRate"] == 0.0, "70-79 段胜率 0%", _c["buckets"][2])
ck(_c["monotonic"] is False, "胜率下降 -> 不单调", _c["monotonic"])
_thin = calibration_curve([{"score": 65, "actual_change": 1.0}] * 5)
ck(_thin["buckets"][1]["winRate"] is None, "段内样本不足 20 条不报胜率", _thin["buckets"][1])
ck(_thin["buckets"][1]["n"] == 5, "但样本量照报", _thin["buckets"][1])
ck(calibration_curve([])["total"] == 0, "空输入不炸", "")

_items = [{"score": 65}, {"score": 65}]
_curve = {"buckets": [{"label": "60-69", "n": 100, "winRate": 44.2, "meanRet": -0.2}]}
enrich_items(_items, _curve)
ck(_items[0].get("calibWinRate") == 44.2, "条目挂上校准字段", _items[0])
ck(_items[0].get("calibBucket") == "60-69", "挂上段名", _items[0])
_items2 = [{"score": 65}]
enrich_items(_items2, {"buckets": [{"label": "60-69", "n": 5, "winRate": None}]})
ck("calibWinRate" not in _items2[0], "胜率不可评时不挂字段（不编 0）", _items2[0])
ck(lookup(65, _curve)["n"] == 100, "lookup 返回样本量", lookup(65, _curve))

print("=" * 60)
print("[2] 多重检验校正")
from services.strategy.stats_tools import (benjamini_hochberg,  # noqa: E402
                                           bonferroni_threshold, mean_t_stat,
                                           t_sf_two_sided)

ck(abs(t_sf_two_sided(2.0, 10) - 0.07339) < 1e-3, "t=2.0 df=10 双尾 p=0.0734", t_sf_two_sided(2.0, 10))
ck(abs(t_sf_two_sided(1.96, 1000000) - 0.05) < 1e-3, "大 df 逼近正态 0.05", t_sf_two_sided(1.96, 1000000))
ck(abs(t_sf_two_sided(0.0, 5) - 1.0) < 1e-9, "t=0 -> p=1", t_sf_two_sided(0.0, 5))
ck(t_sf_two_sided(2.0, 0) is None, "df<=0 不给 p", t_sf_two_sided(2.0, 0))
ck(mean_t_stat(0.1, 0.2, 25) is not None, "t 统计可算", mean_t_stat(0.1, 0.2, 25))
ck(mean_t_stat(0.1, 0.0, 25) is None, "std=0 不给 t", mean_t_stat(0.1, 0.0, 25))
_q = benjamini_hochberg({"a": 0.01, "b": 0.02, "c": 0.9})
ck(abs(_q["a"] - 0.03) < 1e-6 and abs(_q["b"] - 0.03) < 1e-6, "BH q 值算对", _q)
ck(_q["a"] >= 0.01, "q 值不小于原 p（只放大不缩小）", _q)
ck(benjamini_hochberg({}) == {}, "空输入不炸", "")
ck(abs(bonferroni_threshold(10, 0.05) - 0.005) < 1e-9, "Bonferroni 阈值", "")

from services.strategy.factor_health import _multiple_testing  # noqa: E402
_stats = {"f1": {"ic_mean": 0.05, "ic_std": 0.02, "n_days": 30, "ic_ir": 2.5,
                 "ic_positive_ratio": 0.8, "n_total": 100},
          "f2": {"ic_mean": 0.00, "ic_std": 0.02, "n_days": 30, "ic_ir": 0.0,
                 "ic_positive_ratio": 0.5, "n_total": 100}}
_mt = _multiple_testing(_stats)
ck(_mt["testedFactors"] == 2, "校正面板统计到因子数", _mt["testedFactors"])
ck(len(_mt["items"]) == 2, "每个因子一行", _mt["items"])
ck(all("q" in i for i in _mt["items"]), "每行都有 q 值", _mt["items"])
ck(_mt["survivorsFdr"] == [] or all(isinstance(s, str) for s in _mt["survivorsFdr"]),
   "survivors 是因子名列表", _mt["survivorsFdr"])

print("=" * 60)
print("[3] 卖出评分（连续量，不改动作）")
from services.portfolio.exit_rules import plan_exit  # noqa: E402

_p = plan_exit(symbol="sh600000", cost=10.0, price=9.8, buy_date="2026-06-01",
               stop_price=9.5, day_gain_pct=-1.0, market_down=True)
ck(isinstance(_p.get("sellScore"), (int, float)), "sellScore 是数字", _p.get("sellScore"))
ck(0 <= _p["sellScore"] <= 100, "sellScore 在 0~100", _p["sellScore"])
ck(isinstance(_p.get("sellScoreParts"), dict), "有分项明细", _p.get("sellScoreParts"))
_p2 = plan_exit(symbol="sh600000", cost=10.0, price=10.0, buy_date="2026-12-26",
                stop_price=9.5, day_gain_pct=1.0, market_down=False)
ck(_p2["sellScore"] < _p["sellScore"], "离止损更近/持有更久 -> 分更高", (_p2["sellScore"], _p["sellScore"]))
ck(_p2["action"] == "hold", "无命中时动作仍是 hold", _p2["action"])
_pt = plan_exit(symbol="sh600000", cost=10.0, price=10.0, buy_date="2026-12-01",
                stop_price=9.5, day_gain_pct=1.0, market_down=False)
ck(_pt["action"] == "exit" and _pt["hit"] == "time",
   "持有超期且没达标 -> 时间止损照常触发", (_pt["action"], _pt["hit"]))
ck("u1" not in str(_p2.get("hit")), "影子门控关时 u1 不接管动作", _p2.get("hit"))

print("=" * 60)
print("[4] 组合层三件套（只读闸门）")
from services.portfolio import portfolio_guard as G  # noqa: E402

_pos = [{"symbol": "sh600000", "price": 10, "shares": 1000, "marketValue": 10000},
        {"symbol": "sz000001", "price": 8, "shares": 2000, "marketValue": 16000}]
_exp = G.total_exposure(_pos, 30000)
ck(abs(_exp["exposure"] - 0.8667) < 0.001, "总敞口算对", _exp)
_th = G.theme_exposure(_pos, 30000, {"sh600000": "银行", "sz000001": "银行"})
ck(_th["items"][0]["theme"] == "银行", "同题材合并", _th["items"])
_dd = G.drawdown_from_peak([40000, 35000, 30000])
ck(abs(_dd["drawdown"] + 0.25) < 0.001, "回撤算对", _dd)
_plan = G.plan_portfolio_guard(_pos, 30000, [40000, 35000, 30000],
                               {"sh600000": "银行", "sz000001": "银行"})
_types = {v["type"] for v in _plan["violations"]}
ck("total_exposure" in _types, "总敞口违规被报出", _types)
ck("theme_exposure" in _types, "同题材违规被报出", _types)
ck("drawdown_brake" in _types, "回撤刹车被报出", _types)
ck(len(_plan["actions"]) == len(_plan["violations"]), "每条违规都配建议", _plan["actions"])
_ok = G.plan_portfolio_guard([{"symbol": "sh600000", "price": 10, "shares": 100,
                               "marketValue": 1000}], 100000, [100000, 100000])
ck(_ok["ok"] is True and not _ok["violations"], "正常组合不报违规", _ok)
ck("不下单" in _ok["note"], "写明只读不动作", _ok["note"])

print("=" * 60)
print("[5] 权重影子（滞后一天 A/B，绝不写权重表）")
from services.strategy import weight_shadow as W  # noqa: E402

_rows = []
for d in ("2026-01-01", "2026-01-02", "2026-01-03"):
    for i in range(12):
        _rows.append({"anchor_date": d, "predict_date": d, "symbol": "sh60000%d" % i,
                      "actual_change": (1.0 if i % 2 == 0 else -1.0),
                      "outer_ratio": 50 + i, "volume_ratio": 1.0 + i / 10,
                      "turnover_rate": 2.0, "change_percent": i / 2.0, "weibi": 10.0,
                      "avg_price_deviation": 0.2, "amplitude": 3.0, "position": 10,
                      "main_capital_inflow": 0.5, "holder_structure": 8})
_fw = {"outer_ratio": {"weight": 1.0}, "volume_ratio": {"weight": 1.0},
       "turnover_rate": {"weight": 1.0}, "change_percent": {"weight": 1.0},
       "weibi": {"weight": 1.0}, "avg_price_deviation": {"weight": 1.0},
       "amplitude": {"weight": 1.0}, "position": {"weight": 1.0},
       "main_capital_inflow": {"weight": 1.0}, "holder_structure": {"weight": 1.0}}
_res = W.lag1_compare(_rows, "2026-01-03", _fw)
ck(_res["trainRows"] == 24, "训练集只含更早的行", _res["trainRows"])
ck(_res["evalRows"] == 12, "评估集是当天行", _res["evalRows"])
ck(_res["current"]["n"] == 12, "表里现权重也评了 12 条", _res["current"])
ck("deltaAcc" in _res, "有差值字段", _res.get("deltaAcc"))
_thin = W.lag1_compare(_rows, "2026-01-03", _fw, lookback_days=0)
ck(_thin["evalRows"] == 12, "lookback 不影响评估集", _thin["evalRows"])
_empty = W.lag1_compare([], "2026-01-03", _fw)
ck(_empty["factors"] == [], "没数据不产出对照", _empty)
ck(W.SHADOW_TABLE != "strategy_factor_weights", "影子表与权重表不是同一张", W.SHADOW_TABLE)
ck(not hasattr(W, "save_strategy_factor_weights"), "权重影子模块不碰权重表写入", "")
# 复查补测（2026-12-27）：生产库里影子表是旧结构（weight_frozen/acc_frozen），
# 原 write_shadow 只写 weight_current/acc_current → INSERT 报 no column，被上层 try/except 吞掉，
# 影子表恒 0 行。这里守“旧表结构也能落表 + 幂等覆盖 + 新旧列同值”。
import sqlite3 as _sq  # noqa: E402

_tmp = _sq.connect(":memory:")
_tmp.execute("""CREATE TABLE strategy_weight_learning_shadow (
    anchor_date TEXT NOT NULL, factor TEXT NOT NULL,
    weight_frozen REAL, weight_candidate REAL, ic_mean REAL, ic_ir REAL,
    n_days INTEGER, eval_n INTEGER, acc_frozen REAL, acc_candidate REAL,
    delta_acc REAL, action TEXT, applied INTEGER DEFAULT 0, created_at TEXT,
    PRIMARY KEY (anchor_date, factor))""")
_syn = {"anchorDate": "2026-01-03", "evalRows": 12,
        "current": {"acc": 50.0}, "candidate": {"acc": 55.0}, "deltaAcc": 5.0,
        "factors": [{"factor": "outer_ratio", "weightCurrent": 1.0, "weightCandidate": 1.05,
                     "icMean": 0.05, "icIr": 0.4, "nDays": 20, "action": "increase"},
                    {"factor": "weibi", "weightCurrent": 0.9, "weightCandidate": 0.9,
                     "icMean": 0.01, "icIr": 0.1, "nDays": 20, "action": "keep"}]}
_n = W.write_shadow(_tmp, _syn)
ck(_n == 2, "旧表结构（weight_frozen）下 write_shadow 能落表", _n)
W.write_shadow(_tmp, _syn)
ck(_tmp.execute("SELECT COUNT(*) FROM strategy_weight_learning_shadow").fetchone()[0] == 2,
   "同锚定日重复写是覆盖不是追加", "")
_row = _tmp.execute("""SELECT weight_current, weight_frozen, acc_current, acc_frozen
                       FROM strategy_weight_learning_shadow WHERE factor='outer_ratio'""").fetchone()
ck(_row == (1.0, 1.0, 50.0, 50.0), "新旧两套列写同一值", _row)
_tmp.close()

print("=" * 60)
print("通过 " + str(PASS) + " / 失败 " + str(FAIL))
sys.exit(1 if FAIL else 0)

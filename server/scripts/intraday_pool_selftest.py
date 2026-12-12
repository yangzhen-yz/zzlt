"""intraday_pool_selftest.py - 当日强势补充池回归（2026-12-13）

背景（用户「池子必须结合当天，不能完全拿前一天的数据」）：
  2026-12-10 全市场 59 涨停/1 跌停（普涨），但推送池只有 17 只——12-09 收盘的海选
  只出 15 只，当天最强的若羽臣 +6.11%、地铁设计 +6.37% 根本不在池里，372 轮推送 0 条。
  修法：新增 services/pick/intraday_pool.py，盘中用实时行情筛 2.0~9.5%、量比≥1.5 的票，
  落 intraday_pool_daily，推送链与推荐主链各自并入。

本测试全程临时库（use_db_path），行情/选票范围全部打桩，不联网、不写真库。
用法：
    .venv/Scripts/python.exe scripts/intraday_pool_selftest.py
"""
import asyncio
import os
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.config as C
import db.database as D
import services.data.universe as U
import services.pick.candidate_pool as CP
import services.pick.intraday_pool as IP
import services.support.push as P

OK = 0
BAD = []


def ck(cond, name):
    global OK
    if cond:
        OK += 1
    else:
        BAD.append(name)


_TMP = os.path.join(tempfile.gettempdir(), 'gupiao_intraday_pool_selftest.db')
try:
    os.remove(_TMP)
except OSError:
    pass
D.use_db_path(_TMP)

ROOT = Path(__file__).resolve().parents[2]

# ---------------- [1] 纯函数：代码前缀与过滤 ----------------
ck(IP._prefixed('003010') == 'sz003010', '裸深市代码补 sz 前缀')
ck(IP._prefixed('600312') == 'sh600312', '裸沪市代码补 sh 前缀')
ck(IP._prefixed('sz003010') == 'sz003010', '已带前缀原样返回')
ck(IP._prefixed('abc') == '', '非法代码返回空串')

QUOTES = [
    {'symbol': 'sz003010', 'name': '若羽臣', 'price': 33.0, 'changePercent': 3.2, 'volumeRatio': 2.4},
    {'symbol': '003013', 'name': '地铁设计', 'price': 20.0, 'changePercent': 2.1, 'volumeRatio': 1.6},
    {'symbol': 'sz002293', 'name': '罗莱生活', 'price': 13.1, 'changePercent': 1.2, 'volumeRatio': 2.0},
    {'symbol': 'sh600312', 'name': '平高电气', 'price': 24.0, 'changePercent': 9.8, 'volumeRatio': 3.0},
    {'symbol': 'sz000001', 'name': '缩量票', 'price': 10.0, 'changePercent': 3.0, 'volumeRatio': 0.8},
    {'symbol': 'sz000002', 'name': '无价票', 'price': 0, 'changePercent': 5.0, 'volumeRatio': 2.0},
]
rows = IP._pick_rows(QUOTES)
ck([r['symbol'] for r in rows] == ['sz003010', 'sz003013'],
   '只保留 2.0~9.5% 且量比>=1.5 的票，按量比降序')
ck(all(r['change_pct'] < IP.INTRADAY_POOL_MAX_GAIN for r in rows),
   '接近/封涨停（9.8%）的票不进池')
ck(IP._pick_rows(QUOTES, top_n=1)[0]['symbol'] == 'sz003010', 'top_n 按量比截断')

# ---------------- [2] refresh 落库 + load_today ----------------
_REAL_UNIVERSE = U.selectable_symbols
U.selectable_symbols = lambda: ['003010', '003013', '002293', '600312']


async def _fake_quotes(symbols):
    return list(QUOTES)


IP._fetch_quotes = _fake_quotes
_NOW = datetime.now()
res = asyncio.run(IP.refresh(force=True, now=_NOW))
ck(res.get('ok') is True and res.get('picked') == 2, '刷新成功且命中 2 只')
ck(IP.load_today() == ['sz003010', 'sz003013'], 'load_today 返回当日池（量比降序）')
ck(IP.status()['count'] == 2, 'status 能读到当日 2 行')

# ---------------- [3] 行情覆盖不足：不许用半截数据覆盖 ----------------
async def _few_quotes(symbols):
    return [QUOTES[0]]


IP._fetch_quotes = _few_quotes
res2 = asyncio.run(IP.refresh(force=True, now=_NOW))
ck(res2.get('reason') == 'low_coverage', '覆盖不足 60% 判 low_coverage')
ck(IP.load_today() == ['sz003010', 'sz003013'], '半截数据没有覆盖上一次结果')

# ---------------- [4] 节流 / 非交易日 / 窗口外 ----------------
IP._fetch_quotes = _fake_quotes
IP._LAST['ts'] = time.time()
IP.is_trading_day = lambda d: True
res3 = asyncio.run(IP.refresh(force=False, now=_NOW.replace(hour=10, minute=0)))
ck(res3.get('reason') == 'throttled', '10 分钟内重复刷新被节流')
IP._LAST['ts'] = 0.0
res4 = asyncio.run(IP.refresh(force=False, now=_NOW.replace(hour=8, minute=0)))
ck(res4.get('reason') == 'outside_window', '09:30 前不刷新')
IP.is_trading_day = lambda d: False
res5 = asyncio.run(IP.refresh(force=False, now=_NOW.replace(hour=10, minute=0)))
ck(res5.get('reason') == 'non_trading_day', '非交易日不刷新')

# ---------------- [5] 推送链并入 ----------------
P.load_user_scan_pool = lambda: ['sh600000']
CP.load_pool = lambda limit=None: [{'symbol': 'sh600001'}]
syms = P._load_pool_symbols()
ck('sz003010' in syms and 'sz003013' in syms, '推送池已并入当日强势票')
ck(P._POOL_PARTS['intraday'] == 2, '推送池来源计数：当日=2')
ck(P._POOL_PARTS['user'] == 1 and P._POOL_PARTS['cand'] == 1,
   '推送池来源计数：自选/海选各 1')
ck(syms.index('sh600000') < syms.index('sz003010'), '用户池仍排在最前（不抢原有优先级）')

# ---------------- [6] 推荐主链 / 定时任务接线（源码守卫） ----------------
rsrc = (ROOT / 'server/services/pick/recommend.py').read_text(encoding='utf-8')
ck('from services.pick.intraday_pool import load_today' in rsrc,
   '推荐主链 import 了当日强势池')
ck('+当日强势' in rsrc, '推荐主链给并入的票打了「当日强势」来源标签')
ssrc = (ROOT / 'server/core/scheduler.py').read_text(encoding='utf-8')
ck('INTRADAY_POOL_TIMES' in ssrc and 'job_refresh_intraday_pool' in ssrc,
   '定时任务按 INTRADAY_POOL_TIMES 注册刷新')
ck('intraday_pool import refresh' in ssrc, '定时任务调用 intraday_pool.refresh')

# ---------------- [7] 配置项齐全（快照另由 config_split_selftest 守） ----------------
for name in ('INTRADAY_POOL_ENABLED', 'INTRADAY_POOL_TIMES', 'INTRADAY_POOL_TOP_N',
             'INTRADAY_POOL_MIN_GAIN', 'INTRADAY_POOL_MAX_GAIN',
             'INTRADAY_POOL_MIN_VOL_RATIO', 'INTRADAY_POOL_MAX_SCAN',
             'INTRADAY_POOL_THROTTLE_MIN'):
    ck(hasattr(C, name), f'配置项存在: {name}')
ck(list(C.INTRADAY_POOL_TIMES) == ['09:40', '10:10', '10:40', '11:10',
                                   '13:25', '14:00', '14:40'], '刷新时刻按预期')

# 收尾：恢复桩，避免影响同进程后续（本脚本独立进程，仍保持干净）
U.selectable_symbols = _REAL_UNIVERSE

print(f'\n结果：{OK} 通过 / {len(BAD)} 失败')
if BAD:
    for b in BAD:
        print('  [X]', b)
    sys.exit(1)
print('全部通过')

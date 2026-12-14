"""market_cap_tencent.py - 腾讯行情批量取总市值（2026-12-14）

为什么要这条源
--------------
`market_cap.refresh()` 原来只走东财**单只** `push2 stock/get`：一轮上限 1600 只、每批 25 只
就被熔断打断，实测 12-13 只入库 79 只、12-09 只 46 只，而超龄的有 3000+ 只且"最旧优先"，
于是 11-07 那批 3461 只饿了 37 天、后面的永远轮不到。表里的市值越来越不代表现价，
涨回来的票被永久挡在 35 亿门槛外（西安饮食表里 32.5 亿、实际 57.7 亿）。

2026-12-14 横向实测各平台（数字都是本机实测，不是文档抄的）：

  · **腾讯 `qt.gtimg.cn/q=`**：一次可带 **600 只**（1200 只触发 414 URI 过长），返回 88 个
    `~` 分隔字段，**idx45 = 总市值（亿元）**、idx44 = 流通市值（亿元）、idx3 = 现价。
    全量 3053 只 **7 次请求、1.3 秒、零缺失**。
  · 新浪 `Market_Center.getHQNodeData?node=hs_a`：100 条/页（`num=200` 也只回 100），
    字段 `mktcap`/`nmc`（**单位万元**），3053 只需 31 页。已有独立备源，本模块不重复实现。
  · 东财 `clist` 批量：f20/f21 本可批量，但 2026-12-14 实测**间歇性 `RemoteDisconnected`**
    （同一个 URL 前一次 200、几秒后就断），与线上"熔断"表现一致，不能当主路。
  · 同花顺 `d.10jqka.com.cn/v6/realhead`：单只、无批量、反爬严；百度股市通需 token/签名；
    财联社以资讯为主、没有独立行情接口。这三家都不适合做批量市值源。

字段含义怎么确认的（不是猜的）
------------------------------
拿「腾讯总市值 ÷ 腾讯现价」反推总股本，与库内 `stock_market_cap.total_shares` 比对：
**3036/3051 一致（偏差 <2%）**，剩下 15 只偏差全是"库内股本过期"（1.30→1.46、13.02→13.98
这种增发/转股方向，也有 11.74→11.04 的回购方向），方向都对得上 ⇒ idx45 确实是总市值。

顺带解决了"总股本从哪来"：新浪源没有 total_shares 字段（只能读旧值写回），腾讯这条
`总市值 ÷ 现价` 就能算出来，省掉东财单只 f84 那 3053 次请求。

连接策略
--------
**`trust_env=False`（忽略 HTTP(S)_PROXY 环境变量）**：这是服务端定时任务，跑在 SYSTEM 账户
下，不该被谁 shell 里残留的代理变量改道或掐断（2026-12-14 排查时就踩过：本机 shell 带着
`http://127.0.0.1:61623`，同一台机器上直连三家都是 200，走代理时东财 `clist` 直接
ProxyError）。三家域名在本机直连均可达，钉死直连更可预期。

用法
----
    from services.data import market_cap_tencent as TC
    res = TC.fetch(['600000', '000721'])
    res['rows']['000721']   # ('西安饮食', 5.768e9, 5.149e9, 573914308.0)
"""
from __future__ import annotations

import time
from typing import Dict, Iterable, List, Optional, Tuple

import requests

from app.config import MARKET_CAP_TENCENT_CHUNK

_URL = 'https://qt.gtimg.cn/q='
_UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'
# 单字段下限：正常 88 个字段，少于 46 个说明接口改版或该票无数据，宁可不要也不要错位取值
_MIN_FIELDS = 46
_IDX_PRICE = 3        # 现价（元）
_IDX_FLOAT_CAP = 44   # 流通市值（亿元）
_IDX_TOTAL_CAP = 45   # 总市值（亿元）

_SESSION: Optional[requests.Session] = None


def _session() -> requests.Session:
    global _SESSION
    if _SESSION is None:
        s = requests.Session()
        s.trust_env = False          # 见模块 docstring「连接策略」
        s.headers.update({'User-Agent': _UA})
        _SESSION = s
    return _SESSION


def chunk_size() -> int:
    """单次请求带多少只。默认 500（600 实测可用、1200 触发 414，留一档余量）。"""
    try:
        n = int(MARKET_CAP_TENCENT_CHUNK)
    except (TypeError, ValueError):
        n = 500
    return max(50, min(600, n))


def _prefix(code: str) -> str:
    """裸 6 位码 → 腾讯前缀。北证 920/8x/4x 走 bj，沪 6/9 走 sh，其余 sz。"""
    if code.startswith('920'):
        return 'bj'
    if code.startswith(('6', '9')):
        return 'sh'
    if code.startswith(('4', '8')):
        return 'bj'
    return 'sz'


def _parse(text: str) -> Dict[str, Tuple[str, float, Optional[float], Optional[float]]]:
    """解析 `v_sh600000="1~浦发银行~600000~10.19~..."` 形式的批量响应。

    返回 {裸码: (名称, 总市值元, 流通市值元|None, 总股本股|None)}；总市值 ≤0 的票直接丢
    （停牌且无报价时腾讯给 0，留着会把 35 亿闸门误判成"这票很小"）。
    """
    out: Dict[str, Tuple[str, float, Optional[float], Optional[float]]] = {}
    for line in text.split(';'):
        line = line.strip()
        if '="' not in line:
            continue
        head, _, body = line.partition('=')
        f = body.strip().strip('"').split('~')
        if len(f) < _MIN_FIELDS:
            continue
        code = head.split('_')[-1][-6:]
        if len(code) != 6 or not code.isdigit():
            continue
        try:
            price = float(f[_IDX_PRICE])
            cap = float(f[_IDX_TOTAL_CAP]) * 1e8
            fcap = float(f[_IDX_FLOAT_CAP]) * 1e8
        except (TypeError, ValueError):
            continue
        if cap <= 0:
            continue
        shares = (cap / price) if price > 0 else None
        out[code] = (f[1].strip(), cap, (fcap if fcap > 0 else None), shares)
    return out


def fetch(codes: Iterable[str], chunk: Optional[int] = None,
          retries: int = 2, timeout: int = 12) -> Dict:
    """批量取市值。

    Returns:
        {'rows': {裸码: (名称, 总市值元, 流通市值元|None, 总股本|None)},
         'missing': [没拿到的裸码], 'chunks': 实际请求次数, 'failed_chunks': 整块失败的次数,
         'seconds': 耗时}
    """
    want: List[str] = []
    seen = set()
    for c in codes or []:
        c = (c or '').strip()
        if len(c) == 6 and c.isdigit() and c not in seen:
            seen.add(c)
            want.append(c)
    stats = {'rows': {}, 'missing': [], 'chunks': 0, 'failed_chunks': 0, 'seconds': 0.0}
    if not want:
        return stats
    n = chunk or chunk_size()
    t0 = time.time()
    for i in range(0, len(want), n):
        part = want[i:i + n]
        url = _URL + ','.join(_prefix(c) + c for c in part)
        stats['chunks'] += 1
        for attempt in range(retries + 1):
            try:
                r = _session().get(url, timeout=timeout)
                if r.status_code == 200:
                    r.encoding = 'gbk'
                    stats['rows'].update(_parse(r.text))
                    break
                last = 'HTTP %d' % r.status_code
            except Exception as e:                    # 网络异常重试，不把整轮带崩
                last = '%s: %s' % (type(e).__name__, e)
            if attempt < retries:
                time.sleep(0.4 * (attempt + 1))
        else:
            stats['failed_chunks'] += 1
            print(f'[市值腾讯] 第 {stats["chunks"]} 块（{len(part)} 只）重试 {retries} 次仍失败：{last}')
    stats['missing'] = [c for c in want if c not in stats['rows']]
    stats['seconds'] = time.time() - t0
    return stats

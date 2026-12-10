"""kline_fallback_selftest.py - 守 K 线主域名被 WAF 501 时有备源（2026-12-07）

事故：ifzq.gtimg.cn 回 501 WAF HTML，get_kline_data 只试一个域名，
所有没进当天 kline_cache 的票 K 线弹窗全空（用户截图「咋回事？」）。
修法：按 web.ifzq → proxy.finance.qq.com 顺序回退；本测试用桩把主域名
打成失败、备源返回 30 根，验证真能回退，且不会把脏数据写缓存。

纯内存桩，不联网、不写库、不写文件。用法：
    .venv/Scripts/python.exe scripts/kline_fallback_selftest.py
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import services.data.stock as S
import db.database as D

OK = 0
BAD = []


def ck(cond, name):
    global OK
    if cond:
        OK += 1
    else:
        BAD.append(name)


SYM = 'sh999999'
BARS = [['2026-11-%02d' % (d + 1), '10.0', '10.5', '10.8', '9.9', '1000.0']
        for d in range(30)]

calls = []


class Resp:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def fake_get(url, headers=None, timeout=None):
    calls.append(url.split('?')[0])
    if url.startswith('https://ifzq.gtimg.cn/'):
        raise RuntimeError('501 Server Error: Not Implemented')
    return Resp({'code': 0, 'data': {SYM: {'qfqday': BARS}}})


_orig_get = S._sync_get
_orig_load = D.load_kline_cache
_orig_save = D.save_kline_cache
_orig_realtime = S.fetch_with_retry
saved = []


try:
    S._sync_get = fake_get
    D.load_kline_cache = lambda symbol, trade_date: None
    D.save_kline_cache = lambda symbol, trade_date, kline, **kw: saved.append((symbol, len(kline)))
    S.fetch_with_retry = lambda symbol: None

    ck(len(S._KLINE_FALLBACK_BASES) >= 2, '至少两个备源')
    ck('web.ifzq.gtimg.cn' in S._KLINE_FALLBACK_BASES[0], '备源1 web.ifzq')
    ck('proxy.finance.qq.com' in S._KLINE_FALLBACK_BASES[1], '备源2 proxy.finance.qq.com')

    got = asyncio.run(S.get_kline_data(SYM))
    ck(got is not None and len(got) == 30, f'回退后拿到 30 根（实得 {len(got) if got else 0}）')
    ck(len(calls) == 2, f'主域名失败后才打备源（实得 {len(calls)} 次）')
    ck(calls[0].startswith('https://ifzq.gtimg.cn/'), '第一次打主域名')
    ck(calls[1].startswith('https://web.ifzq.gtimg.cn/'), '第二次打备源1')
    ck(saved == [(SYM, 30)], '足量数据才写缓存')
finally:
    S._sync_get = _orig_get
    D.load_kline_cache = _orig_load
    D.save_kline_cache = _orig_save
    S.fetch_with_retry = _orig_realtime

print(f'===== 结果：{OK} 通过 / {len(BAD)} 失败 =====')
for b in BAD:
    print('  [X]', b)
if BAD:
    sys.exit(1)
print('全部通过')

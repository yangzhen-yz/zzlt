"""market_cap_tencent_selftest.py - 腾讯批量市值源的回归自测（2026-12-14）

守的不变量：**3053 只市值必须能在秒级刷完，且字段不能错位**。
换主路的起因是东财单只 `stock/get` 一轮只刷几十只就被限流，11-07 那批 3461 只饿了 37 天；
换完之后风险全在"解析"和"接线"两处，所以逐条盯（每条都写清"什么写错会让它红"）：

  1. **字段位**：腾讯返回 88 个 `~` 字段，idx45=总市值(亿)、idx44=流通市值(亿)、idx3=现价。
     反证靶：把 idx44/idx45 搞反 → 流通市值当总市值，小盘票会被误放行；
  2. **亿→元**：入库是元（东财 f116 口径），少乘 1e8 会让 57.68 亿变成 57.68 元，
     35 亿下限把**全部**票误剔；
  3. **总股本反推**：shares = 总市值 ÷ 现价；无现价（停牌）必须沿用库里旧值，
     绝不写 NULL —— `pool_backtest` 靠它算市值；
  4. **cap≤0 不落库**：与东财 f116=0 同口径，否则"这票很小"会把 35 亿闸门判错；
  5. **分块**：3053 只 / 500 = 7 块；1200 会触发 414，所以 chunk 上限夹到 600；
  6. **整块失败只丢那一块**：其余块照常入库，missing 精确列出，不抛异常；
  7. **接线顺序**：腾讯必须在 `eastmoney_guard.skip('push2')` **之前** —— 闸门问的是
     "东财能不能用"，让一家接口的可用性替另一家做决定正是饥饿的成因；
  8. **开关关掉逐字节回旧路**：MARKET_CAP_TENCENT_BATCH=False → 一个腾讯请求都不发。

全程临时库 + 假 HTTP（monkeypatch `_SESSION`，绝不真去请求行情），真库一个字节未动。
末尾 [9] 是**可选**的真实网络抽查（3 只票），断网时只打印 skip、不计入失败。
"""
import os
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

_TMP = os.path.join(tempfile.gettempdir(), f'mktcap_tx_{os.getpid()}.db')
for _suf in ('', '-wal', '-shm'):
    try:
        os.remove(_TMP + _suf)
    except OSError:
        pass

import db.database as dbmod                       # noqa: E402
dbmod.use_db_path(_TMP)   # 换库必须走这个函数；直接赋值 SQLITE_DB_PATH 自 11-05 拆分起静默无效
dbmod.init_db()

import app.config as cfg                          # noqa: E402
from services.data import market_cap as mc         # noqa: E402
from services.data import market_cap_tencent as TC  # noqa: E402

mc.KLINE_HISTORY_DB_PATH = _TMP                    # 市值表在 history_kline.db，自测指到临时库
mc._CAP_CACHE = None

PASS, FAIL = [], []


def ck(cond, msg):
    (PASS if cond else FAIL).append(msg)
    print(f"  [{'✓' if cond else '✗'}] {msg}")


def q(sql, args=()):
    c = sqlite3.connect(_TMP)
    try:
        return c.execute(sql, args).fetchall()
    finally:
        c.close()


def _line(pcode, name, price, fcap_yi, tcap_yi, nfields=88):
    """造一行腾讯格式响应：`v_sh600000="1~浦发银行~600000~10.19~..."`。"""
    f = ['0'] * nfields
    f[0] = '1'
    f[1] = name
    f[2] = pcode[-6:]
    if len(f) > 3:
        f[3] = str(price)
    if len(f) > 44:
        f[44] = str(fcap_yi)
    if len(f) > 45:
        f[45] = str(tcap_yi)
    return 'v_%s="%s";' % (pcode, '~'.join(f))


class _Resp:
    def __init__(self, text, code=200):
        self.status_code = code
        self.text = text
        self.encoding = 'gbk'


class _Sess:
    """假 session：按 URL 里的代码清单回行情，记录请求次数。

    `boom_prefix` 让"某一块永远失败"可复现（重试三次都断），用来验整块失败的分支——
    注意不能只让第 N 次请求抛：`fetch()` 内部有重试，第二次就成功了，那验的是重试而不是失败。
    """

    def __init__(self, cap_map=None, boom_prefix=None):
        self.calls = 0
        self.sizes = []
        self.cap_map = cap_map or {}
        self.boom_prefix = boom_prefix

    def get(self, url, timeout=None):
        self.calls += 1
        part = url.split('q=', 1)[1].split(',')
        self.sizes.append(len(part))
        if self.boom_prefix and any(p[-6:].startswith(self.boom_prefix) for p in part):
            raise RuntimeError('模拟断连')
        lines = []
        for p in part:
            code = p[-6:]
            tcap = self.cap_map.get(code, 60.0)     # 默认 60 亿
            lines.append(_line(p, '股票' + code[-3:], 10.0, tcap * 0.8, tcap))
        return _Resp(';'.join(lines))


_REAL_SESS = TC._SESSION
_REAL_FETCH = TC.fetch

print('[1] 字段位与单位：idx45=总市值(亿)、idx44=流通、idx3=现价')
# 真实片段（2026-12-14 实测 v_sz000721）：西安饮食 价 10.05、流通 51.49 亿、总 57.68 亿
_real = _line('sz000721', '西安饮食', 10.05, 51.49, 57.68)
_p = TC._parse(_real)
ck('000721' in _p, '解析出 000721')
name, cap, fcap, shares = _p.get('000721', ('', 0, None, None))
ck(name == '西安饮食', f'名称正确（{name}）')
ck(abs(cap - 57.68e8) < 1.0, f'总市值 57.68 亿 → {cap/1e8:.2f} 亿元（少乘 1e8 会变 57.68 元）')
ck(abs(fcap - 51.49e8) < 1.0, f'流通市值取 idx44 而不是 idx45（{fcap/1e8:.2f} 亿）')
ck(abs(shares - 573_930_348) < 1e5, f'总股本 = 总市值÷现价 ≈ 5.739 亿股（实际 {shares/1e8:.4f} 亿）')

print('[2] 脏数据不落库：cap≤0 / 字段不足 / 无现价')
_p2 = TC._parse(_line('sz000001', '停牌票', 10.0, 0.0, 0.0))
ck('000001' not in _p2, '总市值 0（停牌无报价）直接丢弃，不落成"这票很小"')
_p3 = TC._parse(_line('sz000002', '短行', 10.0, 10.0, 20.0, nfields=40))
ck('000002' not in _p3, '字段数 <46（接口改版形状）丢弃，避免错位取值')
_p4 = TC._parse(_line('sz000003', '零价', 0.0, 10.0, 20.0))
ck(_p4.get('000003', (None, 0, None, 'x'))[3] is None,
   '现价为 0 时总股本返回 None（由调用方沿用旧值，绝不写 NULL）')

print('[3] 代码前缀映射（腾讯要求带交易所前缀）')
ck(TC._prefix('600000') == 'sh' and TC._prefix('000001') == 'sz', '沪 6→sh、深 0→sz')
ck(TC._prefix('920378') == 'bj' and TC._prefix('830799') == 'bj', '北证 920/8x→bj（别误当 sh）')
ck(TC._prefix('300750') == 'sz', '创业板 3→sz')

print('[4] 分块：3053 只 / 500 = 7 块，且每块 ≤500')
_s = _Sess()
TC._SESSION = _s
_codes = ['%06d' % (i % 900000 + 100000) for i in range(3053)]
_st = TC.fetch(_codes)
ck(_st['chunks'] == 7, f'3053 只拆成 7 次请求（实际 {_st["chunks"]}）')
ck(max(_s.sizes) <= 500, f'单块最大 {max(_s.sizes)} 只 ≤ 500（1200 会 414）')
ck(len(_st['rows']) == 3053 and not _st['missing'], '3053 只全部解析到、missing 为空')

print('[5] 整块失败只丢那一块，其余照常')
_s2 = _Sess(boom_prefix='00000')
TC._SESSION = _s2
_st2 = TC.fetch(['60000%d' % i for i in range(6)] + ['00000%d' % i for i in range(6)], chunk=6)
ck(_st2['chunks'] == 2 and _st2['failed_chunks'] == 1,
   f'第 2 块重试三次仍断 → failed_chunks=1（{_st2["failed_chunks"]}）')
ck(len(_st2['missing']) == 6 and len(_st2['rows']) == 6,
   f'失败块的 6 只进 missing、另一块 6 只照常返回（rows={len(_st2["rows"])}）')

print('[6] 落库：写 total_cap/float_cap/updated_date，总股本沿用旧值')
TC._SESSION = _REAL_SESS
mc._conn().close()
c = sqlite3.connect(_TMP)
c.execute('INSERT OR REPLACE INTO stock_market_cap '
          '(symbol,name,total_cap,float_cap,total_shares,updated_date) VALUES (?,?,?,?,?,?)',
          ('000721', '旧名', 32.54e8, 30.0e8, 573914308.0, '2026-12-06'))
c.commit()
c.close()

mc._load_shares_map = lambda: {'000721': 573914308.0, '600000': 3330600000.0}
TC.fetch = lambda codes, **kw: {
    'rows': {'000721': ('西安饮食', 57.68e8, 51.49e8, None),      # 无现价 → 沿用旧股本
             '600000': ('浦发银行', 3393.86e8, 2600.0e8, 3330600000.0)},
    'missing': [], 'chunks': 1, 'failed_chunks': 0, 'seconds': 0.1}
_r = mc.refresh_via_tencent(['000721', '600000'])
ck(_r['ok'] == 2 and _r['source'] == 'tencent', f'入库 2 只、source=tencent（{_r}）')
_row = q('SELECT name,total_cap,float_cap,total_shares,updated_date FROM stock_market_cap '
         'WHERE symbol=?', ('000721',))[0]
ck(abs(_row[1] - 57.68e8) < 1.0, f'总市值已更新为 57.68 亿（{_row[1]/1e8:.2f}）')
ck(_row[0] == '西安饮食', f'名称同步刷新（{_row[0]}）')
ck(abs(_row[3] - 573914308.0) < 1e5, '无现价时 total_shares 沿用旧值，没被抹成 NULL')
ck(_row[4] == __import__('datetime').datetime.now().strftime('%Y-%m-%d'),
   f'updated_date 落今天（{_row[4]}）')

print('[7] 接线顺序：腾讯必须在东财闸门之前')
_src = open(os.path.join(os.path.dirname(__file__), '..', 'services', 'data', 'market_cap.py'),
            encoding='utf-8').read()
ck('tencent_batch_enabled()' in _src, 'refresh() 里有腾讯开关判断')
_i_tx = _src.index('if tencent_batch_enabled():')
_i_em = _src.index("eastmoney_guard.skip('push2')", _src.index('def refresh('))
ck(_i_tx < _i_em, '腾讯分支出现在 eastmoney_guard.skip 之前（否则东财冷却会连带掐掉腾讯）')
ck('full_todo or todo' in _src, '腾讯走的是未截断清单（否则队尾永远轮不到）')

print('[8] 开关：默认值、chunk 边界、开/关两种走向')
ck(bool(cfg.MARKET_CAP_TENCENT_BATCH) is True, 'MARKET_CAP_TENCENT_BATCH 默认 True')
ck(int(cfg.MARKET_CAP_TENCENT_CHUNK) == 500, 'MARKET_CAP_TENCENT_CHUNK 默认 500')
TC.MARKET_CAP_TENCENT_CHUNK = 1200
ck(TC.chunk_size() == 600, f'chunk 写 1200 会被夹到 600（实际 {TC.chunk_size()}）')
TC.MARKET_CAP_TENCENT_CHUNK = 10
ck(TC.chunk_size() == 50, f'chunk 写 10 会被抬到下限 50（实际 {TC.chunk_size()}）')
TC.MARKET_CAP_TENCENT_CHUNK = 500

# 要验的是"走到腾讯分支没有"，所以必须先把这只票弄成**超龄**——否则 refresh() 会在
# "目标清单已全部在表且不超龄"那里提前返回，压根到不了分支（第一版就是这么假绿的）。
_c = sqlite3.connect(_TMP)
_c.execute("UPDATE stock_market_cap SET updated_date='2020-01-01' WHERE symbol='600000'")
_c.commit()
_c.close()

_called = {'n': 0}
_orig_tx = mc.refresh_via_tencent
mc.refresh_via_tencent = lambda codes: (
    _called.__setitem__('n', _called['n'] + 1),
    {'ok': 1, 'fail': 0, 'skip': 0, 'total': len(codes), 'source': 'tencent'})[1]
# 兜底路径一律钉死为"东财闸门关着 + 新浪备源关掉"，确保关开关那一条绝不发真请求
from services.data import eastmoney_guard as _EG       # noqa: E402
_orig_skip = _EG.skip
_EG.skip = lambda *a, **k: True
_orig_sina = mc.sina_fallback_enabled
mc.sina_fallback_enabled = lambda: False

mc.MARKET_CAP_TENCENT_BATCH = True
_called['n'] = 0
mc.refresh(['600000'])
ck(_called['n'] == 1, '开关开 + 有超龄票 → 真的进了腾讯分支（不是被"无待补"提前返回）')

# 腾讯拿不到时必须能落回旧路（东财闸门 → 新浪），不能因为主路挂了就整轮空转
mc.refresh_via_tencent = lambda codes: (_called.__setitem__('n', _called['n'] + 1),
                                        {'ok': 0, 'fail': len(codes), 'skip': len(codes),
                                         'total': len(codes), 'source': 'tencent'})[1]
_called['n'] = 0
_r_fb = mc.refresh(['600000'])
ck(_called['n'] == 1 and '东财闸门' in str(_r_fb.get('reason', '')),
   f'腾讯返回 0 只 → 仍回落到东财闸门那条旧路（{_r_fb.get("reason")}）')
mc.refresh_via_tencent = lambda codes: (
    _called.__setitem__('n', _called['n'] + 1),
    {'ok': 1, 'fail': 0, 'skip': 0, 'total': len(codes), 'source': 'tencent'})[1]

mc.MARKET_CAP_TENCENT_BATCH = False
_called['n'] = 0
_r_off = mc.refresh(['600000'])
ck(_called['n'] == 0, '开关关 → 一次都不进腾讯分支，逐字节回到东财闸门那条路')
ck('东财闸门' in str(_r_off.get('reason', '')), f'关掉后确实落到旧路（{_r_off.get("reason")}）')

mc.refresh_via_tencent = _orig_tx
mc.MARKET_CAP_TENCENT_BATCH = True
_EG.skip = _orig_skip
mc.sina_fallback_enabled = _orig_sina

print('[9] 可选：真实网络抽查（3 只票；纯观测，断网/抖动都不计入失败）')
TC.fetch = _REAL_FETCH          # [6] 换过桩，这里必须还原，否则测的是桩不是接口
TC._SESSION = _REAL_SESS
try:
    _live = TC.fetch(['600000', '000001', '000721'], chunk=3)
    if _live['rows']:
        _cap721 = _live['rows'].get('000721', (None, 0, None, None))[1]
        print(f'  真实返回 {len(_live["rows"])}/3 只，000721 总市值 {_cap721/1e8:.2f} 亿'
              f'（{_live["seconds"]:.2f}s，请求 {_live["chunks"]} 次）')
        print(f'  缺失 {_live["missing"] or "无"}（单次抖动属正常，线上靠 7 块互不牵连）')
    else:
        print('  [skip] 本轮没拿到数据（断网/接口维护）')
except Exception as e:
    print(f'  [skip] 真实抽查异常 {type(e).__name__}: {e}')

TC._SESSION = _REAL_SESS
print(f'\n== {len(PASS)}/{len(PASS) + len(FAIL)} 通过 ==')
if FAIL:
    for m in FAIL:
        print('  ✗', m)
    sys.exit(1)
print('全部通过')

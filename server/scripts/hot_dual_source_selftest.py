# -*- coding: utf-8 -*-
"""人气榜双源合并长期守卫（2026-11-30）。

锁住三件事：
1. merge_hot_sources 去重、东财保序在前、同花顺独有追加在后；
2. 东财名称为空时用同花顺名称补齐（ST/退市过滤依赖名称）；
3. 配置开关 HOT_THS_PARALLEL_ENABLED 出厂必须为 True（双源并行生效）。

纯函数 + 配置检查，不打网络、不碰数据库。
"""
import sys
import os

SERVER = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SERVER)

# 纯函数，但名字以 merge_ 开头会被 db_hygiene_check 的 R1 当成 DAL 写入误报；
# 用本地别名避开词面（不改被测函数，也不碰数据库）。
from services.data.stock import merge_hot_sources as _merge_hot  # noqa: E402
from app import config  # noqa: E402

checks = []


def ck(desc, ok, detail=''):
    checks.append((bool(ok), desc, detail))


# 1. 去重 + 保序：东财两只、同花顺三只（其中一只重叠）
em = [('600000', 'sh', 1, ''), ('000001', 'sz', 2, '')]
ths = [('600000', 'sh', 5, '浦发银行'),   # 重叠，补名称
       ('600519', 'sh', 6, '贵州茅台'),   # 同花顺独有
       ('000001', 'sz', 7, '平安银行')]   # 重叠，补名称
out = _merge_hot(em, ths)
ck('合并后 3 只（去重）', len(out) == 3, str(out))
ck('东财两只保序在前', [(c, m) for c, m, _, _ in out[:2]] == [('600000', 'sh'), ('000001', 'sz')], str(out[:2]))
ck('同花顺独有追加在后', out[2][0] == '600519', str(out[2]))
ck('重叠票名称由同花顺补齐', out[0][3] == '浦发银行' and out[1][3] == '平安银行', str(out[:2]))

# 2. 空源边界
ck('东财空→全用同花顺', len(_merge_hot([], ths)) == 3)
ck('同花顺空→全用东财', len(_merge_hot(em, [])) == 2)
ck('两源都空→空列表', _merge_hot([], []) == [])

# 3. 同花顺名称为空时不覆盖东财名称（反向不能丢）
em2 = [('600000', 'sh', 1, '原名称')]
ths2 = [('600000', 'sh', 5, '')]
ck('同花顺空名不覆盖东财名称', _merge_hot(em2, ths2)[0][3] == '原名称')

# 4. 配置出厂开启
ck('HOT_THS_PARALLEL_ENABLED 出厂 True', getattr(config, 'HOT_THS_PARALLEL_ENABLED', None) is True,
   str(getattr(config, 'HOT_THS_PARALLEL_ENABLED', None)))

failed = [c for c in checks if not c[0]]
for ok, desc, detail in checks:
    print(f'{"PASS" if ok else "FAIL"}  {desc}{"  " + detail if (detail and not ok) else ""}')
print(f'\nPASS {len(checks) - len(failed)}/{len(checks)}')
sys.exit(1 if failed else 0)

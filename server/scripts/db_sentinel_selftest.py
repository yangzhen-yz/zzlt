# -*- coding: utf-8 -*-
"""db_sentinel_selftest.py — 写锁哨兵的正证与反证（2026-12-02 补，合并旧版）

为什么现在才补
    这个模块是 2026-11-03 建的，一直**没有入库的自测**——62 份自测里唯一漏掉的运维告警模块。
    旧版 `analysis_out/db_sentinel_selftest.py`（20/20）存在，但 `analysis_out/` 被
    `.gitignore` 排除，所以这份保护从来没进版本库、也没在任何一次全量回归里跑过。
    代价在 12-02 兑现了：日志路径的判据写错（"文件存在就用"），锚点连续读的是
    15:00:31 就停写的旧文件，而**告警照推、不报错**，靠人工看日志才发现。

    旧版那条断言是 `'读日志失败' not in body`——只要读得到**任意一个**日志文件它就能过，
    读到一个"停写的旧文件"照样全绿。这正是本次要补的口子，见 D 组与 B 组反证。

守的不变量
    A. 路径选择：两个候选都在时，取 **mtime 最新**的那个；只有旧的、只有新的、都没有，各一种期望。
    B. 反证（关键）：把旧文件做得更"像"（更大、存在得更早）也**不许**被选中——
       旧实现正是"存在即选中"，这条反证在旧代码上必红。
    C. 路径**不缓存**：同一进程内旧文件被推进新内容后，下一次调用要跟着换（防止把常量钉死）。
    D. 锚点内容：必须取到最新那行"定时任务/预热"类记录，且不含旧文件里的过时锚点文本。
    E. 读失败不炸：文件被删/不可读时返回可读的错误串，不能抛异常打断告警链路。
    F. 开关契约：`check_and_alert` 在开关关闭时**连探测都不做**（不产生副作用、不推送）。
    G. 端到端（继承旧版 [1][2][3][4][6]）：真占锁 → 判定拿不到 → 推一次 → 冷却不重复推 →
       哨兵自己不持锁；告警正文必须含五要素且锚点**是活的**（能对上一个真实时间戳）。

跑法：cd server && python scripts/db_sentinel_selftest.py
（默认把库切到临时文件，不碰生产库；推送函数被替换成记录器，不真发群；
 打印只用 ASCII 标记，GBK 终端可跑）
"""
import os
import sqlite3
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.dirname(HERE)
sys.path.insert(0, SERVER)

import db.database as dbmod                    # noqa: E402
from services.support import app_settings as A  # noqa: E402
from services.ops import db_sentinel as D       # noqa: E402

PASS, FAIL = [], []
SENT_PUSHED = []
HOLD_SEC = 40


def ck(cond, msg):
    (PASS if cond else FAIL).append(msg)
    print(f"  [{'OK' if cond else 'XX'}] {msg}")


# ---------------------------------------------------------------- 隔离环境
_REAL_CANDIDATES = D._SUPERVISED_LOG_CANDIDATES
_TMP = tempfile.mkdtemp(prefix='db_sentinel_')
_LOG_DIR = os.path.join(_TMP, 'logs')
os.makedirs(_LOG_DIR, exist_ok=True)

NEW_LOG = os.path.join(_LOG_DIR, 'server_supervised.log')   # 收敛后的新位置
OLD_LOG = os.path.join(_TMP, 'server_supervised.log')        # 根目录旧位置


def _write(path, text, mtime=None):
    with open(path, 'w', encoding='utf-8') as f:
        f.write(text)
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def _reset_candidates():
    """每次测试前把模块的候选路径指到临时目录，并清掉两个文件。"""
    D._SUPERVISED_LOG_CANDIDATES = (NEW_LOG, OLD_LOG)
    for p in (NEW_LOG, OLD_LOG):
        try:
            os.remove(p)
        except OSError:
            pass


def _restore():
    D._SUPERVISED_LOG_CANDIDATES = _REAL_CANDIDATES


BASE = time.time() - 86400          # 基准时间：一天前，避免与真实文件同 mtime

# ---------------------------------------------------------------- A. 路径选择
print("\n[A] 路径选择：按 mtime 取最新，不是按存在")
_reset_candidates()

# A1 两个都没有
ck(D._supervised_log_path() is None, "两个候选都不存在 => 返回 None")

# A2 只有新位置有
_write(NEW_LOG, "[定时任务 09:45:00] 新位置\n", BASE)
ck(D._supervised_log_path() == NEW_LOG, "只有 logs/ 下有 => 选它")

# A3 只有旧位置有
os.remove(NEW_LOG)
_write(OLD_LOG, "[定时任务 09:45:00] 旧位置\n", BASE)
ck(D._supervised_log_path() == OLD_LOG, "只有根目录有 => 回退旧位置（重启间隙不断档）")

# A4 两个都有，新位置更新（正常稳态）
_write(NEW_LOG, "[定时任务 16:00:00] 新位置\n", BASE + 100)
ck(D._supervised_log_path() == NEW_LOG, "两个都在、新位置更新 => 选新位置")

# ---------------------------------------------------------------- B. 反证
print("\n[B] 反证：旧文件更大、更早存在，也不许被选中（旧实现必红）")
# 旧文件做成 100 倍体积、且是更早建立的（模拟 12-02 实况：9.4MB 停写文件 vs 5.5MB 活文件）
_write(OLD_LOG, "[定时任务 15:00:31] 过时锚点\n" * 5000, BASE - 500)
_write(NEW_LOG, "[定时任务 16:03:18] 活文件锚点\n", BASE + 200)
ck(os.path.getsize(OLD_LOG) > os.path.getsize(NEW_LOG), "前置：旧文件确实更大（%d > %d）"
   % (os.path.getsize(OLD_LOG), os.path.getsize(NEW_LOG)))
ck(D._supervised_log_path() == NEW_LOG, "体积更大也不能被选中 => 判据是 mtime 不是大小/存在性")

# B2 反向：旧文件才是正在写的（看护回退到根目录的情形）
_write(OLD_LOG, "[定时任务 16:10:00] 回退后的活文件\n", BASE + 300)
ck(D._supervised_log_path() == OLD_LOG, "旧位置反而更新 => 跟着换到旧位置（不能写死偏好新位置）")

# ---------------------------------------------------------------- C. 不缓存
print("\n[C] 路径不缓存：同一进程内变化要跟得上")
_write(NEW_LOG, "[定时任务 16:20:00] 新位置追上来\n", BASE + 400)
ck(D._supervised_log_path() == NEW_LOG, "新位置被推进后 => 立即改选，不依赖首次调用结果")

# ---------------------------------------------------------------- D. 锚点内容
print("\n[D] 锚点内容来自活文件，不含旧文件里的过时文本")
anchor = D._recent_task_anchor()
ck('16:20:00' in anchor, "锚点取到活文件最新一条（实得：%s）" % anchor[:40])
ck('15:00:31' not in anchor, "锚点里不得出现旧文件的过时记录")

# D2 没有锚点关键字时如实说没找到，不编造
_write(NEW_LOG, "INFO: something unrelated\n", BASE + 500)
ck(D._recent_task_anchor() == '(日志里没找到任务锚点)',
   "没有锚点关键字 => 如实回'没找到'，不返回空串也不编")

# D3 多个锚点取最后一个（最新）
_write(NEW_LOG,
       "[定时任务 09:45:00] 第一批\n"
       "[预热 12:00:00] 中午\n"
       "[定时任务 16:30:00] 最后一批\n", BASE + 600)
ck('16:30:00' in D._recent_task_anchor(), "多条锚点 => 取最后一条（时间上最新）")

# ---------------------------------------------------------------- D4. 只读尾部
print("\n[D4] 锚点只读文件尾部（日志不轮转，无界增长，不许整份 readlines）")
# 造一份 >256KB 的日志：前面全是无关键字的填充，锚点只在最后一行
_big = "INFO: 127.0.0.1 - \"GET /api/health HTTP/1.1\" 200 OK\n" * 8000
_write(NEW_LOG, _big + "[定时任务 17:00:00] 尾部锚点\n", BASE + 700)
ck(os.path.getsize(NEW_LOG) > 262144, "前置：日志已超过尾部窗口 256KB（%d 字节）"
   % os.path.getsize(NEW_LOG))
ck('17:00:00' in D._recent_task_anchor(), "大文件尾部锚点仍能取到（只读尾部不影响结论）")
# 反证：锚点只在文件**开头**、超出尾部窗口 => 必须找不到（证明真的没整份读）
_write(NEW_LOG, "[定时任务 08:00:00] 开头锚点\n" + _big, BASE + 800)
ck(D._recent_task_anchor() == '(日志里没找到任务锚点)',
   "锚点只在开头且超出尾部窗口 => 如实回'没找到'（整份 readlines 的实现会红）")
# 反证：多字节字符被 256KB 边界切开时不许抛，且末行完整
_write(NEW_LOG, ("中文日志行，含全角字符，用于验证截断不炸。\n" * 12000)
       + "[预热 18:00:00] 截断边界后的末行\n", BASE + 900)
_anchor = D._recent_task_anchor()
ck('18:00:00' in _anchor, "字节边界切在多字节字符上也不许抛，末行仍可取（实得：%s）" % _anchor[:40])

# ---------------------------------------------------------------- E. 读失败不炸
print("\n[E] 读失败不抛异常（告警链路不能被它打断）")
for p in (NEW_LOG, OLD_LOG):
    try:
        os.remove(p)
    except OSError:
        pass
r = D._recent_task_anchor()
ck(isinstance(r, str) and '不存在' in r, "两个文件都没了 => 返回可读错误串，不抛（实得：%s）" % r[:50])

# ---------------------------------------------------------------- F. 开关契约
print("\n[F] 契约：开关关闭时连探测都不做")
_called = {'n': 0}
_orig_probe = D.probe_write_lock


def _fake_probe(threshold):
    _called['n'] += 1
    return {'waited': 0.0, 'got': True, 'error': None}


D.probe_write_lock = _fake_probe
_orig_cfg = D._cfg
D._cfg = lambda k, d: False if k == 'db_lock_sentinel_enabled' else d
out = D.check_and_alert()
ck(out.get('enabled') is False and out.get('probed') is False,
   "enabled=False => 返回 enabled=False/probed=False")
ck(_called['n'] == 0, "enabled=False => probe_write_lock 一次都没被调用（零副作用）")

D._cfg = _orig_cfg
D.probe_write_lock = _orig_probe

# 把候选路径还原到真实位置：G 组要验的是**真实日志**里能不能读到活锚点
_restore()
for p in (NEW_LOG, OLD_LOG):
    try:
        os.remove(p)
    except OSError:
        pass
try:
    os.rmdir(_LOG_DIR)
except OSError:
    pass

# ---------------------------------------------------------------- G. 端到端
print("\n[G] 端到端：真占锁 -> 判定 -> 推送内容（推送被截成记录器，不真发群）")

# G0 生产库护栏：把库切到临时副本，绝不拿真库做占锁实验
_g_tmp = os.path.join(_TMP, 'selftest_g.db')
_orig_db = dbmod.current_db_path()
try:
    # 只读打开生产库做副本（`backup()` 只需要读）：不加 mode=ro 就是一次对真库的写连接，
    # 一旦哪天真库被占锁，自测会跟着卡住——"复核"不该有写权限。
    _src = sqlite3.connect('file:' + _orig_db.replace('\\', '/') + '?mode=ro',
                           uri=True, timeout=5)
    _dst = sqlite3.connect(_g_tmp)
    _src.backup(_dst)
    _dst.close()
    _src.close()
    dbmod.use_db_path(_g_tmp)          # 只许走这个函数（11-05 拆分后直接赋模块变量静默无效）
    print(f"    [护栏] 库已切到临时文件（生产库不动）")
except Exception as e:
    ck(False, f"临时库准备失败：{e}")

# 推送换成记录器：两层都要换
#   ① push_wecom_webhook —— 真正发群的那个
#   ② push_non_stock_alert —— 外层每日额度闸门。12-02 实测今天额度已用满（"已达每日上限 2 次"），
#      不换掉它，这条自测白天跑必然红。**额度满本身是另一回事**（真出事时可能推不出来），
#      不归本文件管；这里只验哨兵"自己该不该推、推什么"。
try:
    import services.support.push as P
    P.push_wecom_webhook = lambda content: (SENT_PUSHED.append(content), True)[1]
except Exception:
    pass

import services.ops.alert_throttle as _AT


def _fake_push_non_stock(text, source='', sender=None):
    SENT_PUSHED.append(text)
    return True


_orig_push_alert = _AT.push_non_stock_alert
_AT.push_non_stock_alert = _fake_push_non_stock

# G1 配置注册
keys = [s['key'] for s in A.SPEC]
for k in ('db_lock_sentinel_enabled', 'db_lock_sentinel_threshold_sec',
          'db_lock_sentinel_cooldown_min'):
    ck(k in keys, f"{k} 已注册进配置表")
ck('db_fast_fail_enabled' not in keys and 'db_cache_write_busy_timeout_ms' not in keys,
   "分级两项没有误接进覆盖表（接了会无限递归）")


def _start_lock_holder():
    code = ("import sqlite3,time;"
            "c=sqlite3.connect(r'%s',timeout=5,isolation_level=None);"
            "c.execute('BEGIN IMMEDIATE');print('HELD',flush=True);time.sleep(%d)"
            % (dbmod.current_db_path(), HOLD_SEC))
    p = subprocess.Popen([sys.executable, '-c', code], stdout=subprocess.PIPE, text=True)
    assert p.stdout.readline().strip() == 'HELD', '占锁子进程未就绪'
    return p


# G2 库空闲
D._last_alert_ts = 0.0
D._consecutive_busy = 0
SENT_PUSHED.clear()
r = D.check_and_alert(force=True)
ck(r.get('got') is True, f"空闲时探测到锁可用（waited={r['waited']:.3f}s）")
ck(not SENT_PUSHED, "空闲不推送")

# G3 真占锁
holder = _start_lock_holder()
try:
    r2 = D.check_and_alert(force=True)
    ck(r2.get('got') is False, f"判定为拿不到锁（waited={r2['waited']:.2f}s）")
    ck(1.5 <= r2['waited'] <= 3.5, f"等待时长≈阈值 2s 而非 30s（{r2['waited']:.2f}s）")
    ck(len(SENT_PUSHED) == 1, "触发了一次推送")

    if SENT_PUSHED:
        body = SENT_PUSHED[0]
        for kw, label in (('BEGIN IMMEDIATE', '判据写法'), ('阈值', '阈值数字'),
                          ('连续第 1 次', '连续次数'), ('分钟', '最后写入时长'),
                          ('backend_restart_requested', '处置建议')):
            ck(kw in body, f"告警内容含{label}")

        # ★ 本次核心：锚点不仅要"读到了"，还要**是活的**
        ck('读日志失败' not in body and '日志文件不存在' not in body,
           "锚点不是失败占位")
        chun = [l for l in body.split('\n') if '最近任务锚点' in l]
        anchor_line = chun[0] if chun else ''
        ck('没找到任务锚点' not in anchor_line, f"锚点读到了真实条目")
        # 锚点里应带一个 HH:MM:SS，且与当前时间相差不超过 1 小时（活文件的证据）
        import re
        m = re.search(r'(\d{2}):(\d{2}):(\d{2})', anchor_line)
        ok_time = False
        if m:
            now = time.localtime()
            sec_now = now.tm_hour * 3600 + now.tm_min * 60 + now.tm_sec
            a = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
            ok_time = abs(sec_now - a) <= 3600
        ck(ok_time, f"锚点时间戳是近 1 小时内的（不是停写旧文件的陈年数据）：{anchor_line.strip()[:60]}")
        print('    ---- 告警文本预览（未真推送）----')
        for line in body.split('\n'):
            print('    | ' + line[:100])
        print('    --------------------------------')

    # G4 冷却期内不重复推
    n_before = len(SENT_PUSHED)
    r3 = D.check_and_alert(force=False)
    ck(r3.get('got') is False, "冷却期内仍报忙")
    ck(len(SENT_PUSHED) == n_before, "冷却生效、没有重复推")
finally:
    holder.kill()
    holder.wait()

# G5 哨兵自己不持锁
time.sleep(1)
t = time.time()
_c = sqlite3.connect(dbmod.current_db_path(), timeout=5, isolation_level=None)
_c.execute('BEGIN IMMEDIATE')
_c.execute('ROLLBACK')
_c.close()
ck(time.time() - t < 1.0, "占锁方放手后写锁立即可用（哨兵自己没有赖着不放）")

# G6 收尾：库路径还原 + 临时目录清掉（否则每跑一次留一个 /tmp/db_sentinel_* ）
dbmod.use_db_path(_orig_db)
_AT.push_non_stock_alert = _orig_push_alert
try:
    os.remove(_g_tmp)
except OSError:
    pass
try:
    import shutil
    shutil.rmtree(_TMP, ignore_errors=True)
except Exception:
    pass

# ---------------------------------------------------------------- 汇总
print("\n" + "=" * 56)
print(f"结果：{len(PASS)} 通过 / {len(FAIL)} 失败（推送记录 {len(SENT_PUSHED)} 条，均为拦截的假推送）")
if FAIL:
    for m in FAIL:
        print("  失败：" + m)
    sys.exit(1)
print("全部通过")

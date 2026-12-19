# -*- coding: utf-8 -*-
"""no_silent_swallow_selftest.py - 静默吞异常改造的长期守卫（2026-12-14）

守的不变量：**线上代码里不允许再有 `except ...: pass` 这种静默吞异常**，
但改造只允许"加日志、不改行为"——所以同时守住下面几条：

  1. 全仓（排除 scripts/、analysis_out/）ExceptHandler 直接 body 里 0 个 Pass；
  2. 所有 `_quiet_swallow(` 调用都出现在 ExceptHandler 内（不许有人把它当普通日志用）；
  3. bare `except:` 仍然是 bare（我们刻意不改那一行，避免 BaseException 行为变更）；
  4. 限流器语义：同 key 每 60s 最多 3 条，超出只折叠；窗口滚动补一条汇总；
  5. 记录器自己绝不抛异常（含"没有异常上下文"的误用）；
  6. 所有含 `_quiet_swallow` 的文件能通过 py_compile。

跑法：cd server && python scripts/no_silent_swallow_selftest.py
"""
import ast
import io
import os
import subprocess
import sys
from contextlib import redirect_stdout

SERVER = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
ROOT = os.path.abspath(os.path.join(SERVER, '..'))
sys.path.insert(0, SERVER)

from services.support import quiet  # noqa: E402

SKIP_DIRS = {'analysis_out', 'static', 'node_modules', '__pycache__', '.git', 'dist', 'build', 'scripts'}
ALIAS = '_quiet_swallow'
results = []


def check(name, ok, detail=''):
    results.append((name, bool(ok), detail))


def git_modified():
    try:
        out = subprocess.run(['git', '-C', ROOT, 'status', '--porcelain'],
                             capture_output=True, text=True, encoding='utf-8', errors='replace').stdout
    except Exception:
        return set()
    mods = set()
    for line in out.splitlines():
        if len(line) < 4:
            continue
        status, path = line[:2], line[3:].strip().strip('"')
        if 'M' in status or 'A' in status or 'R' in status:
            mods.add(os.path.normpath(os.path.join(ROOT, path)))
    return mods


def scan():
    mods = git_modified()
    silent, bad_call, bare, files_with_alias = [], [], [], []
    for dirpath, dirnames, filenames in os.walk(SERVER):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fn in filenames:
            if not fn.endswith('.py'):
                continue
            p = os.path.join(dirpath, fn)
            if os.path.normpath(p) == os.path.normpath(
                    os.path.join(SERVER, 'services', 'support', 'quiet.py')):
                continue   # 记录器自己的兜底 `except Exception: pass` 是**故意**的（记日志不能反过来搞挂业务）
            # 2026-12-14：原来这里还有一行 `if p in mods: continue`（跳过工作树已改文件）。
            # 那个豁免是改造期间的临时口子，代价是**未提交的改动完全不受检查**——
            # 12-14 那批 156 处 `_quiet_swallow` 引入错误全在 modified 状态，于是全部免检、
            # 一路溜到生产（推荐接口 500）。守卫必须看全部文件，改动期间红一次是好事。
            try:
                src = open(p, encoding='utf-8').read()
                tree = ast.parse(src)
            except Exception:
                continue
            rel = os.path.relpath(p, SERVER)
            if ALIAS in src:
                files_with_alias.append(p)
            handler_ids = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.ExceptHandler):
                    handler_ids.add(id(node))
                    if any(isinstance(s, ast.Pass) for s in node.body):
                        silent.append(f'{rel}:{node.lineno}')
                    if node.type is None:
                        bare.append((rel, node.lineno, any(
                            ALIAS in ast.dump(s) for s in node.body)))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                        and node.func.id == ALIAS:
                    # 调用必须落在某个 ExceptHandler 里：向上找父节点
                    parents = {}
                    stack = [tree]
                    while stack:
                        cur = stack.pop()
                        for ch in ast.iter_child_nodes(cur):
                            parents[id(ch)] = cur
                            stack.append(ch)
                    cur, in_handler = node, False
                    while id(cur) in parents:
                        cur = parents[id(cur)]
                        if id(cur) in handler_ids:
                            in_handler = True
                            break
                    if not in_handler:
                        bad_call.append(f'{rel}:{node.lineno}')
    return silent, bad_call, bare, files_with_alias


def main():
    # ── 1/2/3/6：AST 与编译 ──
    silent, bad_call, bare, files_with_alias = scan()
    check('全仓 0 处 except...:pass（排除 scripts 与工作树已改文件）', not silent,
          f'命中 {len(silent)} 处：{silent[:5]}')
    check('所有 _quiet_swallow 调用都在 except 块内', not bad_call,
          f'越界 {len(bad_call)} 处：{bad_call[:5]}')
    check('扫描范围内 bare except（若存在）其 body 必须已加记录',
          all(b[2] for b in bare),
          f'bare except {len(bare)} 处，未加记录 {[b[:2] for b in bare if not b[2]]}')
    bad_compile = []
    for p in files_with_alias:
        try:
            compile(open(p, encoding='utf-8').read(), p, 'exec')
        except Exception as e:
            bad_compile.append(f'{os.path.relpath(p, SERVER)}: {e}')
    check('含 _quiet_swallow 的文件全部可编译', not bad_compile, f'{bad_compile[:3]}')

    # ── 7：引入方式必须是**函数**，不能是 quiet 模块 ──
    # 12-14 事故：全仓写成 `from services.support import quiet as _quiet_swallow`
    # （导入的是模块），而 156 处调用都是 `_quiet_swallow('mod','op')` 当函数调。
    # 语法完全合法、compile 也过，但**只要 except 真被触发**就抛
    # `TypeError: 'module' object is not callable`，把本来该吞掉的小异常升级成 500
    # （推荐接口就这么挂的，页面「今日推荐尚未生成」）。上面第 6 条只做 compile，
    # 所以漏了——这里补静态检查 + 运行时实测两支。
    bad_import = []
    for p in files_with_alias:
        try:
            tree = ast.parse(open(p, encoding='utf-8').read())
        except Exception:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == 'services.support':
                for a in node.names:
                    if a.name == 'quiet' and a.asname == ALIAS:
                        bad_import.append(f'{os.path.relpath(p, SERVER)}:{node.lineno}')
    check(f'{ALIAS} 导入的必须是 swallow 函数（不能是 quiet 模块）', not bad_import,
          f'模块当函数调 {len(bad_import)} 处：{bad_import[:5]}')

    # ── 8：运行时实测——拿真实模块里的别名在 except 块里调一次 ──
    # 静态检查只看 ImportFrom 写法；万一有人换个方式把模块绑上去（如 getattr），
    # 静态就看不见了。这里直接取真实别名调用，确保"被触发时真的不炸"。
    probe_errs = []
    for mod_name in ('db.dal.hot', 'services.data.valuation', 'app.api.routes_state'):
        try:
            mod = __import__(mod_name, fromlist=['x'])
            fn = getattr(mod, ALIAS)
        except Exception as e:
            probe_errs.append(f'{mod_name} 取别名失败 {type(e).__name__}')
            continue
        if not callable(fn):
            probe_errs.append(f'{mod_name}.{ALIAS} 不可调用（{type(fn).__name__}）')
            continue
        try:
            try:
                raise ValueError('selftest-probe')
            except ValueError:
                fn('selftest.no_silent_swallow', 'probe')
        except Exception as e:
            probe_errs.append(f'{mod_name} 调用抛 {type(e).__name__}: {e}')
    check('真实模块里的别名在 except 块内可正常调用', not probe_errs, str(probe_errs[:3]))

    # ── 4：限流语义 ──
    quiet.reset()
    buf = io.StringIO()
    with redirect_stdout(buf):
        for i in range(5):
            try:
                raise ValueError(f'boom-{i}')
            except ValueError:
                quiet.swallow('mod', 'fn')
    lines = [ln for ln in buf.getvalue().splitlines() if '[静默异常]' in ln]
    check('同 key 窗口内最多记 3 条', len(lines) == 3, f'实际 {len(lines)} 条：{lines}')
    check('记下的内容带异常类型与消息', any('ValueError: boom-' in ln for ln in lines), str(lines[:2]))

    quiet._WINDOW_SEC = 0.0   # 强制窗口滚动
    buf2 = io.StringIO()
    with redirect_stdout(buf2):
        try:
            raise KeyError('k')
        except KeyError:
            quiet.swallow('mod', 'fn')
    out2 = buf2.getvalue()
    check('窗口滚动时补一条折叠汇总', '已折叠' in out2, out2.strip()[:160])
    quiet._WINDOW_SEC = 60.0
    quiet.reset()

    # ── 5：记录器绝不抛 ──
    ok = True
    try:
        quiet.swallow('mod', 'no-exc-context')   # 无异常上下文误用
        quiet.swallow('', '')
        quiet.reset()
    except Exception as e:
        ok = False
        check('记录器绝不抛异常', False, str(e))
    if ok:
        check('记录器绝不抛异常（含无异常上下文误用）', True)

    bad = [r for r in results if not r[1]]
    for name, ok_, detail in results:
        print(('  ✅ ' if ok_ else '  ❌ ') + name + (f'｜{detail}' if detail and not ok_ else ''))
    print(f'\n{len(results) - len(bad)}/{len(results)} 通过')
    sys.exit(1 if bad else 0)


if __name__ == '__main__':
    main()

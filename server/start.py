"""一键启动脚本 - Windows / macOS / Linux 通用
用法: python start.py

前端包管理器：**统一 npm**（2026-12-25 改）。
原来这里优先找 pnpm，但仓里唯一的锁文件是 package-lock.json（npm 的），
client-vue/package.json 里却写着 packageManager: pnpm@... —— 两套锁文件口径混用。
更要命的是：机器上没装 pnpm 时 find_pnpm() 回退到全局 "pnpm"，
该命令不存在 -> run() 直接 sys.exit(1)，**整个启动脚本死掉**（连报错都难看）。
现在：package.json 去掉 packageManager 字段，锁文件只留 package-lock.json，
安装走 npm ci（严格按锁文件），锁文件与 package.json 不同步时回退 npm install。
"""
import os, sys, subprocess, shutil, platform

ROOT = os.path.dirname(os.path.abspath(__file__))
CLIENT = os.path.join(ROOT, '..', 'client-vue')

def run(cmd, cwd=None, shell=False):
    print(f'  -> {" ".join(cmd) if isinstance(cmd, list) else cmd}')
    result = subprocess.run(cmd, cwd=cwd or ROOT, shell=shell)
    if result.returncode != 0:
        print(f'\n[FAIL] 命令执行失败，退出码: {result.returncode}')
        sys.exit(1)

def run_soft(cmd, cwd=None, shell=False):
    """跑一条命令但**不因失败退出**，返回退出码（用于 npm ci -> npm install 的回退）。"""
    print('  -> %s' % (' '.join(cmd) if isinstance(cmd, list) else cmd))
    result = subprocess.run(cmd, cwd=cwd or ROOT, shell=shell)
    return result.returncode


def find_npm():
    """查找 npm。Windows 上实际是 npm.cmd（.cmd 必须 shell=True 才能执行）。"""
    for name in ('npm.cmd', 'npm'):
        found = shutil.which(name)
        if found:
            return found
    return 'npm'


def npm_install():
    """装前端依赖：优先 npm ci（严格按 package-lock.json），失败回退 npm install。"""
    npm = find_npm()
    shell = (platform.system() == 'Windows')
    rc = run_soft([npm, 'ci', '--no-audit', '--no-fund'], cwd=CLIENT, shell=shell)
    if rc != 0:
        print('  [警告] npm ci 失败（锁文件与 package.json 不同步？），回退 npm install')
        run_soft([npm, 'install', '--no-audit', '--no-fund'], cwd=CLIENT, shell=shell)

def find_python():
    for name in ['python3', 'python']:
        if shutil.which(name):
            return name
    print('[FAIL] 未找到 Python，请先安装 Python 3.9+')
    sys.exit(1)

def find_pip():
    python = find_python()
    # 尝试 pip3 / pip
    for name in ['pip3', 'pip']:
        if shutil.which(name):
            return name, python
    # fallback: python -m pip
    return f'{python} -m pip', python

# ---- 1. 构建前端 ----
print('[1/4] Building frontend...')
if not os.path.exists(os.path.join(CLIENT, 'node_modules')):
    print('  Installing frontend dependencies...')
    npm_install()

npm = find_npm()
run([npm, 'run', 'build'], cwd=CLIENT, shell=(platform.system() == 'Windows'))

# ---- 2. 检查 Python ----
print('\n[2/4] Checking Python...')
python = find_python()
run([python, '--version'])

# ---- 3. 安装 Python 依赖 ----
print('\n[3/4] Installing Python dependencies...')
pip, _ = find_pip()
if isinstance(pip, str) and ' ' in pip:
    run(f'{pip} install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple', shell=True)
else:
    try:
        run([pip, 'install', '-r', 'requirements.txt', '-i', 'https://pypi.tuna.tsinghua.edu.cn/simple'])
    except SystemExit:
        run([pip, 'install', '-r', 'requirements.txt'])

# ---- 4. 启动服务 ----
print('\n[4/4] Starting FastAPI...')
print('  http://localhost:3003')
print('  API docs: http://localhost:3003/docs')
print()

run([python, 'run.py'])

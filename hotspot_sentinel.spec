# -*- mode: python ; coding: utf-8 -*-
"""热点哨兵 Windows 单文件 exe 打包配置（PyInstaller onefile + windowed）。

打包命令（在隔离的构建环境 .venv-packaging 中执行）：
    python -m PyInstaller --clean --noconfirm hotspot_sentinel.spec

要点：
- onefile（EXE 内直接包含 binaries/zipfiles/datas，无 COLLECT），console=False
  （windowed，pythonw 场景，输出重定向由 app._setup_stdout 处理）。
- 运行目录判定在 app._runtime_base_dir()：frozen 时数据使用 exe 旁 data/
  （settings.json / sentinel.db / 各缓存与日志），重启持久；onefile 临时
  解包目录（_MEIPASS）只用于代码与随包资源。
- 随包分发代码、托盘图标 assets/tray.ico 与公开虚构演示数据
  data/demo_articles.json（frozen 时经 app._demo_articles_path() 从
  _MEIPASS/data/ 读取，供 --demo 与 --self-test 使用）；除该演示文件外
  绝不打包 data/ 其他内容，因此 settings.json、sources.json、scoring.json、
  sentinel.db、sentinel.log、preferences.json、tags.json、任何 cache 文件
  与 API key 都不会进入 exe。
- strip 在 Windows 上不适用（保持 False）；不启用 UPX（避免误压缩/报毒
  误报），调试符号关闭。
- 产物名带版本号：EXE name 取自 news_sentinel.version.EXE_STEM（当前
  HotspotSentinel-v1.0.3），与 app.py --version 输出同源，发版只改
  news_sentinel/version.py 一处。
"""

import sys

# PyInstaller 注入 SPECPATH = spec 文件所在目录；加入 sys.path 以导入版本号
# （构建命令在项目根目录执行时 news_sentinel 也可经 cwd 导入，双保险）。
sys.path.insert(0, SPECPATH)
from news_sentinel.version import EXE_STEM  # noqa: E402

from PyInstaller.utils.hooks import collect_submodules

a = Analysis(
    ['app.py'],
    pathex=[],
    binaries=[],
    # 仅随包分发两类公开资源（运行时定位见 app._demo_articles_path）：
    # - assets/tray.ico：托盘/窗体图标；
    # - data/demo_articles.json：公开虚构演示数据（--demo / --self-test 用）。
    # data/ 下其余文件（settings/sources/scoring/sentinel.db/日志/偏好/标签/
    # 各缓存）均为用户数据，一律不得进入 exe。
    datas=[('assets/tray.ico', 'assets'),
           ('data/demo_articles.json', 'data')],
    # news_sentinel 子模块含函数内延迟导入（如 news_sentinel.ui），显式收集
    # 避免动态导入漏打包；tkinter 由 PyInstaller 内置 hook 处理。
    hiddenimports=collect_submodules('news_sentinel'),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name=EXE_STEM,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='assets/tray.ico',
)

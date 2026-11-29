"""热点哨兵版本号（唯一事实来源）。

- `__version__`：程序版本（当前 v1.0.3）；
- `EXE_STEM`：PyInstaller 产物名（hotspot_sentinel.spec 的 EXE name 直接引用，
  与 --version 输出、历史窗口标题保持同一来源，发版只改这一个文件）。
"""

__version__ = "1.0.3"

EXE_STEM = f"HotspotSentinel-v{__version__}"

"""Windows 原生系统托盘（通知区域）支持：标准库 ctypes 调用 Win32 API，无第三方依赖。

职责与约定：
- 在独立线程（tray-icon）内创建隐藏消息窗口（HWND_MESSAGE），用 Shell_NotifyIconW
  添加图标；GetMessage 消息循环也运行在该线程。
- 托盘事件绝不直接操作 tkinter：所有动作以 ("tray", action) 消息投递到
  actions_queue，由 SentinelApp 在 Tk 主线程轮询执行。
- 交互：左键双击打开历史主窗口；右键弹出菜单
  （打开历史 / 设置 / 暂停(恢复)推送 / 退出）。只有"退出"或 stop() 会结束线程。
- 非 Windows 或初始化失败时 start() 返回 False，调用方应回退到右上角入口。

x64 注意事项（实现已处理，改动时请保持）：
- WNDPROC/WPARAM/LPARAM 必须使用指针宽度的整数类型；WNDPROC 回调对象必须长期
  持有（self._wndproc_ref），否则被垃圾回收后消息处理会崩溃。
- 所有可能返回句柄的 API 必须显式设置 restype，避免默认 32 位 int 截断 64 位句柄。
- NOTIFYICONDATAW 按完整结构体声明并设置 cbSize=sizeof；NIM_DELETE 在 WM_CLOSE 与
  WM_DESTROY 中执行，保证退出时移除图标。
"""
from __future__ import annotations

import logging
import os
import struct
import sys
import threading
import zlib
from pathlib import Path

log = logging.getLogger("news_sentinel.tray")

IS_WINDOWS = sys.platform == "win32"

# ---- 投递到 SentinelApp 队列的动作名（消息形如 ("tray", action)） ----
TRAY_MSG_PREFIX = "tray"
ACTION_OPEN_HISTORY = "open_history"
ACTION_OPEN_SETTINGS = "open_settings"
ACTION_TOGGLE_PAUSE = "toggle_pause"
ACTION_QUIT = "quit"

# ---- 托盘右键菜单命令 ID 与动作映射 ----
MENU_OPEN_HISTORY = 1
MENU_OPEN_SETTINGS = 2
MENU_TOGGLE_PAUSE = 3
MENU_QUIT = 4
MENU_COMMANDS = {
    MENU_OPEN_HISTORY: ACTION_OPEN_HISTORY,
    MENU_OPEN_SETTINGS: ACTION_OPEN_SETTINGS,
    MENU_TOGGLE_PAUSE: ACTION_TOGGLE_PAUSE,
    MENU_QUIT: ACTION_QUIT,
}

TOOLTIP_RUNNING = "热点哨兵｜运行中"
TOOLTIP_PAUSED = "热点哨兵｜已暂停"

# ---- 退出兜底看门狗：正常退出流程卡住时强制结束当前进程 ----
EXIT_WATCHDOG_SECONDS = 3.0


def arm_exit_watchdog() -> threading.Timer:
    """布防退出看门狗：超时后强制结束当前进程，保证退出不再完全依赖 Tk 主线程。

    只允许在明确退出时调用（TrayIcon._emit(ACTION_QUIT) / SentinelApp.shutdown），
    正常采集/运行期间绝不布防。os._exit 以模块属性动态调用（os._exit(0)），
    便于测试 patch；daemon=True 使计时线程不阻止解释器正常退出。
    """
    def _force_exit() -> None:
        log.warning("正常退出超时（%.1f 秒未完成清理），执行强制退出",
                    EXIT_WATCHDOG_SECONDS)
        os._exit(0)  # 只结束当前进程；绕过可能已卡死的主线程

    timer = threading.Timer(EXIT_WATCHDOG_SECONDS, _force_exit)
    timer.daemon = True
    timer.start()
    return timer

# ---- 图标资产 ----
ICON_SIZE = 32
BG_RGBA = (123, 17, 18, 255)    # 深红方块，与界面主色 #7B1112 一致
FG_RGBA = (255, 255, 255, 255)  # 白色感叹号


def default_icon_asset_path() -> Path:
    """项目根目录下 assets/tray.ico 的预期路径。"""
    return Path(__file__).resolve().parents[1] / "assets" / "tray.ico"


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return (struct.pack(">I", len(data)) + tag + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))


def generate_tray_ico_bytes(size: int = ICON_SIZE) -> bytes:
    """用标准库生成 PNG-in-ICO：size×size 红色方块 + 白色感叹号（竖条 + 圆点）。"""
    bar_w = 4
    cx0 = size // 2 - bar_w // 2
    cx1 = cx0 + bar_w
    bar_y0, bar_y1 = size // 5, size * 3 // 5          # 竖条
    dot_y0, dot_y1 = size * 23 // 32, size * 27 // 32  # 圆点
    pixels = [[BG_RGBA] * size for _ in range(size)]
    for y in range(bar_y0, bar_y1):
        for x in range(cx0, cx1):
            pixels[y][x] = FG_RGBA
    for y in range(dot_y0, dot_y1):
        for x in range(cx0, cx1):
            pixels[y][x] = FG_RGBA
    raw = b"".join(
        b"\x00" + b"".join(struct.pack("4B", *px) for px in row)
        for row in pixels
    )
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)  # 8bit RGBA
    png = (b"\x89PNG\r\n\x1a\n"
           + _png_chunk(b"IHDR", ihdr)
           + _png_chunk(b"IDAT", zlib.compress(raw, 9))
           + _png_chunk(b"IEND", b""))
    icondir = struct.pack("<HHH", 0, 1, 1)                     # reserved, type=icon, count=1
    entry = struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0,
                        1, 32, len(png), 22)                   # planes=1, bpp=32, offset=22
    return icondir + entry + png


def ensure_tray_ico_asset(path: Path) -> Path | None:
    """确保托盘图标资产存在（缺失时用标准库生成）；失败返回 None。"""
    try:
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(generate_tray_ico_bytes())
        return path
    except OSError:
        log.warning("托盘图标资产不可用：%s", path, exc_info=True)
        return None


# =========================================================================
# Win32 API（仅 Windows 上定义；其余平台 TrayIcon.start() 直接返回 False）
# =========================================================================
if IS_WINDOWS:
    import ctypes

    _HANDLE = ctypes.c_void_p
    _LRESULT = ctypes.c_ssize_t
    _WPARAM = ctypes.c_size_t
    _LPARAM = ctypes.c_ssize_t

    WNDPROC = ctypes.WINFUNCTYPE(_LRESULT, _HANDLE, ctypes.c_uint, _WPARAM, _LPARAM)

    class POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    class MSG(ctypes.Structure):
        _fields_ = [("hwnd", _HANDLE), ("message", ctypes.c_uint),
                    ("wParam", _WPARAM), ("lParam", _LPARAM),
                    ("time", ctypes.c_uint32), ("pt", POINT),
                    ("lPrivate", ctypes.c_uint32)]

    class WNDCLASSEXW(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("style", ctypes.c_uint),
                    ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                    ("cbWndExtra", ctypes.c_int), ("hInstance", _HANDLE),
                    ("hIcon", _HANDLE), ("hCursor", _HANDLE),
                    ("hbrBackground", _HANDLE), ("lpszMenuName", ctypes.c_wchar_p),
                    ("lpszClassName", ctypes.c_wchar_p), ("hIconSm", _HANDLE)]

    class NOTIFYICONDATAW(ctypes.Structure):
        # Windows Shell 通知图标完整结构（x64 下句柄为 8 字节，ctypes 按自然对齐处理；
        # cbSize 必须取 sizeof(NOTIFYICONDATAW)）。
        _fields_ = [("cbSize", ctypes.c_uint32), ("hWnd", _HANDLE),
                    ("uID", ctypes.c_uint), ("uFlags", ctypes.c_uint),
                    ("uCallbackMessage", ctypes.c_uint), ("hIcon", _HANDLE),
                    ("szTip", ctypes.c_wchar * 128), ("dwState", ctypes.c_uint32),
                    ("dwStateMask", ctypes.c_uint32),
                    ("szInfo", ctypes.c_wchar * 256),
                    ("uVersion", ctypes.c_uint),  # 与 dwTimeout 构成 4 字节 union
                    ("szInfoTitle", ctypes.c_wchar * 64),
                    ("dwInfoFlags", ctypes.c_uint32),
                    ("guidItem", ctypes.c_ubyte * 16),  # GUID：16 字节数组（本程序用 uID 定位，置零）
                    ("hBalloonIcon", _HANDLE)]          # 气泡图标句柄（不弹气泡，置零）

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    # --- 原型：凡返回句柄者必须显式 restype，防止 64 位句柄被截断 ---
    _kernel32.GetModuleHandleW.restype = _HANDLE
    _kernel32.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
    _user32.RegisterWindowMessageW.restype = ctypes.c_uint
    _user32.RegisterWindowMessageW.argtypes = [ctypes.c_wchar_p]
    _user32.RegisterClassExW.restype = ctypes.c_uint16  # ATOM
    _user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
    _user32.UnregisterClassW.restype = ctypes.c_int
    _user32.UnregisterClassW.argtypes = [ctypes.c_wchar_p, _HANDLE]
    _user32.CreateWindowExW.restype = _HANDLE
    _user32.CreateWindowExW.argtypes = [
        ctypes.c_uint32, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        _HANDLE, _HANDLE, _HANDLE, _HANDLE]
    _user32.DestroyWindow.restype = ctypes.c_int
    _user32.DestroyWindow.argtypes = [_HANDLE]
    _user32.DefWindowProcW.restype = _LRESULT
    _user32.DefWindowProcW.argtypes = [_HANDLE, ctypes.c_uint, _WPARAM, _LPARAM]
    _user32.GetMessageW.restype = ctypes.c_long  # 0=WM_QUIT，-1=出错
    _user32.GetMessageW.argtypes = [ctypes.POINTER(MSG), _HANDLE,
                                    ctypes.c_uint, ctypes.c_uint]
    _user32.TranslateMessage.restype = ctypes.c_int
    _user32.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
    _user32.DispatchMessageW.restype = _LRESULT
    _user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
    _user32.PostQuitMessage.restype = None
    _user32.PostQuitMessage.argtypes = [ctypes.c_int]
    _user32.PostMessageW.restype = ctypes.c_int
    _user32.PostMessageW.argtypes = [_HANDLE, ctypes.c_uint, _WPARAM, _LPARAM]
    _user32.SetForegroundWindow.restype = ctypes.c_int
    _user32.SetForegroundWindow.argtypes = [_HANDLE]
    _user32.GetCursorPos.restype = ctypes.c_int
    _user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
    _user32.CreatePopupMenu.restype = _HANDLE
    _user32.CreatePopupMenu.argtypes = []
    _user32.AppendMenuW.restype = ctypes.c_int
    _user32.AppendMenuW.argtypes = [_HANDLE, ctypes.c_uint, _WPARAM, ctypes.c_wchar_p]
    _user32.TrackPopupMenu.restype = ctypes.c_int  # TPM_RETURNCMD 时返回命令 ID
    _user32.TrackPopupMenu.argtypes = [_HANDLE, ctypes.c_uint, ctypes.c_long,
                                       ctypes.c_long, ctypes.c_long, _HANDLE, _HANDLE]
    _user32.DestroyMenu.restype = ctypes.c_int
    _user32.DestroyMenu.argtypes = [_HANDLE]
    _user32.LoadImageW.restype = _HANDLE
    _user32.LoadImageW.argtypes = [_HANDLE, ctypes.c_wchar_p, ctypes.c_uint,
                                   ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    _user32.LoadIconW.restype = _HANDLE
    _user32.LoadIconW.argtypes = [_HANDLE, _HANDLE]  # 第二参数可为 MAKEINTRESOURCE 整数
    _user32.DestroyIcon.restype = ctypes.c_int
    _user32.DestroyIcon.argtypes = [_HANDLE]
    _shell32.Shell_NotifyIconW.restype = ctypes.c_int
    _shell32.Shell_NotifyIconW.argtypes = [ctypes.c_uint32, ctypes.c_void_p]

    # --- 常量 ---
    WM_NULL = 0x0000
    WM_DESTROY = 0x0002
    WM_CLOSE = 0x0010
    WM_LBUTTONUP = 0x0202
    WM_LBUTTONDBLCLK = 0x0203
    WM_RBUTTONUP = 0x0205
    WM_APP = 0x8000
    WM_TRAY_CALLBACK = WM_APP + 1   # 托盘鼠标回调
    WM_TRAY_SET_TIP = WM_APP + 2    # 线程安全地更新 tooltip（wParam=paused）

    CS_DBLCLKS = 0x0008             # 窗口类需此风格才能收到 WM_LBUTTONDBLCLK

    NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
    NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_SHOWTIP = 0x1, 0x2, 0x4, 0x80
    IMAGE_ICON, LR_LOADFROMFILE = 1, 0x00000010
    IDI_APPLICATION = 32512
    HWND_MESSAGE = -3
    MF_STRING, MF_SEPARATOR = 0x0000, 0x0800
    TPM_RIGHTBUTTON, TPM_NONOTIFY, TPM_RETURNCMD = 0x0002, 0x0080, 0x0100


class TrayIcon:
    """单个系统托盘图标；start / set_paused / stop 可从任意线程调用。

    图标与消息循环由内部线程拥有；与 Tk 交互的动作只经 actions_queue 投递。
    """

    def __init__(self, actions_queue, tooltip_running: str = TOOLTIP_RUNNING,
                 tooltip_paused: str = TOOLTIP_PAUSED,
                 icon_path: Path | None = None):
        self.actions_queue = actions_queue
        self._tooltip_running = tooltip_running
        self._tooltip_paused = tooltip_paused
        self._icon_path = Path(icon_path) if icon_path else default_icon_asset_path()
        self._paused = False  # 启动前由主线程写；启动后归托盘线程所有（经窗口消息修改）
        self._thread: threading.Thread | None = None
        self._exit_watchdog: threading.Timer | None = None  # 退出兜底（仅 quit 时布防）
        self._ready_event = threading.Event()
        self._ready_ok = False
        self.icon_deleted = False    # NIM_DELETE 路径是否执行过（供测试断言）
        self._icon_added = False
        self._icon_shared = False
        self._hwnd = None
        self._hicon = None
        self._nid = None
        self._hinstance = None
        self._class_name = ""
        self._wm_taskbar_created = 0
        self._wndproc_ref = None  # 必须长期持有，防止回调被垃圾回收

    # ---------- 公共 API（任意线程） ----------
    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def window_class_name(self) -> str:
        return self._class_name

    def is_ready(self) -> bool:
        return self._ready_ok

    def start(self, timeout: float = 5.0) -> bool:
        """启动托盘线程并等待就绪；失败返回 False（调用方回退到右上角入口）。"""
        if not IS_WINDOWS:
            log.info("当前非 Windows 平台，托盘不可用")
            return False
        if self._thread is not None:
            return self.is_ready()
        self._wndproc_ref = WNDPROC(self._wndproc)
        self._thread = threading.Thread(target=self._run, name="tray-icon", daemon=True)
        self._thread.start()
        self._ready_event.wait(timeout)
        if not self._ready_ok:
            log.warning("系统托盘启动失败（Shell_NotifyIconW/窗口创建失败）")
        return self._ready_ok and self.alive

    def set_paused(self, paused: bool) -> None:
        """更新 tooltip 与菜单文案（经窗口消息由托盘线程执行，线程安全）。"""
        if self._hwnd is None:
            self._paused = bool(paused)  # 尚未启动：先记下，添加图标时生效
            return
        _user32.PostMessageW(self._hwnd, WM_TRAY_SET_TIP, 1 if paused else 0, 0)

    def stop(self, timeout: float = 5.0) -> bool:
        """移除图标并结束托盘线程；返回线程是否已在超时内退出。"""
        if self._thread is None:
            return True
        if self._hwnd is not None and IS_WINDOWS:
            _user32.PostMessageW(self._hwnd, WM_CLOSE, 0, 0)
        self._thread.join(timeout)
        return not self._thread.is_alive()

    def __enter__(self) -> "TrayIcon":
        return self

    def __exit__(self, *exc_info) -> None:
        self.stop()

    # ---------- 内部实现（托盘线程） ----------
    def _run(self) -> None:
        try:
            self._init_window()
            self._ready_ok = self._add_icon()
        except Exception:
            log.exception("托盘初始化异常")
            self._ready_ok = False
        finally:
            self._ready_event.set()
        if not self._ready_ok:
            self._cleanup_window()
            return
        msg = MSG()
        lpmsg = ctypes.byref(msg)
        while True:
            n = _user32.GetMessageW(lpmsg, None, 0, 0)
            if n <= 0:  # 0 = WM_QUIT；-1 = 出错
                break
            _user32.TranslateMessage(lpmsg)
            _user32.DispatchMessageW(lpmsg)
        self._cleanup_window()

    def _init_window(self) -> None:
        self._hinstance = _kernel32.GetModuleHandleW(None)
        self._wm_taskbar_created = _user32.RegisterWindowMessageW("TaskbarCreated")
        self._class_name = f"NewsSentinelTrayWnd_{os.getpid()}_{id(self):x}"
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.style = CS_DBLCLKS  # 允许双击送达窗口过程（旧版托盘鼠标回调依赖）
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = self._hinstance
        wc.lpszClassName = self._class_name
        if not _user32.RegisterClassExW(ctypes.byref(wc)):
            raise OSError(f"RegisterClassExW 失败 (GetLastError={ctypes.get_last_error()})")
        hwnd = _user32.CreateWindowExW(
            0, self._class_name, "热点哨兵托盘", 0,
            0, 0, 0, 0, _HANDLE(HWND_MESSAGE), None, self._hinstance, None)
        if not hwnd:
            raise OSError(f"CreateWindowExW 失败 (GetLastError={ctypes.get_last_error()})")
        self._hwnd = hwnd

    def _load_icon(self):
        ico = ensure_tray_ico_asset(self._icon_path)
        if ico is not None:
            hicon = _user32.LoadImageW(None, str(ico), IMAGE_ICON,
                                       ICON_SIZE, ICON_SIZE, LR_LOADFROMFILE)
            if hicon:
                self._icon_shared = False
                return hicon
        log.warning("托盘图标文件不可用，回退到系统默认图标")
        hicon = _user32.LoadIconW(None, _HANDLE(IDI_APPLICATION))  # IDI_APPLICATION
        self._icon_shared = True
        return hicon

    def _add_icon(self) -> bool:
        hicon = self._load_icon()
        if not hicon:
            log.warning("无法取得托盘图标（LoadImage/LoadIcon 均失败）")
            return False
        self._hicon = hicon
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP | NIF_SHOWTIP
        nid.uCallbackMessage = WM_TRAY_CALLBACK
        nid.hIcon = hicon
        nid.szTip = self._tooltip_paused if self._paused else self._tooltip_running
        if not _shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)):
            log.warning("Shell_NotifyIconW(NIM_ADD) 失败 (GetLastError=%d)",
                        ctypes.get_last_error())
            return False
        self._nid = nid
        self._icon_added = True
        return True

    def _modify_tip(self) -> None:
        if not self._icon_added or self._nid is None:
            return
        self._nid.szTip = self._tooltip_paused if self._paused else self._tooltip_running
        _shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(self._nid))

    def _remove_icon(self) -> None:
        if self._icon_added and self._nid is not None:
            _shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self._nid))
        self._icon_added = False
        self.icon_deleted = True
        if self._hicon and not self._icon_shared:
            _user32.DestroyIcon(self._hicon)
        self._hicon = None

    def _cleanup_window(self) -> None:
        if self._hwnd is not None:
            _user32.DestroyWindow(self._hwnd)
            self._hwnd = None
        if self._class_name and self._hinstance is not None:
            _user32.UnregisterClassW(self._class_name, self._hinstance)

    # ---------- 窗口过程 ----------
    def _wndproc(self, hwnd, msg, wparam, lparam):
        try:
            if msg == self._wm_taskbar_created and self._wm_taskbar_created:
                # 资源管理器重启后托盘图标被移除，重新添加
                if self._icon_added:
                    self._remove_icon()
                self._add_icon()
            elif msg == WM_TRAY_CALLBACK:
                self._on_mouse(lparam)
            elif msg == WM_TRAY_SET_TIP:
                self._paused = bool(wparam)
                self._modify_tip()
            elif msg == WM_CLOSE:
                self._remove_icon()
                _user32.DestroyWindow(hwnd)
                return 0
            elif msg == WM_DESTROY:
                self._remove_icon()  # 双保险：保证退出时 NIM_DELETE 已执行
                _user32.PostQuitMessage(0)
                return 0
        except Exception:
            log.exception("托盘窗口消息处理异常")
        return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _on_mouse(self, lparam) -> None:
        mouse_msg = lparam & 0xFFFF  # 旧版行为：lParam 即鼠标消息
        if mouse_msg == WM_LBUTTONDBLCLK:
            self._emit(ACTION_OPEN_HISTORY)
        elif mouse_msg == WM_RBUTTONUP:
            self._show_menu()

    def _show_menu(self) -> None:
        hwnd = self._hwnd
        menu = _user32.CreatePopupMenu()
        if not menu:
            return
        try:
            _user32.AppendMenuW(menu, MF_STRING, MENU_OPEN_HISTORY, "打开历史")
            _user32.AppendMenuW(menu, MF_STRING, MENU_OPEN_SETTINGS, "设置")
            _user32.AppendMenuW(menu, MF_STRING, MENU_TOGGLE_PAUSE,
                                "恢复推送" if self._paused else "暂停推送")
            _user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            _user32.AppendMenuW(menu, MF_STRING, MENU_QUIT, "退出")
            pt = POINT()
            _user32.GetCursorPos(ctypes.byref(pt))
            # 先置前台，避免点击菜单外区域时菜单不消失（Shell 官方建议做法）
            _user32.SetForegroundWindow(hwnd)
            cmd = _user32.TrackPopupMenu(
                menu, TPM_RETURNCMD | TPM_RIGHTBUTTON | TPM_NONOTIFY,
                pt.x, pt.y, 0, hwnd, None)
            _user32.PostMessageW(hwnd, WM_NULL, 0, 0)
            action = MENU_COMMANDS.get(cmd)
            if action:
                self._emit(action)
        finally:
            _user32.DestroyMenu(menu)

    def _emit(self, action: str) -> None:
        if action == ACTION_QUIT and self._exit_watchdog is None:
            # 退出兜底：即使 Tk 主线程卡死、队列消息永远无人处理，看门狗也会在
            # 超时后强制结束进程。必须在投递队列之前布防；同一实例只布防一次。
            self._exit_watchdog = arm_exit_watchdog()
        try:
            self.actions_queue.put((TRAY_MSG_PREFIX, action))
        except Exception:
            log.exception("托盘动作投递失败")

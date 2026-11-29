"""托盘测试：ICO 生成字节的结构校验 + Windows 真实 Shell_NotifyIconW 集成测试。

约定：
- 所有测试不访问网络、不打开托盘菜单（不模拟任何鼠标点击）、不结束本进程外
  的任何进程；stop() 只向自己的隐藏窗口投递 WM_CLOSE 并 join 自己的线程。
- 真实托盘测试在 Windows 上直接调用 Shell_NotifyIconW；若系统返回失败，测试
  明确失败并给出证据（is_ready / icon_deleted / 线程状态），不伪造成功。
"""
from __future__ import annotations

import queue
import struct
import unittest

from news_sentinel import tray as tray_mod


class TestTrayIcoBytes(unittest.TestCase):
    """generate_tray_ico_bytes 必须产出有效 PNG-in-ICO 结构。"""

    def _validate_ico(self, data: bytes, size: int) -> None:
        # ICONDIR：reserved=0, type=1(icon), count=1
        reserved, icon_type, count = struct.unpack_from("<HHH", data, 0)
        self.assertEqual(reserved, 0)
        self.assertEqual(icon_type, 1)
        self.assertEqual(count, 1)
        # ICONDIRENTRY：width, height, colors, reserved, planes, bpp, bytes, offset
        w, h, colors, _res, planes, bpp, nbytes, offset = struct.unpack_from(
            "<BBBBHHII", data, 6)
        self.assertEqual((w % 256, h % 256), (size % 256, size % 256))
        self.assertEqual(colors, 0)
        self.assertEqual(planes, 1)
        self.assertEqual(bpp, 32)
        self.assertEqual(offset, 22)  # 6 字节 ICONDIR + 16 字节 ICONDIRENTRY
        png = data[offset:]
        self.assertGreater(len(png), 0)
        self.assertEqual(len(png), nbytes, "ICONDIRENTRY 记录的 PNG 长度必须一致")
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"), "PNG 签名无效")
        # IHDR：宽高与请求一致，8bit RGBA
        png_w, png_h, _depth, color_type = struct.unpack_from(">IIBB", png, 16)
        self.assertEqual((png_w, png_h), (size, size))
        self.assertEqual(color_type, 6)

    def test_default_size_header_and_png(self):
        self._validate_ico(tray_mod.generate_tray_ico_bytes(32), 32)

    def test_other_size_header_and_png(self):
        self._validate_ico(tray_mod.generate_tray_ico_bytes(16), 16)

    def test_asset_matches_generator(self):
        path = tray_mod.default_icon_asset_path()
        if not path.exists():
            self.skipTest(f"图标资产不存在（首次运行会自动生成）：{path}")
        self.assertEqual(path.read_bytes(), tray_mod.generate_tray_ico_bytes(32),
                         "assets/tray.ico 与生成器输出不一致")


@unittest.skipUnless(tray_mod.IS_WINDOWS, "仅 Windows 上可测真实系统托盘")
class TestTrayIconLive(unittest.TestCase):
    """真实 Shell_NotifyIconW 集成：start 后图标就绪，stop 后图标移除、线程退出。"""

    def _make_icon(self) -> tray_mod.TrayIcon:
        icon = tray_mod.TrayIcon(queue.Queue())
        # 保险：即使断言中途失败，也保证移除图标并结束线程
        self.addCleanup(icon.stop, 5.0)
        return icon

    def test_start_ready_then_stop_deletes_icon(self):
        icon = self._make_icon()
        started = icon.start(timeout=5.0)
        # 证据不充分即失败，绝不伪造成功
        self.assertTrue(started, msg=(
            f"托盘启动失败证据: is_ready={icon.is_ready()} alive={icon.alive} "
            f"icon_deleted={icon.icon_deleted} hwnd_set={icon._hwnd is not None} "
            f"class={icon.window_class_name!r}"))
        self.assertTrue(icon.is_ready(), "start 返回 True 但 is_ready 为假")
        self.assertTrue(icon.alive, "托盘线程应在运行")

        stopped = icon.stop(timeout=5.0)
        self.assertTrue(stopped, msg=(
            f"stop 超时证据: alive={icon.alive} icon_deleted={icon.icon_deleted}"))
        self.assertFalse(icon.alive, "托盘线程应已退出")
        self.assertTrue(icon.icon_deleted, "NIM_DELETE 路径应执行过（icon_deleted=True）")

    def test_stop_is_idempotent(self):
        icon = self._make_icon()
        self.assertTrue(icon.start(timeout=5.0),
                        msg=f"托盘启动失败: is_ready={icon.is_ready()} alive={icon.alive}")
        self.assertTrue(icon.stop(timeout=5.0))
        self.assertTrue(icon.stop(timeout=5.0), "对已停止的托盘再次 stop 应直接返回 True")
        self.assertFalse(icon.alive)
        self.assertTrue(icon.icon_deleted)

    def test_stop_before_start_is_safe(self):
        icon = tray_mod.TrayIcon(queue.Queue())
        self.assertTrue(icon.stop(timeout=5.0),
                        "未启动过的托盘 stop 也应幂等返回 True")


if __name__ == "__main__":
    unittest.main()

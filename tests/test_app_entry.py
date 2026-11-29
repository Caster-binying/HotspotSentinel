"""app.py 命令行入口与版本号回归测试（不启动真实 GUI，mock.patch app.run_ui）：

- main([]) 无参数默认托盘驻留：use_tray=True、不自动打开历史主窗口
  （v1.0.0 起 exe 不得再默认创建右上角“热点｜在线”边缘入口遮挡关闭按钮）；
- main(['--tray']) 与默认完全一致（兼容不变）；
- main(['--ui-smoke']) 默认托盘形态：use_tray=True、不开历史窗口、3000ms
  自动退出；--ui-smoke --tray 行为不变；
- main(['--window']) 显式走旧桌面调试形态（use_tray=False + 自动打开历史）；
- --tray 与 --window 互斥：同时给出时 argparse error 退出（非 0）；
- --version 输出包含 news_sentinel.version.__version__（1.0.3）后正常退出（0）；
- SentinelApp.__init__ / app.run_ui 的签名默认值同为托盘形态（直接调用时的
  防回归默认）；
- 版本与产物名一致：news_sentinel/version.py 的 __version__/EXE_STEM 与
  hotspot_sentinel.spec 的 EXE name 同源（spec 经 import 引用 EXE_STEM）；
- 包级版本同源：news_sentinel/__init__.py 重新导出 version.__version__ /
  EXE_STEM，不再保留独立硬编码旧版本。

全部用例不创建 Tk 主循环、不联网、不读写真实用户数据。
"""
from __future__ import annotations

import contextlib
import inspect
import io
import unittest
from pathlib import Path
from unittest import mock

import app
import news_sentinel
from news_sentinel import version
from news_sentinel.ui import SentinelApp

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class MainArgsTests(unittest.TestCase):
    """main() 分发：默认托盘、--tray / --ui-smoke / --window / 互斥 / --version。"""

    def _run_ui_mock(self):
        return mock.patch.object(app, "run_ui")

    def test_main_no_args_defaults_to_tray_without_history(self):
        with self._run_ui_mock() as run_ui_mock:
            rc = app.main([])
        self.assertEqual(rc, run_ui_mock.return_value)
        run_ui_mock.assert_called_once_with(use_tray=True, open_history_on_start=False)

    def test_main_tray_keeps_tray_behavior(self):
        with self._run_ui_mock() as run_ui_mock:
            app.main(["--tray"])
        run_ui_mock.assert_called_once_with(use_tray=True, open_history_on_start=False)

    def test_main_ui_smoke_defaults_to_tray_and_3000ms(self):
        with self._run_ui_mock() as run_ui_mock:
            app.main(["--ui-smoke"])
        run_ui_mock.assert_called_once_with(auto_close_ms=3000, use_tray=True,
                                            open_history_on_start=False)

    def test_main_ui_smoke_with_tray_unchanged(self):
        with self._run_ui_mock() as run_ui_mock:
            app.main(["--ui-smoke", "--tray"])
        run_ui_mock.assert_called_once_with(auto_close_ms=3000, use_tray=True,
                                            open_history_on_start=False)

    def test_main_window_is_legacy_debug_shape(self):
        with self._run_ui_mock() as run_ui_mock:
            app.main(["--window"])
        run_ui_mock.assert_called_once_with(use_tray=False, open_history_on_start=True)

    def test_tray_and_window_are_mutually_exclusive(self):
        with self._run_ui_mock() as run_ui_mock, \
                contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit) as ctx:
            app.main(["--tray", "--window"])
        self.assertNotEqual(ctx.exception.code, 0, "--tray 与 --window 同时使用必须报错退出")
        run_ui_mock.assert_not_called()

    def test_version_flag_prints_version_and_exits_zero(self):
        buf = io.StringIO()
        with self._run_ui_mock() as run_ui_mock, \
                contextlib.redirect_stdout(buf), \
                self.assertRaises(SystemExit) as ctx:
            app.main(["--version"])
        self.assertEqual(ctx.exception.code, 0, "--version 应正常退出")
        self.assertIn("1.0.3", buf.getvalue())
        self.assertIn(version.__version__, buf.getvalue())
        run_ui_mock.assert_not_called()

    def test_other_flags_dispatch_before_ui(self):
        for flag, runner in (("--self-test", "run_self_test"),
                             ("--demo", "run_demo"), ("--once", "run_once")):
            with mock.patch.object(app, runner, return_value=0) as runner_mock, \
                    self._run_ui_mock() as run_ui_mock:
                rc = app.main([flag])
            self.assertEqual(rc, 0)
            runner_mock.assert_called_once()
            run_ui_mock.assert_not_called()


class DefaultSignaturesTests(unittest.TestCase):
    """SentinelApp / run_ui 签名默认值：托盘形态作为直接调用时的防回归默认。"""

    def test_run_ui_defaults_to_tray_shape(self):
        sig = inspect.signature(app.run_ui)
        self.assertIs(sig.parameters["use_tray"].default, True)
        self.assertIs(sig.parameters["open_history_on_start"].default, False)
        self.assertIsNone(sig.parameters["auto_close_ms"].default)

    def test_sentinel_app_defaults_to_tray_shape(self):
        sig = inspect.signature(SentinelApp.__init__)
        self.assertIs(sig.parameters["use_tray"].default, True)
        self.assertIs(sig.parameters["open_history_on_start"].default, False)


class VersionConsistencyTests(unittest.TestCase):
    """版本号唯一来源与 spec 产物名一致。"""

    def test_version_module_values(self):
        self.assertEqual(version.__version__, "1.0.3")
        self.assertEqual(version.EXE_STEM, "HotspotSentinel-v1.0.3")
        self.assertEqual(version.EXE_STEM, f"HotspotSentinel-v{version.__version__}")

    def test_app_uses_version_module(self):
        self.assertEqual(app.APP_VERSION, version.__version__)

    def test_package_version_reexports_version_module(self):
        self.assertEqual(news_sentinel.__version__, "1.0.3")
        self.assertEqual(news_sentinel.__version__, version.__version__)
        self.assertEqual(news_sentinel.EXE_STEM, version.EXE_STEM)

    def test_spec_exe_name_wired_to_version_source(self):
        spec_text = (PROJECT_ROOT / "hotspot_sentinel.spec").read_text(encoding="utf-8")
        self.assertIn("from news_sentinel.version import EXE_STEM", spec_text,
                      "spec 必须经 news_sentinel.version 引用产物名（唯一来源）")
        self.assertIn("name=EXE_STEM", spec_text, "EXE 产物名必须取自 EXE_STEM")
        self.assertNotIn("name='HotspotSentinel'", spec_text,
                         "旧的未带版本号产物名不得残留")


if __name__ == "__main__":
    unittest.main()

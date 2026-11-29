"""frozen（PyInstaller 打包）运行目录判定单元测试。

模拟 sys.frozen / sys.executable（全程 mock，不写真实 data/，不真正打包）：
- frozen 时 BASE_DIR 为 exe 所在目录，数据目录是 exe 旁 data/（可写、重启持久）；
- frozen 时公开虚构演示资源随包内嵌于 _MEIPASS/data/（app._demo_articles_path）；
- 源码运行保持 app.py 所在目录，行为与旧版完全一致。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import app


class FrozenPathTests(unittest.TestCase):
    def test_frozen_base_dir_is_exe_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe_dir = Path(tmp) / "dist"
            exe_dir.mkdir()
            fake_exe = exe_dir / "HotspotSentinel.exe"
            fake_exe.write_bytes(b"")  # 仅路径存在性，exe 内容无关
            with mock.patch.object(sys, "frozen", True, create=True), \
                    mock.patch.object(sys, "executable", str(fake_exe)):
                base = app._runtime_base_dir()
            self.assertEqual(base, exe_dir.resolve(),
                             "frozen 时 BASE_DIR 必须是 exe 所在目录")
            data_dir = base / "data"
            self.assertEqual(data_dir, exe_dir.resolve() / "data",
                             "frozen 数据目录必须是 exe 旁 data/（可写、持久）")
            # 数据目录在临时目录内：测试绝不写真实 data/
            self.assertTrue(str(data_dir).startswith(str(Path(tmp).resolve())))

    def test_frozen_ignores_temp_unpack_dir(self):
        """onefile 临时解包目录（_MEIPASS）不得作为数据目录。"""
        with tempfile.TemporaryDirectory() as tmp:
            meipass = Path(tmp) / "_MEI12345"
            exe_dir = Path(tmp) / "dist"
            exe_dir.mkdir()
            fake_exe = exe_dir / "HotspotSentinel.exe"
            fake_exe.write_bytes(b"")
            with mock.patch.object(sys, "frozen", True, create=True), \
                    mock.patch.object(sys, "executable", str(fake_exe)), \
                    mock.patch.object(sys, "_MEIPASS", str(meipass), create=True):
                base = app._runtime_base_dir()
            self.assertEqual(base, exe_dir.resolve())
            self.assertNotIn("_MEI", str(base),
                             "临时解包目录只用于代码与随包资源，不得作为 BASE_DIR")

    def test_source_mode_base_dir_unchanged(self):
        base = app._runtime_base_dir()
        expected = Path(app.__file__).resolve().parent
        self.assertEqual(base, expected, "源码运行 BASE_DIR 保持 app.py 所在目录")
        self.assertEqual(app.BASE_DIR, expected)
        self.assertEqual(app.DATA_DIR, app.BASE_DIR / "data",
                         "DATA_DIR 恒为 BASE_DIR/data（源码与 frozen 一致）")

    def test_no_frozen_attr_treated_as_source_mode(self):
        """未打包（无 sys.frozen 属性）时与源码模式一致。"""
        self.assertFalse(getattr(sys, "frozen", False))
        self.assertEqual(app._runtime_base_dir(),
                         Path(app.__file__).resolve().parent)


    def test_frozen_demo_resource_lives_in_meipass(self):
        """frozen 时公开演示数据随包内嵌于 _MEIPASS/data/，用户数据目录不变。"""
        with tempfile.TemporaryDirectory() as tmp:
            meipass = Path(tmp) / "_MEI67890"
            exe_dir = Path(tmp) / "dist"
            exe_dir.mkdir()
            fake_exe = exe_dir / "HotspotSentinel.exe"
            fake_exe.write_bytes(b"")
            with mock.patch.object(sys, "frozen", True, create=True), \
                    mock.patch.object(sys, "executable", str(fake_exe)), \
                    mock.patch.object(sys, "_MEIPASS", str(meipass), create=True):
                demo_path = app._demo_articles_path()
                base = app._runtime_base_dir()
            self.assertEqual(demo_path, meipass / "data" / "demo_articles.json",
                             "frozen 演示数据必须从随包 _MEIPASS/data/ 读取")
            self.assertFalse(str(demo_path).startswith(str(exe_dir.resolve())),
                             "演示资源属于随包资源，不得落在 exe 旁用户数据目录")
            self.assertEqual(base, exe_dir.resolve(),
                             "演示资源定位不得改变 BASE_DIR（仍是 exe 所在目录）")
            self.assertNotEqual(demo_path.parent.parent, base / "data",
                                "演示资源不得取自 exe 旁用户数据目录 data/")
            self.assertEqual(base / "data" / "demo_articles.json",
                             exe_dir.resolve() / "data" / "demo_articles.json",
                             "frozen 下用户数据目录恒为 exe 旁 data/")

    def test_source_demo_path_unchanged(self):
        """源码运行演示数据路径保持 DATA_DIR/demo_articles.json 不变。"""
        self.assertFalse(getattr(sys, "frozen", False))
        self.assertEqual(app._demo_articles_path(),
                         app.DATA_DIR / "demo_articles.json",
                         "源码模式演示数据仍在项目 data/ 目录")


if __name__ == "__main__":
    unittest.main()

"""任务栏模式的测试：任务栏、托盘的位置和注册表都是假的，不碰真实的窗口。

运行：.venv\\Scripts\\python -m unittest discover -s tests -v
"""
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

import taskbar  # noqa: E402

TB, TRAY, TASKS = 101, 102, 103  # 假的窗口句柄
RECTS = {TB: (0, 2088, 3840, 2160), TRAY: (3300, 2088, 3840, 2160), TASKS: (1500, 2088, 2052, 2160)}  # 4K 150%
MON = (0, 0, 3840, 2160)


class TaskbarThemeTest(unittest.TestCase):
    def test_theme_switch_without_moving(self):
        """换主题时任务栏一点没挪：深→浅、浅→深都要报给网页（以前只有位置碰巧也变了才会发现）。"""
        dark, seen = [True], []
        with patch.object(taskbar, "u32") as u, \
                patch.object(taskbar, "find", return_value=(TB, TRAY, TASKS)), \
                patch.object(taskbar, "rect", side_effect=RECTS.get), \
                patch.object(taskbar, "monitor", return_value=(MON, MON)), \
                patch.object(taskbar, "autohide", return_value=False), \
                patch.object(taskbar, "left_aligned", return_value=False), \
                patch.object(taskbar, "taskbar_dark", side_effect=lambda: dark[0]):
            u.FindWindowW.return_value = TB
            u.IsWindow.return_value = True
            u.GetDpiForWindow.return_value = 144
            k = taskbar.Keeper(999, 8, lambda info: seen.append(info["dark"]), lambda msg: None, self.fail)
            with k.lock:
                k._refind("start")
            self.assertEqual(seen, [True])
            for want in (False, True, False):
                dark[0] = want
                k._watch_geo()  # Keeper 每秒调一次
                self.assertEqual(seen[-1], want)
            k._watch_geo()  # 什么都没变就不再报
            self.assertEqual(seen, [True, False, True, False])
            self.assertTrue(k.info["ok"])


if __name__ == "__main__":
    unittest.main()

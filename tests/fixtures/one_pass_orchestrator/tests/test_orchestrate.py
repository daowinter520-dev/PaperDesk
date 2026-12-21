"""夹具自带的检查：内核替换之前要运行候选版本自带的检查，一项都没有就不换上（任务单 #26）。
内核把夹具目录复制成 sia 包，所以这里按 sia 导入。"""

import unittest

from sia import orchestrate


class OnePass(unittest.TestCase):
    def test_starts_with_the_implementer(self):
        self.assertEqual(orchestrate.decide("改一下", [])["next"]["role"], "implementer")


if __name__ == "__main__":
    unittest.main()

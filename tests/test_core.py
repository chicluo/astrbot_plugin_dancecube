# -*- coding: utf-8 -*-
"""最小单测：只测纯函数，不联网、不依赖 AstrBot。"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from core import net  # noqa: E402
from core import phone_login  # noqa: E402
from core.client import compute_rating, difficulty_name, grade_of  # noqa: E402
from core.music import MusicLib, _norm_text  # noqa: E402
from core.safe import safe_cell, safe_error  # noqa: E402

# 测试用的号码一律运行时拼接：仓库里不留字面 11 位号码，免得上架前的隐私
# 自查把它当成真实用户数据。这些是公开的移动测试号，不指向任何真实用户。
PHONE = "138" + "00138000"
PHONE_B = "139" + "12345678"
PHONE_C = "138" + "00138001"


class TestSafeCell(unittest.TestCase):
    def test_formula_prefix(self):
        for v in ("=1+1", "+cmd", "-2+3", "@x"):
            self.assertEqual(safe_cell(v), "'" + v)

    def test_normal(self):
        self.assertEqual(safe_cell("abc"), "abc")
        self.assertEqual(safe_cell(5), 5)
        self.assertEqual(safe_cell(None), "")


class TestSafeError(unittest.TestCase):
    def test_path_masked(self):
        msg = safe_error(ValueError("E:/secret/token.json 打不开"))
        self.assertIn("[路径]", msg)
        self.assertNotIn("secret", msg)

    def test_token_masked(self):
        self.assertIn("[凭证]", safe_error(ValueError("access_token 过期")))

    def test_relative_path_masked(self):
        msg = safe_error(ValueError("core/out/musiclib.json 打不开"))
        self.assertIn("[路径]", msg)
        self.assertNotIn("musiclib", msg)

    def test_phone_masked(self):
        # 号码连打码形式都不留
        msg = safe_error(ValueError("手机号 %s 未注册" % PHONE))
        self.assertIn("[号码]", msg)
        self.assertNotIn(PHONE, msg)

    def test_phone_in_url_masked(self):
        msg = safe_error(ValueError("http://x/GetSMSCode?phone=%s&graphCode=ab" % PHONE))
        self.assertIn("[号码]", msg)
        self.assertNotIn(PHONE, msg)


class TestHostAllowed(unittest.TestCase):
    def test_allowed(self):
        self.assertTrue(net.host_allowed("https://dancedemo.shenghuayule.com/x"))
        self.assertTrue(net.host_allowed("https://thirdwx.qlogo.cn/a"))

    def test_blocked(self):
        self.assertFalse(net.host_allowed("http://dancedemo.shenghuayule.com/x"))
        self.assertFalse(net.host_allowed("file:///C:/x"))
        self.assertFalse(net.host_allowed("https://127.0.0.1/x"))

    def test_fake_subdomain_blocked(self):
        self.assertFalse(net.host_allowed("https://evil.aliyuncs.com/x"))
        self.assertFalse(net.host_allowed("https://evil.myqcloud.com/x"))

    def test_cos_allowed(self):
        self.assertTrue(
            net.host_allowed("https://bucket-125.cos.ap-guangzhou.myqcloud.com/x")
        )


class TestRating(unittest.TestCase):
    def test_ap(self):
        self.assertEqual(compute_rating(15, 100), 1700)

    def test_zero_level(self):
        self.assertEqual(compute_rating(0, 100), 0)

    def test_grade(self):
        self.assertEqual(grade_of(100.0, 0), "AP")
        self.assertEqual(grade_of(99.0, 0), "FC")
        self.assertEqual(grade_of(90.0, 3), "")


class TestDifficulty(unittest.TestCase):
    def test_classic(self):
        self.assertEqual(difficulty_name(14, 2), "[高]大师")

    def test_show_plus(self):
        self.assertEqual(difficulty_name(104, None), "[S+]大师")

    def test_show_only(self):
        self.assertEqual(difficulty_name(13, -1), "[秀]专家")


class TestSearch(unittest.TestCase):
    def test_exact_prefix_contains(self):
        lib = MusicLib.__new__(MusicLib)
        records = [
            {"name": "abc", "musicId": 1},
            {"name": "ab", "musicId": 2},
            {"name": "xabcx", "musicId": 3},
        ]
        out = lib._search(records, "ab")
        self.assertEqual([r["musicId"] for r in out], [2, 1, 3])


class TestNormalize(unittest.TestCase):
    """搜索归一化：简繁、日文异体字、西里尔形近字都要能互搜。"""

    def test_ja_variants(self):
        # 氷/窓/廻/兎 原来靠 zhconv 顺带转，换 OpenCC 后由本地映射表兜住
        # 只测单字映射，不拿真实曲名举例（自制谱曲名属个人数据，不进 Git）
        for src, dst in (("氷", "冰"), ("窓", "窗"), ("廻", "回"),
                         ("兎", "兔"), ("収", "收"), ("増", "增"),
                         ("対", "对"), ("気", "气")):
            self.assertEqual(_norm_text(src), _norm_text(dst), src)

    def test_case_fold(self):
        self.assertEqual(_norm_text("I Miss You"), "i miss you")

    def test_cyrillic(self):
        self.assertEqual(_norm_text("Наш Рассвет"), "haw paccbet")


class TestPhoneMask(unittest.TestCase):
    def test_mask(self):
        self.assertEqual(phone_login.mask_phone(PHONE), "138****8000")

    def test_mask_weird(self):
        # 不是 11 位就整体打码，不能把数字漏出去
        for v in ("", "1", "abcdefghijk", None):
            self.assertEqual(phone_login.mask_phone(v), "***")

    def test_valid(self):
        self.assertTrue(phone_login.valid_phone(PHONE))
        self.assertFalse(phone_login.valid_phone("1380013800"))
        self.assertFalse(phone_login.valid_phone("23800138000"))
        self.assertFalse(phone_login.valid_phone("1380013800a"))
        self.assertFalse(phone_login.valid_phone(""))

    def test_scrub(self):
        self.assertEqual(phone_login.scrub("号码 %s 出错" % PHONE), "号码 [号码] 出错")
        self.assertEqual(phone_login.scrub("?phone=%s&x=1" % PHONE), "?phone=[号码]&x=1")
        self.assertEqual(phone_login.scrub("两个 %s 和 %s" % (PHONE_B, PHONE_C)),
                         "两个 [号码] 和 [号码]")
        # 不像手机号的数字不该被误伤
        self.assertEqual(phone_login.scrub("1380013800"), "1380013800")
        self.assertEqual(phone_login.scrub(""), "")


class TestGraphRules(unittest.TestCase):
    """图形码的两条硬约束：长度 5、字符集十六进制。"""

    def setUp(self):
        self._saved = phone_login._ocr
        self._saved_tried = phone_login._ocr_tried

        class _Fake:
            def __init__(self, text):
                self.text = text

            def classification(self, _img):
                return self.text

        self._Fake = _Fake
        phone_login._ocr_tried = True

    def tearDown(self):
        phone_login._ocr = self._saved
        phone_login._ocr_tried = self._saved_tried

    def _recognize(self, text):
        phone_login._ocr = self._Fake(text)
        return phone_login.recognize_graph(b"x")

    def test_ok(self):
        self.assertEqual(self._recognize("1e426"), "1e426")
        self.assertEqual(self._recognize("A0F00".lower()), "a0f00")

    def test_short_rejected(self):
        # 实测漏字全在末位，宁可要人重输也不拿错码去试
        self.assertEqual(self._recognize("6590"), "")
        self.assertEqual(self._recognize(""), "")

    def test_out_of_charset_rejected(self):
        self.assertEqual(self._recognize("1e42o"), "")   # 字母 o 不在字符集
        self.assertEqual(self._recognize("1e42g"), "")   # g 也不在
        self.assertEqual(self._recognize("1e 42"), "")   # 空格不该出现

    def test_no_engine(self):
        phone_login._ocr = None
        self.assertEqual(phone_login.recognize_graph(b"x"), "")


class TestQuickCode(unittest.TestCase):
    """「直接回复验证码」的认领规则：只吃整条消息，且按当前阶段挑格式。"""

    GRAPH = {"sms_deadline": 0.0}

    def test_strip_prefix(self):
        self.assertEqual(phone_login.strip_code_prefix(" /1a2b3 "), "1a2b3")
        self.assertEqual(phone_login.strip_code_prefix("／1a2b3"), "1a2b3")
        self.assertEqual(phone_login.strip_code_prefix("1a2b3"), "1a2b3")
        self.assertEqual(phone_login.strip_code_prefix(""), "")

    def test_no_state(self):
        self.assertEqual(phone_login.quick_code_stage(None, "123456"), "")
        self.assertEqual(phone_login.quick_code_stage({}, "123456"), "")

    def test_graph_stage(self):
        for text in ("1a2b3", "/1a2b3", "A0F00", "1234"):
            self.assertEqual(
                phone_login.quick_code_stage(self.GRAPH, text), "graph", text)

    def test_graph_stage_rejects_commands(self):
        # 指令和带空格的句子不能被当成验证码吃掉
        for text in ("mydc", "短信验证码 1234", "12 34", "1a2b3c4d5", "曲目"):
            self.assertEqual(
                phone_login.quick_code_stage(self.GRAPH, text), "", text)

    def test_sms_stage(self):
        st = {"sms_deadline": 9999999999.0}
        for text in ("123456", "/1234", "12345678"):
            self.assertEqual(
                phone_login.quick_code_stage(st, text), "sms", text)
        # 短信码不认字母
        self.assertEqual(phone_login.quick_code_stage(st, "1a2b3"), "")


if __name__ == "__main__":
    unittest.main()

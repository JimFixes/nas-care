#!/usr/bin/env python3
"""NAS Care v0.3.0 受控操作单元测试（标准库 unittest，无第三方依赖）。

覆盖：路径沙箱、YAML 注入、清理白名单越权、重命名规则与冲突、
更新包 Zip Slip、plan 令牌过期/一次性、tag 正则与防降级。

运行：python3 -m unittest discover -s tests -v
"""
import io
import json
import os
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import ops


class SandboxTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "media"
        self.root.mkdir()
        (self.root / "sub").mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_inside_root_ok(self):
        self.assertTrue(ops.inside_root(str(self.root / "sub"),
                                        [str(self.root)]))
        self.assertTrue(ops.inside_root(str(self.root), [str(self.root)]))

    def test_inside_root_sibling_no_match(self):
        # /mnt/media 不能误匹配 /mnt/media2
        other = Path(self.tmp.name) / "media2"
        other.mkdir()
        self.assertFalse(ops.inside_root(str(other), [str(self.root)]))

    def test_inside_root_symlink_dir_rejected(self):
        link = Path(self.tmp.name) / "link"
        link.symlink_to(self.root, target_is_directory=True)
        self.assertFalse(ops.inside_root(str(link), [str(self.root)]))

    def test_inside_root_symlink_escape_rejected(self):
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("x")
        link = self.root / "escape"
        link.symlink_to(outside / "secret.txt")
        self.assertFalse(ops.inside_root(str(link), [str(self.root)]))

    def test_validate_root_forbidden(self):
        for bad in ("/", "/etc", "/proc", "/sys", "/root", "/usr",
                    "/var/lib/docker", "/boot"):
            ok, err = ops.validate_root(bad)
            self.assertFalse(ok, bad)
            self.assertTrue(err)

    def test_validate_root_relative_rejected(self):
        ok, _ = ops.validate_root("tmp/foo")
        self.assertFalse(ok)

    def test_validate_root_ok(self):
        ok, err = ops.validate_root(str(self.root))
        self.assertTrue(ok, err)

    def test_safe_name(self):
        self.assertTrue(ops.safe_name("photo 2026.jpg"))
        for bad in ("", "..", ".", "a/b", "a:b", "a*b", "a?b", "a\"b",
                    "a<b", "a|b", "a\nb", "a\x00b"):
            self.assertFalse(ops.safe_name(bad), repr(bad))


class YamlDumpTest(unittest.TestCase):
    def test_injection_becomes_harmless_string(self):
        evil = [
            '"; rm -rf / #',
            "$(id)",
            "a: b\n  evil: true",
            "true",
            "123",
            "null",
            "line1\nline2",
            "back\\slash",
            "tab\there",
        ]
        out = ops.yaml_dump({"image": evil[0], "list": evil})
        # 每一行都必须是 "key": "value" 形式，值全在双引号内
        for line in out.strip().split("\n"):
            self.assertRegex(line, r'^"?[^"]*"?\s*:?\s*"?',
                             line)
        # 注入字符串原样出现在引号内，不会变成 YAML 结构
        self.assertIn('"\\"; rm -rf / #', out)
        self.assertIn('"$(id)"', out)
        self.assertIn('"a: b\\n  evil: true"', out)
        self.assertIn('"true"', out)   # 布尔字面量也被引起来
        self.assertNotIn("\n  evil: true", out)

    def test_deterministic_structure(self):
        d = {"services": {"app": {"image": "x/y:1.0", "ports": ["8080:80"]}}}
        out = ops.yaml_dump(d)
        self.assertIn('"services":', out)
        self.assertIn('"image": "x/y:1.0"', out)


class CleanupWhitelistTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "data"
        self.data.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_unknown_item_rejected_in_preview(self):
        result, err = ops.cleanup_preview(str(self.data), ["no_such_item"])
        self.assertIsNone(result)
        self.assertIn("不在白名单", err)

    def test_unknown_item_rejected_in_execute(self):
        ok, freed, detail = ops._execute_item(str(self.data),
                                              "drop_everything", [])
        self.assertFalse(ok)
        self.assertIsNone(freed)
        self.assertIn("未知清理项", detail)

    def test_known_items_are_whitelisted_only(self):
        # 白名单就是这 9 项，多一个都不行
        self.assertEqual(
            set(ops.CLEANUP_ITEMS),
            {"cache_panel", "tmp_nascare", "apt_cache",
             "docker_dangling_images", "docker_unused_images",
             "docker_stopped_containers", "docker_dangling_volumes",
             "docker_logs", "journald_vacuum"})


class RenameTest(unittest.TestCase):
    def test_rules(self):
        self.assertEqual(ops.apply_rename_rule("a.jpg", "prefix",
                                               {"prefix": "2026-"}),
                         "2026-a.jpg")
        self.assertEqual(ops.apply_rename_rule("a.jpg", "suffix",
                                               {"suffix": "_bak"}),
                         "a_bak.jpg")
        self.assertEqual(ops.apply_rename_rule("hello world.txt", "replace",
                                               {"old": "world", "new": "nas"}),
                         "hello nas.txt")
        self.assertEqual(ops.apply_rename_rule("x.JPG", "extcase",
                                               {"mode": "lower"}),
                         "x.jpg")
        self.assertEqual(ops.apply_rename_rule("x.jpg", "extcase",
                                               {"mode": "upper"}),
                         "x.JPG")
        self.assertEqual(ops.apply_rename_rule("a.mp4", "serial",
                                               {"_index": 2, "start": 1,
                                                "width": 3}),
                         "003.mp4")

    def test_preview_conflict_and_chain(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for name in ("a.txt", "b.txt", "c.txt"):
                (root / name).write_text("x")
            settings = {"rename_roots": [d]}
            # replace: a→b 与 b→b 冲突（b 已存在且 b→b 不变）
            result, err = ops.rename_preview(
                d, d, "replace", {"old": "a", "new": "b"}, settings)
            self.assertEqual(err, "")
            by_old = {it["old"]: it for it in result["items"]}
            self.assertEqual(by_old["a.txt"]["status"], "conflict")
            self.assertEqual(by_old["b.txt"]["status"], "unchanged")
            self.assertEqual(result["counts"]["conflict"], 1)

    def test_preview_chain_still_detected(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for name in ("1.txt", "2.txt", "3.txt"):
                (root / name).write_text("x")
            settings = {"rename_roots": [d]}
            # 序号平移：1→2、2→3（目标自身也在改名，链式）、3→4（ok）
            result, err = ops.rename_preview(
                d, d, "serial", {"start": 2, "width": 1}, settings)
            self.assertEqual(err, "")
            by_old = {it["old"]: it for it in result["items"]}
            self.assertEqual(by_old["1.txt"]["status"], "chain")
            self.assertEqual(by_old["2.txt"]["status"], "chain")
            self.assertEqual(by_old["3.txt"]["status"], "ok")
            self.assertEqual(result["counts"]["chain"], 2)

    def test_preview_rejects_root_outside_whitelist(self):
        with tempfile.TemporaryDirectory() as d:
            settings = {"rename_roots": ["/nonexistent-root-xyz"]}
            result, err = ops.rename_preview(d, d, "prefix",
                                             {"prefix": "x-"}, settings)
            self.assertIsNone(result)
            self.assertIn("白名单", err)


class PlanTokenTest(unittest.TestCase):
    def test_single_use(self):
        pid, _ = ops.new_plan("cleanup", {"items": ["tmp_nascare"]})
        ok, err = ops.verify_plan(pid, "cleanup", {"items": ["tmp_nascare"]})
        self.assertTrue(ok, err)
        ok2, err2 = ops.verify_plan(pid, "cleanup", {"items": ["tmp_nascare"]})
        self.assertFalse(ok2)
        self.assertIn("不存在或已使用", err2)

    def test_tampered_payload_rejected(self):
        pid, _ = ops.new_plan("cleanup", {"items": ["tmp_nascare"]})
        ok, err = ops.verify_plan(pid, "cleanup",
                                  {"items": ["docker_unused_images"]})
        self.assertFalse(ok)
        self.assertIn("内容已变化", err)

    def test_wrong_kind_rejected(self):
        pid, _ = ops.new_plan("cleanup", {"items": ["tmp_nascare"]})
        ok, err = ops.verify_plan(pid, "rename", {"items": ["tmp_nascare"]})
        self.assertFalse(ok)
        self.assertIn("种类不符", err)

    def test_expired_rejected(self):
        import time
        pid, _ = ops.new_plan("cleanup", {"items": ["tmp_nascare"]})
        # 模拟 6 分钟前签发的 plan（TTL 5 分钟）
        with ops._PLAN_LOCK:
            ops._PLANS[pid]["at"] = time.monotonic() - 360
        ok, err = ops.verify_plan(pid, "cleanup", {"items": ["tmp_nascare"]})
        self.assertFalse(ok)
        self.assertIn("过期", err)


class UpdateTagTest(unittest.TestCase):
    def test_version_tuple(self):
        self.assertEqual(ops._version_tuple("v0.3.0"), (0, 3, 0))
        self.assertEqual(ops._version_tuple("v10.2.11"), (10, 2, 11))
        for bad in ("1.2", "v1.2", "v1.2.3.4", "latest", "", None, "v1.2.x"):
            self.assertIsNone(ops._version_tuple(bad), repr(bad))

    def test_is_newer_and_downgrade_guard(self):
        self.assertTrue(ops._is_newer("v0.3.0", "0.2.0"))
        self.assertTrue(ops._is_newer("v0.3.0", "v0.2.0"))
        self.assertFalse(ops._is_newer("v0.2.0", "0.3.0"))  # 降级
        self.assertFalse(ops._is_newer("v0.3.0", "0.3.0"))  # 同版
        self.assertFalse(ops._is_newer("latest", "0.3.0"))


class FpkStructureTest(unittest.TestCase):
    def _make_fpk(self, members):
        """members: {name: bytes 或 ('symlink', target)}"""
        tmp = tempfile.NamedTemporaryFile(suffix=".fpk", delete=False)
        tmp.close()
        inner = io.BytesIO()
        with tarfile.open(fileobj=inner, mode="w:gz") as it:
            data = b"x"
            ti = tarfile.TarInfo("dummy.txt")
            ti.size = len(data)
            it.addfile(ti, io.BytesIO(data))
        with tarfile.open(tmp.name, "w") as tf:
            ti = tarfile.TarInfo("app.tgz")
            ti.size = len(inner.getvalue())
            tf.addfile(ti, io.BytesIO(inner.getvalue()))
            mf = b"appname = nas-care\nversion = 0.3.0\n"
            ti = tarfile.TarInfo("manifest")
            ti.size = len(mf)
            tf.addfile(ti, io.BytesIO(mf))
            for name, val in members.items():
                if isinstance(val, tuple) and val[0] == "symlink":
                    ti = tarfile.TarInfo(name)
                    ti.type = tarfile.SYMTYPE
                    ti.linkname = val[1]
                    tf.addfile(ti)
                else:
                    ti = tarfile.TarInfo(name)
                    ti.size = len(val)
                    tf.addfile(ti, io.BytesIO(val))
        return tmp.name

    def test_good_fpk_passes(self):
        p = self._make_fpk({"extra.txt": b"ok"})
        try:
            ok, ver = ops._check_fpk_structure(p)
            self.assertTrue(ok, ver)
            self.assertEqual(ver, "0.3.0")
        finally:
            os.unlink(p)

    def test_zip_slip_dotdot_rejected(self):
        p = self._make_fpk({"../evil.sh": b"#!/bin/sh\n"})
        try:
            ok, err = ops._check_fpk_structure(p)
            self.assertFalse(ok)
            self.assertIn("非法路径", err)
        finally:
            os.unlink(p)

    def test_absolute_path_rejected(self):
        p = self._make_fpk({"/etc/evil": b"x"})
        try:
            ok, err = ops._check_fpk_structure(p)
            self.assertFalse(ok)
        finally:
            os.unlink(p)

    def test_outside_symlink_rejected(self):
        p = self._make_fpk({"link": ("symlink", "../../etc/passwd")})
        try:
            ok, err = ops._check_fpk_structure(p)
            self.assertFalse(ok)
            self.assertIn("符号链接", err)
        finally:
            os.unlink(p)

    def test_wrong_appname_rejected(self):
        tmp = tempfile.NamedTemporaryFile(suffix=".fpk", delete=False)
        tmp.close()
        with tarfile.open(tmp.name, "w") as tf:
            inner = io.BytesIO()
            with tarfile.open(fileobj=inner, mode="w:gz") as it:
                pass
            ti = tarfile.TarInfo("app.tgz")
            ti.size = len(inner.getvalue())
            tf.addfile(ti, io.BytesIO(inner.getvalue()))
            mf = b"appname = other-app\nversion = 0.3.0\n"
            ti = tarfile.TarInfo("manifest")
            ti.size = len(mf)
            tf.addfile(ti, io.BytesIO(mf))
        try:
            ok, err = ops._check_fpk_structure(tmp.name)
            self.assertFalse(ok)
            self.assertIn("appname", err)
        finally:
            os.unlink(tmp.name)


class VerifySignatureTest(unittest.TestCase):
    """Ed25519 验签：自签自验通过；错公钥、被篡改的 manifest 均拒绝。"""

    def test_sign_and_verify_roundtrip(self):
        import subprocess
        with tempfile.TemporaryDirectory() as d:
            priv = os.path.join(d, "priv.pem")
            pub = os.path.join(d, "pub.pem")
            mf = os.path.join(d, "m.json")
            sig = os.path.join(d, "m.json.sig")
            subprocess.run(["openssl", "genpkey", "-algorithm", "ED25519",
                            "-out", priv], check=True, capture_output=True)
            subprocess.run(["openssl", "pkey", "-in", priv, "-pubout",
                            "-out", pub], check=True, capture_output=True)
            Path(mf).write_text('{"version": "0.3.1", "sha256": "abc"}')
            subprocess.run(["openssl", "pkeyutl", "-sign",
                            "-inkey", priv, "-rawin",
                            "-in", mf, "-out", sig],
                           check=True, capture_output=True)
            pubkey = Path(pub).read_text()
            ok, err = ops._verify_signature(mf, sig, pubkey)
            self.assertTrue(ok, err)
            # 错公钥（内置正式公钥）拒绝
            ok2, err2 = ops._verify_signature(mf, sig,
                                              ops.UPDATE_PUBKEY)
            self.assertFalse(ok2)
            # 篡改 manifest 后拒绝
            Path(mf).write_text('{"version": "0.3.2", "sha256": "abc"}')
            ok3, err3 = ops._verify_signature(mf, sig, pubkey)
            self.assertFalse(ok3)


if __name__ == "__main__":
    unittest.main()

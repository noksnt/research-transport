import base64
import hashlib
import json
from pathlib import Path, PureWindowsPath
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from research_transport import TransferError, VerificationError, upload, download
from research_transport import transport as t


class FakeWindows:
    """Filesystem double for orchestration tests; not an OpenSSH/PS emulator."""
    def __init__(self, root):
        self.root = root
        self.corrupt = False
        self.fail_copy = False
        self.fail_publish = False
        self.fail_cleanup = False
        self.calls = []

    def path(self, win):
        return self.root / win[3:]

    def remote(self, host, action, **p):
        self.calls.append((action, p))
        if action == "inventory":
            tree = t._local_tree(self.path(p["path"]), p["hashes"])
            return {"kind": tree.kind, "entries": [
                {"path": path, "kind": kind, "size": size, "sha256": sha}
                for path, (kind, size, sha) in tree.entries.items()]}
        if action == "prepare":
            dest = self.path(p["destination"])
            if t._exists(dest):
                raise TransferError("Destination already exists")
            self.path(p["stage"]).mkdir()
        elif action == "publish":
            if self.fail_publish:
                raise TransferError("Publication error")
            dest = self.path(p["destination"])
            if t._exists(dest):
                raise TransferError("Destination already exists")
            self.path(p["payload"]).rename(dest)
        elif action == "cleanup":
            if self.fail_cleanup:
                raise TransferError("Connection lost")
            shutil.rmtree(self.path(p["stage"]))
        return {}

    def scp(self, source, destination, kind):
        def convert(value):
            if value.startswith("lab-analysis-pc:/"):
                return self.path(value.removeprefix("lab-analysis-pc:/"))
            return Path(value)
        src, dest = convert(source), convert(destination)
        if kind == "directory":
            shutil.copytree(src, dest)
        else:
            shutil.copyfile(src, dest)
        if self.fail_copy:
            raise TransferError("Interrupted SCP")
        if self.corrupt:
            file = dest if kind == "file" else dest / "data.bin"
            file.write_bytes(b"x" * file.stat().st_size)


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.local = self.root / "local"
        self.local.mkdir()
        self.remote = self.root / "remote"
        self.remote.mkdir()
        self.fake = FakeWindows(self.remote)
        for name, fn in [("_remote", self.fake.remote), ("_scp", self.fake.scp)]:
            p = patch.object(t, name, side_effect=fn)
            p.start()
            self.addCleanup(p.stop)
        self.src = self.local / "input.txt"
        self.src.write_bytes(b"abcdef")
        self.host = "lab-analysis-pc"

    def assert_no_staging(self):
        for root in [self.local, self.remote]:
            self.assertEqual(list(root.glob(".research-transport-*")), [])

    def directory(self):
        src = self.local / "folder"
        src.mkdir()
        (src / "data.bin").write_bytes(bytes(range(256)))
        (src / "空 フォルダ").mkdir()
        (src / "日本語.txt").write_text("hello", encoding="utf-8")
        (src / ".hidden").write_text("hidden")
        return src

    def test_upload_file_exact_destination(self):
        self.assertEqual(upload(self.src, self.host, "d:/renamed.txt"), "D:/renamed.txt")
        self.assertEqual((self.remote / "renamed.txt").read_bytes(), b"abcdef")
        self.assert_no_staging()

    def test_download_file_exact_destination(self):
        (self.remote / "x").write_bytes(b"abc")
        path = download(self.host, "D:/x", self.local / "y")
        self.assertEqual(path, self.local / "y")
        self.assertEqual(path.read_bytes(), b"abc")
        self.assert_no_staging()

    def test_directory_roundtrip_unicode_spaces_empty_hidden(self):
        src = self.directory()
        upload(src, self.host, PureWindowsPath("D:/研究 folder"))
        dest = download(self.host, "D:/研究 folder", self.local / "received")
        self.assertEqual(t._local_tree(src, True), t._local_tree(dest, True))
        self.assert_no_staging()

    def test_empty_root_directory(self):
        src = self.local / "empty"
        src.mkdir()
        upload(src, self.host, "D:/empty")
        dest = download(self.host, "D:/empty", self.local / "empty2")
        self.assertEqual(list(dest.iterdir()), [])

    def test_upload_reject_existing(self):
        (self.remote / "x").write_bytes(b"old")
        with self.assertRaises(TransferError):
            upload(self.src, self.host, "D:/x")
        self.assertEqual((self.remote / "x").read_bytes(), b"old")
        self.assert_no_staging()

    def test_download_reject_existing(self):
        with self.assertRaises(FileExistsError):
            download(self.host, "D:/x", self.src)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.src.read_bytes(), b"abcdef")

    def test_upload_corruption_detected(self):
        self.fake.corrupt = True
        with self.assertRaises(VerificationError):
            upload(self.src, self.host, "D:/x")
        self.assertFalse((self.remote / "x").exists())
        self.assert_no_staging()

    def test_download_corruption_detected(self):
        (self.remote / "x").write_bytes(b"abc")
        self.fake.corrupt = True
        with self.assertRaises(VerificationError):
            download(self.host, "D:/x", self.local / "x")
        self.assertFalse((self.local / "x").exists())
        self.assert_no_staging()

    def test_verify_false_no_hash(self):
        with patch.object(t, "_digest", side_effect=AssertionError("should not hash")):
            upload(self.src, self.host, "D:/x", verify=False)
            download(self.host, "D:/x", self.local / "x", verify=False)
        self.assert_no_staging()

    def test_verify_false_still_checks_size(self):
        orig = self.fake.scp
        def smaller(source, destination, kind):
            orig(source, destination, kind)
            self.fake.path(destination.split(":/", 1)[1]).write_bytes(b"z")
        with patch.object(t, "_scp", side_effect=smaller), self.assertRaises(VerificationError):
            upload(self.src, self.host, "D:/x", verify=False)
        self.assert_no_staging()

    def test_upload_copy_failure_cleans_stage(self):
        self.fake.fail_copy = True
        with self.assertRaises(TransferError):
            upload(self.src, self.host, "D:/x")
        self.assertFalse((self.remote / "x").exists())
        self.assert_no_staging()

    def test_download_copy_failure_cleans_stage(self):
        (self.remote / "x").write_bytes(b"abc")
        self.fake.fail_copy = True
        with self.assertRaises(TransferError):
            download(self.host, "D:/x", self.local / "x")
        self.assertFalse((self.local / "x").exists())
        self.assert_no_staging()

    def test_publish_failure_cleans_stage(self):
        self.fake.fail_publish = True
        with self.assertRaisesRegex(TransferError, "inspect D:/x"):
            upload(self.src, self.host, "D:/x")
        self.assert_no_staging()

    def test_cleanup_failure_reports_staging_path(self):
        self.fake.fail_copy = self.fake.fail_cleanup = True
        with self.assertRaisesRegex(TransferError, "Interrupted SCP.*research-transport-"):
            upload(self.src, self.host, "D:/x")
        self.assertFalse((self.remote / "x").exists())

    def test_cleanup_failure_after_publication(self):
        self.fake.fail_cleanup = True
        with self.assertRaisesRegex(TransferError, "Destination was published"):
            upload(self.src, self.host, "D:/x")
        self.assertEqual((self.remote / "x").read_bytes(), b"abcdef")

    def test_missing_parent(self):
        with self.assertRaises(TransferError):
            upload(self.src, self.host, "D:/missing/x")
        with self.assertRaises(FileNotFoundError):
            download(self.host, "D:/x", self.local / "missing" / "x")

    def test_reject_source_symlink(self):
        link = self.local / "link"
        try:
            link.symlink_to(self.src)
        except OSError:
            self.skipTest("symlink unavailable")
        with self.assertRaises(ValueError):
            upload(link, self.host, "D:/x")
        self.assertEqual(self.fake.calls, [])

    def test_reject_nested_symlink(self):
        folder = self.directory()
        try:
            (folder / "link").symlink_to(self.src)
        except OSError:
            self.skipTest("symlink unavailable")
        with self.assertRaises(ValueError):
            upload(folder, self.host, "D:/x")

    def test_no_overwrite_dangling_local_symlink(self):
        link = self.local / "link"
        try:
            link.symlink_to(self.local / "not-there")
        except OSError:
            self.skipTest("symlink unavailable")
        with self.assertRaises(FileExistsError):
            download(self.host, "D:/x", link)
        self.assertTrue(link.is_symlink())

    def test_case_collision(self):
        folder = self.directory()
        (folder / "A").touch()
        (folder / "a").touch()
        if len([p for p in folder.iterdir() if p.name.lower() == "a"]) != 2:
            self.skipTest("case-insensitive filesystem")
        with self.assertRaisesRegex(ValueError, "collision"):
            upload(folder, self.host, "D:/x")


class CommandTests(unittest.TestCase):
    def test_paths(self):
        self.assertEqual(t._windows_path(r"d:\work\日本語 folder"), "D:/work/日本語 folder")
        self.assertEqual(t._scp_path("pc", "D:/work/space x"), "pc:/D:/work/space x")
        for value in ["relative", "D:relative", "/D:/x", "D:/", "D:/../x", "D:/a//b", "D:/a[1]", "D:/CON.txt", "D:/trailing.", "//server/share/x"]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                t._windows_path(value)

    def test_bad_host(self):
        for value in ["-oProxyCommand=foo", "user@host", "host name", "", "pc;cmd"]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                t._host(value)

    def test_scp_argv(self):
        with patch.object(t, "_run") as run:
            t._scp("/tmp/a b", "pc:/D:/space dir/payload", "directory")
            run.assert_called_once_with(["scp", "-B", "-q", "-r", "/tmp/a b", "pc:/D:/space dir/payload"])

    def test_remote_command_encoding_and_no_shell_interpolation(self):
        with patch.object(t, "_run", return_value='{}') as run:
            self.assertEqual(t._remote("pc", "inventory", path="D:/研究/it's here", hashes=True), {})
        argv = run.call_args.args[0]
        self.assertEqual(argv[:-1], ["ssh", "-o", "BatchMode=yes", "pc", "powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand"])
        script = base64.b64decode(argv[-1]).decode("utf-16-le")
        import re
        encoded = re.search(r"FromBase64String\('([^']+)'\)", script).group(1)
        self.assertEqual(json.loads(base64.b64decode(encoded)), {"path": "D:/研究/it's here", "hashes": True})
        self.assertNotIn("it's here", script)
        self.assertLess(len(argv[-1]), 8191)

    def test_remote_invalid_json(self):
        with patch.object(t, "_run", return_value="banner"), self.assertRaises(TransferError):
            t._remote("pc", "cleanup", stage="D:/tmp")

    def test_remote_invalid_inventory(self):
        bad = {"kind": "directory", "entries": [{"path": "../escape", "kind": "file", "size": 0, "sha256": None}]}
        with patch.object(t, "_remote", return_value=bad), self.assertRaises(TransferError):
            t._remote_tree("pc", "D:/x", False)

    def test_run_error(self):
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1, b"", b"failed")), self.assertRaisesRegex(TransferError, "failed"):
            t._run(["scp"])

    def test_missing_executable(self):
        with patch.object(subprocess, "run", side_effect=FileNotFoundError("ssh")), self.assertRaises(TransferError):
            t._run(["ssh"])

    def test_hash_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "bin"
            p.write_bytes(b"\xff\x00\x01")
            self.assertEqual(t._digest(p), hashlib.sha256(p.read_bytes()).hexdigest())


if __name__ == "__main__":
    unittest.main()

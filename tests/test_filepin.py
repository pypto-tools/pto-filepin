import concurrent.futures
import hashlib
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
APP = REPO / "app/pto-filepin"
loader = importlib.machinery.SourceFileLoader("filepin", str(APP))
pin = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(pin)


class Publication(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get("FILEPIN_TEST_TMP"))
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "cache"
        self.root.mkdir()
        self.uid = os.getuid()
        self.source = self.base / "weights"
        self.source.mkdir()
        (self.source / "config.json").write_text("{}")
        (self.source / "parts").mkdir()
        self.shard = self.source / "parts/a.safetensors"
        self.shard.write_bytes(os.urandom(32768))

    def publish(self, name="model"):
        # Ordinary developer test runs own the fixture; no ACL is needed there.
        with patch.object(pin, "ensure_user_directory", self.fixture_user):
            return pin.publish(self.root, self.uid, name, [str(self.source)])

    def fixture_user(self, root, uid):
        user = root / str(uid)
        user.mkdir(exist_ok=True)
        return user

    def test_lifecycle(self):
        output = self.publish()
        expected = hashlib.sha256(self.shard.read_bytes()).hexdigest()
        # A new process reads without access to any live publisher.
        actual = subprocess.check_output(["sha256sum", output / "parts/a.safetensors"], text=True)
        self.assertEqual(actual.split()[0], expected)
        self.assertEqual((output / "config.json").read_text(), "{}")
        self.assertEqual(pin.inventory(self.root, self.uid)["groups"][0]["bytes"], 32770)
        with (output / "parts/a.safetensors").open("rb") as reader:
            pin.release(self.root, self.uid, "model")
            self.assertFalse(output.exists())
            self.assertEqual(hashlib.sha256(reader.read()).hexdigest(), expected)
        self.assertEqual(hashlib.sha256(self.shard.read_bytes()).hexdigest(), expected)
        pin.release(self.root, self.uid, "model")

    def test_space_and_partial_failure(self):
        original = self.publish()
        with patch.object(pin, "capacity", return_value={"available_bytes": 1}):
            with self.assertRaisesRegex(ValueError, "short"):
                self.publish("extra")
        with patch.object(pin, "copy_one", side_effect=OSError("full")):
            with self.assertRaisesRegex(OSError, "full"):
                self.publish("extra")
        names = [p.name for p in original.parent.iterdir()]
        self.assertEqual(names, ["model"])

    def test_terminated_copy_and_retry(self):
        old = self.publish("old")
        original_copy = pin.copy_one

        def interrupt(*args):
            original_copy(*args)
            os.kill(os.getpid(), signal.SIGKILL)

        child = os.fork()
        if not child:
            try:
                with patch.object(pin, "copy_one", interrupt):
                    self.publish("new")
            finally:
                os._exit(2)
        _, status = os.waitpid(child, 0)
        self.assertEqual(os.WTERMSIG(status), signal.SIGKILL)
        self.assertEqual([g["name"] for g in pin.inventory(self.root, self.uid)["groups"]], ["old"])
        new = self.publish("new")
        self.assertEqual((new / "parts/a.safetensors").read_bytes(), (old / "parts/a.safetensors").read_bytes())

    def test_concurrent_same_name(self):
        def attempt(_):
            try:
                pin.publish(self.root, self.uid, "shared", [str(self.source)])
                return True
            except ValueError as error:
                self.assertIn("already published", str(error))
                return False

        with patch.object(pin, "ensure_user_directory", self.fixture_user):
            with concurrent.futures.ThreadPoolExecutor(2) as pool:
                self.assertEqual(sorted(pool.map(attempt, range(2))), [False, True])

    def test_release_rejects_foreign_tree(self):
        actual = self.base / "unmanaged"
        actual.mkdir()
        (actual / "valuable").mkdir()
        (self.root / str(self.uid)).symlink_to(actual)
        with self.assertRaisesRegex(ValueError, "unsafe"):
            pin.release(self.root, self.uid, "valuable")
        self.assertTrue((actual / "valuable").is_dir())

    def test_selection(self):
        selected = pin.source_files([str(self.shard.parent / "*.safetensors"), str(self.shard)])
        self.assertEqual(list(selected), [Path(self.shard.name)])
        other = self.base / self.shard.name
        other.write_bytes(b"collision")
        with self.assertRaisesRegex(ValueError, "two source files"):
            pin.source_files([str(self.shard), str(other)])
        with self.assertRaisesRegex(ValueError, "no match"):
            pin.source_files([str(self.base / "*.missing")])

    def test_pin_multiple_files_as_one_group(self):
        paths = [str(self.shard), str(self.source / "config.json")]
        with patch.object(pin, "ensure_user_directory", self.fixture_user):
            group = pin.publish(self.root, self.uid, "both", paths)
        self.assertEqual(sorted(p.name for p in group.iterdir()), ["a.safetensors", "config.json"])
        for path in map(Path, paths):
            self.assertEqual((group / path.name).read_bytes(), path.read_bytes())
        pin.release(self.root, self.uid, "both")
        self.assertFalse(group.exists())
        self.assertTrue(all(Path(path).exists() for path in paths))

    def test_file_directory_collision_fails_before_copy(self):
        collision = self.base / "parts"
        collision.write_text("regular file")
        with patch.object(pin, "ensure_user_directory", self.fixture_user), patch.object(pin, "copy_one") as copy:
            with self.assertRaisesRegex(ValueError, "parts"):
                pin.publish(self.root, self.uid, "model", [str(self.source), str(collision)])
            copy.assert_not_called()

    def test_new_shard_during_copy(self):
        shard = self.shard.parent / "second.safetensors"
        original = pin.copy_one

        def add_shard(*args):
            original(*args)
            if not shard.exists():
                shard.write_bytes(b"new")

        for pattern in [str(self.source), str(self.shard.parent / "*.safetensors")]:
            with self.subTest(pattern=pattern), patch.object(pin, "ensure_user_directory", self.fixture_user):
                with patch.object(pin, "copy_one", add_shard):
                    with self.assertRaisesRegex(ValueError, "source changed"):
                        pin.publish(self.root, self.uid, "changing", [pattern])
                self.assertEqual(pin.inventory(self.root, self.uid)["groups"], [])
                shard.unlink()

    def test_change_before_publish(self):
        original = pin.copy_one

        def change(path, expected, dest, uid):
            original(path, expected, dest, uid)
            path.write_bytes(b"changed")

        with patch.object(pin, "copy_one", change):
            with self.assertRaisesRegex(ValueError, "source changed"):
                self.publish()
        self.assertEqual(pin.inventory(self.root, self.uid)["groups"], [])

    def test_upgrade_preserves_config_and_data(self):
        dest = self.publish()
        prefix = self.base / "installed"
        bindir = self.base / "bin"
        env = dict(os.environ, PTO_FILEPIN_PREFIX=str(prefix), PTO_FILEPIN_BINDIR=str(bindir))
        subprocess.run([REPO / "install.sh"], env=env, check=True)
        config = prefix / "config/filepin.json"
        config.write_text(json.dumps({"cache_root": str(self.root), "groups": {}}))
        subprocess.run([REPO / "install.sh"], env=env, check=True)
        self.assertEqual(json.loads(config.read_text())["cache_root"], str(self.root))
        subprocess.run([bindir / "pto-filepin", "--help"], stdout=subprocess.DEVNULL, check=True)
        self.assertEqual((dest / "parts/a.safetensors").read_bytes(), self.shard.read_bytes())

    @unittest.skipUnless(os.environ.get("FILEPIN_TEST_MULTIUSER"), "needs a namespace with multiple UIDs")
    def test_tmpfs_capacity(self):
        self.shard.write_bytes(os.urandom(4 * 1024 * 1024))
        before = pin.capacity(self.root)
        original = self.publish()
        pinned = pin.capacity(self.root)
        self.assertGreaterEqual(pinned["used_bytes"] - before["used_bytes"], self.shard.stat().st_size)
        oversized = self.base / "too-large"
        with oversized.open("wb") as stream:
            stream.truncate(before["limit_bytes"] + 4096)
        with self.assertRaisesRegex(ValueError, "short"):
            pin.publish(self.root, self.uid, "extra", [str(oversized)])
        self.assertTrue(original.is_dir())
        pin.release(self.root, self.uid, "model")
        released = pin.capacity(self.root)
        self.assertEqual(released["used_bytes"], before["used_bytes"])
        print(f"tmpfs used bytes: {before['used_bytes']} -> {pinned['used_bytes']} -> {released['used_bytes']}")

    @unittest.skipUnless(os.environ.get("FILEPIN_TEST_MULTIUSER"), "needs a namespace with multiple UIDs")
    def test_multiuser(self):
        # Namespace UIDs 1 and 2 are used only in the disposable test mount.
        self.base.chmod(0o755)
        # The cache administrator may set an inheritable read ACL. Each user's
        # private publication tree must still grant access only to that UID.
        subprocess.run(["setfacl", "-dm", "u:2:rx", str(self.root)], check=True)
        original = self.shard.read_bytes()
        dest = pin.publish(self.root, 1, "shared", [str(self.source)])
        with pin.read_as(1):
            self.assertEqual((dest / "parts/a.safetensors").read_bytes(), original)
            with self.assertRaises(PermissionError):
                (dest / "config.json").unlink()
        with pin.read_as(2):
            with self.assertRaises(PermissionError):
                (dest / "config.json").read_bytes()
        secret = self.base / "root-only"
        secret.write_text("private")
        secret.chmod(0o600)
        with self.assertRaises(PermissionError):
            pin.publish(self.root, 1, "private", [str(secret)])
        self.assertFalse((dest.parent / "private").exists())
        pin.release(self.root, 1, "shared")


class MountPolicy(unittest.TestCase):
    def test_mount_flags(self):
        for reported in ("ext4 rw", "tmpfs rw,size=8m", "tmpfs rw,size=8m,noswap"):
            with self.subTest(reported=reported), patch.object(
                pin.subprocess, "check_output", return_value=reported
            ), patch.object(Path, "stat", return_value=os.stat_result(
                (0o40755, 0, 0, 1, 0, 0, 0, 0, 0, 0)
            )):
                if "noswap" in reported:
                    pin.check_store(Path("/"))
                else:
                    with self.assertRaisesRegex(ValueError, "requires tmpfs"):
                        pin.check_store(Path("/"))

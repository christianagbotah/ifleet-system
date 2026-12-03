import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("retention", Path(__file__).resolve().parents[1] / "vps_release_retention.py")
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)

class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.ids = ["a"*40, "b"*40, "c"*40]
        self.state = {"schema": 1, "current": self.ids[0], "previous": self.ids[1],
                      "exceptions": {}, "releases": {}}
        for ident in self.ids:
            d = self.root / ident
            d.mkdir()
            f = d / "server.js"
            f.write_text(ident)
            self.state["releases"][ident] = {"files": {"server.js": r.digest(f)},
                                          "health_verified": True, "rollback_compatible": True}
        for pointer in ("current", "previous"):
            (self.root / pointer).symlink_to(self.state[pointer])
        self.write()
        # Test portable structural checks without requiring CI to run as root.
        def trust(p, directory=False):
            if p.is_symlink() or not (p.is_dir() if directory else p.is_file()):
                raise RuntimeError("untrusted")
        for name, replacement in [("trusted", trust), ("mount_paths", lambda: []),
                                  ("referenced", lambda p: False), ("verify_remote", lambda i, d: None)]:
            patcher = patch.object(r, name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self):
        (self.root / "state.json").write_text(json.dumps(self.state))

    def test_dry_run_never_deletes(self):
        r.maintain(self.root)
        self.assertTrue(all((self.root / i).is_dir() for i in self.ids))

    def test_apply_preserves_two_and_is_idempotent(self):
        unknown = self.root / "unknown"
        unknown.mkdir()
        r.maintain(self.root, True)
        r.maintain(self.root, True)
        self.assertTrue(unknown.exists())
        self.assertTrue((self.root / self.ids[0]).exists())
        self.assertTrue((self.root / self.ids[1]).exists())
        self.assertFalse((self.root / self.ids[2]).exists())

    def test_missing_previous_blocks(self):
        self.state["previous"] = self.ids[0]
        self.write()
        with self.assertRaises(RuntimeError):
            r.maintain(self.root, True)
        self.assertTrue((self.root / self.ids[2]).exists())

    def test_changed_content_blocks(self):
        (self.root / self.ids[2] / "server.js").write_text("changed")
        with self.assertRaises(RuntimeError):
            r.maintain(self.root, True)
        self.assertTrue((self.root / self.ids[2]).exists())

    def test_protected_data_blocks(self):
        (self.root / self.ids[2] / "customer.db").write_text("test fixture")
        with self.assertRaises(RuntimeError):
            r.maintain(self.root, True)
        self.assertTrue((self.root / self.ids[2]).exists())

    def test_active_reference_preserved(self):
        with patch.object(r, "referenced", return_value=True):
            r.maintain(self.root, True)
        self.assertTrue((self.root / self.ids[2]).exists())

    def test_remote_failure_blocks(self):
        with patch.object(r, "verify_remote", side_effect=RuntimeError("unavailable")):
            with self.assertRaises(RuntimeError):
                r.maintain(self.root, True)
        self.assertTrue((self.root / self.ids[2]).exists())

    def test_exception_kept(self):
        self.state["exceptions"][self.ids[2]] = "active migration"
        self.write()
        r.maintain(self.root, True)
        self.assertTrue((self.root / self.ids[2]).exists())

    def test_symlink_blocked(self):
        (self.root / self.ids[2] / "escape").symlink_to(self.root)
        with self.assertRaises(RuntimeError):
            r.maintain(self.root, True)
        self.assertTrue((self.root / self.ids[2]).exists())

    def test_mount_blocked(self):
        with patch.object(r, "mount_paths", return_value=[self.root / self.ids[2]]):
            with self.assertRaises(RuntimeError):
                r.maintain(self.root, True)
        self.assertTrue((self.root / self.ids[2]).exists())

if __name__ == "__main__":
    unittest.main()

"""Exercise the optional source watcher with two local repositories and no network."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


@unittest.skipUnless(shutil.which("zsh") and shutil.which("git"), "Requires Git and zsh")
class SourceWatch(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.upstream, self.checkout = root / "upstream", root / "local files"
        self.upstream.mkdir()
        self.env = dict(HOME=str(root), PATH="/usr/local/bin:/usr/bin:/bin", GIT_ALLOW_PROTOCOL="file",
                        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        self.git(self.upstream,"init","-q","-b","main")
        self.file = self.upstream / "dashboard.py"
        self.file.write_text("first")
        # The test copy points at a temporary upstream. Git blocks all other protocols.
        script = Path(__file__).with_name("Watch GitHub.command")
        (self.upstream / script.name).write_text(script.read_text().replace(
            "https://github.com/szwedk/kalshi-trader", str(self.upstream)))
        self.commit()
        self.git(root, "clone", "-q", str(self.upstream), str(self.checkout))
        self.file.write_text("second")
        self.commit()

    def git(self, directory, *args):
        return subprocess.run(["git","-c","user.name=Offline","-c","user.email=offline@example.invalid",*args],
                              cwd=directory,env=self.env,capture_output=True,check=True)

    def commit(self):
        self.git(self.upstream,"add",".")
        self.git(self.upstream,"commit","-qm","fixture")

    def sync(self):
        return subprocess.run(["zsh","-f","./Watch GitHub.command","--once"],cwd=self.checkout,
                              env=self.env,capture_output=True,timeout=8)

    def test_fast_forward(self):
        result=self.sync()
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual((self.checkout / "dashboard.py").read_text(),"second")

    def test_edits_and_non_main_branches_untouched(self):
        path = self.checkout / "dashboard.py"
        path.write_text("unsaved work")
        self.assertEqual(self.sync().returncode,0)
        self.assertEqual(path.read_text(),"unsaved work")
        path.write_text("first")
        self.git(self.checkout,"switch","-qc","other")
        self.assertEqual(self.sync().returncode,0)
        self.assertEqual(path.read_text(),"first")

    def test_different_origin_refused(self):
        self.git(self.checkout,"config","remote.origin.url","https://example.invalid/project")
        self.assertNotEqual(self.sync().returncode,0)
        self.assertEqual((self.checkout / "dashboard.py").read_text(),"first")

    def test_diverged_history_untouched(self):
        path = self.checkout / "dashboard.py"
        path.write_text("local change")
        self.git(self.checkout, "commit", "-am", "local")
        result = self.sync()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"Local history differs", result.stderr)
        self.assertEqual(path.read_text(), "local change")

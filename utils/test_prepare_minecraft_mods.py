#!/usr/bin/env python3
"""Unit tests for utils/prepare-minecraft-mods.py."""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, TracebackType
from unittest.mock import patch

SCRIPT_PATH = Path(__file__).resolve().parent / "prepare-minecraft-mods.py"


def load_module(
    script_path: Path = SCRIPT_PATH,
    name: str = "prepare_minecraft_mods",
) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class DefaultArchiveTests(unittest.TestCase):
    def test_default_archive_is_relative_to_repo_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_repo = Path(tmp) / "repo"
            fake_utils = fake_repo / "utils"
            fake_utils.mkdir(parents=True)
            copied = fake_utils / "prepare-minecraft-mods.py"
            shutil.copy2(SCRIPT_PATH, copied)

            mod = load_module(copied, name="prepare_minecraft_mods_isolated")
            try:
                self.assertEqual(mod.REPO_ROOT, fake_repo)
                self.assertEqual(mod.DEFAULT_ARCHIVE, fake_repo / "mods.7z")
            finally:
                sys.modules.pop("prepare_minecraft_mods_isolated", None)


class ListArchiveEntriesTests(unittest.TestCase):
    def test_parses_entries_and_handles_empty_size_line(self) -> None:
        mod = load_module()
        slt_output = (
            "Path = mods/example.jar\n"
            "Size = 4096\n"
            "Attributes = A\n"
            "\n"
            "Path = mods/empty_size\n"
            "Size =\n"
            "Folder = +\n"
            "Attributes = D\n"
            "\n"
            "Path = mods/no_size_key.jar\n"
            "Attributes = A\n"
        )
        fake_result = subprocess.CompletedProcess(
            args=["7z", "l", "-slt", "mods.7z"],
            returncode=0,
            stdout=slt_output,
            stderr="",
        )
        with patch.object(mod.subprocess, "run", return_value=fake_result):
            entries = mod.list_archive_entries("7z", Path("mods.7z"))

        self.assertEqual(len(entries), 3)
        self.assertEqual(entries[0].path, "mods/example.jar")
        self.assertEqual(entries[0].filename, "example.jar")
        self.assertEqual(entries[0].size, 4096)
        self.assertFalse(entries[0].is_dir)

        self.assertEqual(entries[1].path, "mods/empty_size")
        self.assertEqual(entries[1].size, 0)
        self.assertTrue(entries[1].is_dir)

        self.assertEqual(entries[2].path, "mods/no_size_key.jar")
        self.assertEqual(entries[2].size, 0)
        self.assertFalse(entries[2].is_dir)


class ClassifyArchiveModsTests(unittest.TestCase):
    def test_classifies_only_direct_children_of_mods(self) -> None:
        mod = load_module()
        entries = [
            mod.ArchiveEntry("mods/server.jar", "server.jar", 100, False),
            mod.ArchiveEntry("mods/client.jar", "client.jar", 100, False),
            mod.ArchiveEntry("mods/dup.jar.duplicate", "dup.jar.duplicate", 100, False),
            mod.ArchiveEntry("mods/off.jar.disabled", "off.jar.disabled", 100, False),
            mod.ArchiveEntry("mods/unindexed.jar", "unindexed.jar", 100, False),
            mod.ArchiveEntry("mods/nested/inner.jar", "inner.jar", 100, False),
            mod.ArchiveEntry("mods/deep/sub/inner2.jar", "inner2.jar", 100, False),
            mod.ArchiveEntry("mods/.index/server.pw.toml", "server.pw.toml", 50, False),
            mod.ArchiveEntry("mods/.connector/shim.jar", "shim.jar", 50, False),
            mod.ArchiveEntry("mods/subdir", "subdir", 0, True),
            mod.ArchiveEntry("config/foo.json", "foo.json", 10, False),
        ]
        packwiz = {
            "server.jar": mod.PackwizMod("server", "Server Mod", "server.jar", "both"),
            "client.jar": mod.PackwizMod("client", "Client Mod", "client.jar", "client"),
        }

        res = mod.classify_archive_mods(entries, packwiz)

        self.assertEqual([m.filename for m in res.server_mods_indexed], ["server.jar"])
        self.assertEqual([m.filename for m in res.client_mods_excluded], ["client.jar"])
        self.assertEqual(
            res.duplicate_files_skipped,
            ["mods/dup.jar.duplicate", "mods/off.jar.disabled"],
        )
        self.assertEqual([e.path for e in res.unindexed_server_mods], ["mods/unindexed.jar"])
        self.assertEqual(
            [e.path for e in res.total_server_mods_to_extract],
            ["mods/server.jar", "mods/unindexed.jar"],
        )


class _FakeHTTPResponse:
    def __init__(self, url: str, payload: bytes) -> None:
        self._url = url
        self._payload = payload

    def geturl(self) -> str:
        return self._url

    def read(self) -> bytes:
        return self._payload

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        return None


class DownloadUtilityTests(unittest.TestCase):
    def test_unquotes_percent_encoded_filename_and_writes_jar(self) -> None:
        mod = load_module()
        encoded_url = (
            "https://cdn.modrinth.com/data/4WWQxlQP/versions/rx1c7m6q/"
            "servercore-forge-1.5.2%2B1.20.1.jar"
        )
        util = mod.UtilityMod(
            name="ServerCore Forge",
            purpose="Optimization",
            default_filename="servercore-forge-1.5.2+1.20.1.jar",
            filename_pattern=r"^servercore-forge-.*\.jar$",
            urls=[encoded_url],
        )
        payload = b"PK\x03\x04fakejar"

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(
                mod.urllib.request,
                "urlopen",
                return_value=_FakeHTTPResponse(encoded_url, payload),
            ),
        ):
            target = Path(tmp)
            ok, _msg, path = mod.download_utility(util, target)

            self.assertTrue(ok)
            self.assertEqual(path, target / "servercore-forge-1.5.2+1.20.1.jar")
            self.assertEqual(
                [p.name for p in target.iterdir()],
                ["servercore-forge-1.5.2+1.20.1.jar"],
            )
            self.assertEqual((target / "servercore-forge-1.5.2+1.20.1.jar").read_bytes(), payload)

    def test_rejects_non_zip_payload_and_falls_back(self) -> None:
        mod = load_module()
        bad_url = "https://example.com/bad.jar"
        good_url = "https://example.com/good.jar"
        util = mod.UtilityMod(
            name="Test Mod",
            purpose="Testing",
            default_filename="test-1.0.jar",
            filename_pattern=r"^test-.*\.jar$",
            urls=[bad_url, good_url],
        )
        responses = [
            _FakeHTTPResponse(bad_url, b"<html>not a jar</html>"),
            _FakeHTTPResponse(good_url, b"PK\x03\x04goodjar"),
        ]

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(mod.urllib.request, "urlopen", side_effect=responses),
        ):
            target = Path(tmp)
            ok, _msg, path = mod.download_utility(util, target)

            self.assertTrue(ok)
            self.assertEqual(path, target / "good.jar")
            self.assertEqual([p.name for p in target.iterdir()], ["good.jar"])
            self.assertEqual((target / "good.jar").read_bytes(), b"PK\x03\x04goodjar")

    def test_fails_when_all_urls_return_invalid_magic_bytes(self) -> None:
        mod = load_module()
        bad_url = "https://example.com/bad.jar"
        util = mod.UtilityMod(
            name="Bad Mod",
            purpose="Testing",
            default_filename="bad-1.0.jar",
            filename_pattern=r"^bad-.*\.jar$",
            urls=[bad_url],
        )

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(
                mod.urllib.request,
                "urlopen",
                return_value=_FakeHTTPResponse(bad_url, b"not-a-zip"),
            ),
        ):
            target = Path(tmp)
            ok, msg, path = mod.download_utility(util, target)

            self.assertFalse(ok)
            self.assertIsNone(path)
            self.assertIn("JAR/ZIP", msg)
            self.assertEqual(list(target.iterdir()), [])

    def test_atomic_write_cleans_up_temp_file_on_replace_failure(self) -> None:
        mod = load_module()
        url = "https://example.com/other.jar"
        util = mod.UtilityMod(
            name="Atomic Mod",
            purpose="Testing",
            default_filename="atomic-1.0.jar",
            filename_pattern=r"^atomic-.*\.jar$",
            urls=[url],
        )

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(
                mod.urllib.request,
                "urlopen",
                return_value=_FakeHTTPResponse(url, b"PK\x03\x04new"),
            ),
            patch.object(mod.os, "replace", side_effect=OSError("disk full")),
        ):
            target = Path(tmp)
            existing = target / "other.jar"
            existing.write_bytes(b"PK\x03\x04old")

            ok, _msg, path = mod.download_utility(util, target)

            self.assertFalse(ok)
            self.assertIsNone(path)
            self.assertEqual([p.name for p in target.iterdir()], ["other.jar"])
            self.assertEqual(existing.read_bytes(), b"PK\x03\x04old")


class UploadViaRsyncOrScpTests(unittest.TestCase):
    def test_uses_rsync_when_available(self) -> None:
        mod = load_module()
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(mod.shutil, "which", return_value="/usr/bin/rsync"),
            patch.object(
                mod.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(["rsync"], 0),
            ) as run_mock,
        ):
            src = Path(tmp)
            ok = mod.upload_via_rsync_or_scp(src, "host:/data/mods")

            self.assertTrue(ok)
            run_mock.assert_called_once_with(
                ["rsync", "-avz", "--progress", f"{src}/", "host:/data/mods/"]
            )

    def test_scp_fallback_expands_files_without_literal_glob(self) -> None:
        mod = load_module()
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(mod.shutil, "which", return_value=None),
            patch.object(
                mod.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(["scp"], 0),
            ) as run_mock,
        ):
            src = Path(tmp)
            mod_b = src / "b.jar"
            mod_a = src / "a.jar"
            hidden = src / ".partial.tmp"
            mod_b.write_bytes(b"b")
            mod_a.write_bytes(b"a")
            hidden.write_bytes(b"h")

            ok = mod.upload_via_rsync_or_scp(src, "host:/data/mods")

            self.assertTrue(ok)
            run_mock.assert_called_once_with(
                ["scp", "-r", str(mod_a), str(mod_b), "host:/data/mods"]
            )

    def test_scp_fallback_empty_dir_returns_false(self) -> None:
        mod = load_module()
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(mod.shutil, "which", return_value=None),
            patch.object(mod.subprocess, "run") as run_mock,
        ):
            ok = mod.upload_via_rsync_or_scp(Path(tmp), "host:/data/mods")

            self.assertFalse(ok)
            run_mock.assert_not_called()

    def test_scp_fallback_dry_run_missing_dir_returns_true(self) -> None:
        mod = load_module()
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(mod.shutil, "which", return_value=None),
            patch.object(mod.subprocess, "run") as run_mock,
        ):
            missing = Path(tmp) / "does-not-exist"
            ok = mod.upload_via_rsync_or_scp(missing, "host:/data/mods", dry_run=True)

            self.assertTrue(ok)
            run_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()

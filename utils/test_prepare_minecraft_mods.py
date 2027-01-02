#!/usr/bin/env python3
"""Unit tests for utils/prepare-minecraft-mods.py."""

from __future__ import annotations

import importlib.util
import inspect
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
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


MOD = load_module()


class DefaultArchiveTests(unittest.TestCase):
    def test_default_archive_is_relative_to_repo_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_repo = Path(tmp) / "repo"
            fake_utils = fake_repo / "utils"
            fake_utils.mkdir(parents=True)
            copied = fake_utils / "prepare-minecraft-mods.py"
            shutil.copy2(SCRIPT_PATH, copied)

            try:
                mod = load_module(copied, name="prepare_minecraft_mods_isolated")
                self.assertEqual(mod.REPO_ROOT, fake_repo)
                self.assertEqual(mod.DEFAULT_ARCHIVE, fake_repo / "mods.7z")
            finally:
                sys.modules.pop("prepare_minecraft_mods_isolated", None)


class ListArchiveEntriesTests(unittest.TestCase):
    def test_parses_entries_and_handles_empty_size_line(self) -> None:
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
            "\n"
            "Path = mods\\win_client.jar\n"
            "Size = 512\n"
            "Attributes = A\n"
        )
        fake_result = subprocess.CompletedProcess(
            args=["7z", "l", "-slt", "mods.7z"],
            returncode=0,
            stdout=slt_output,
            stderr="",
        )
        with patch.object(MOD.subprocess, "run", return_value=fake_result):
            entries = MOD.list_archive_entries("7z", Path("mods.7z"))

        self.assertEqual(len(entries), 4)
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

        self.assertEqual(entries[3].filename, "win_client.jar")

    def test_skips_archive_header_block_before_separator(self) -> None:
        slt_output = (
            "7-Zip [64] 17.05 : Copyright (c) 1999-2021 Igor Pavlov\n"
            "\n"
            "Listing archive: /tmp/mods.7z\n"
            "\n"
            "--\n"
            "Path = /tmp/mods.7z\n"
            "Type = 7z\n"
            "Physical Size = 99999\n"
            "Headers Size = 256\n"
            "Method = LZMA2:12\n"
            "Solid = +\n"
            "Blocks = 1\n"
            "\n"
            "----------\n"
            "Path = mods/example.jar\n"
            "Size = 4096\n"
            "Attributes = A\n"
        )
        fake_result = subprocess.CompletedProcess(
            args=["7z", "l", "-slt", "/tmp/mods.7z"],
            returncode=0,
            stdout=slt_output,
            stderr="",
        )
        with patch.object(MOD.subprocess, "run", return_value=fake_result):
            entries = MOD.list_archive_entries("7z", Path("/tmp/mods.7z"))

        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].path, "mods/example.jar")
        self.assertEqual(entries[0].filename, "example.jar")
        self.assertEqual(entries[0].size, 4096)


class ParsePackwizIndexTests(unittest.TestCase):
    def test_parses_valid_entries_skips_missing_filename_and_warns_on_bad_toml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "mods.7z"
            seen_cmd: list[str] = []

            def fake_extract(
                cmd: list[str], **_kwargs: object
            ) -> subprocess.CompletedProcess[str]:
                seen_cmd.extend(cmd)
                out_flag = next(arg for arg in cmd if arg.startswith("-o"))
                out_dir = Path(out_flag[2:])
                (out_dir / "sodium.pw.toml").write_text(
                    "\n".join(
                        [
                            'name = "Sodium"',
                            'filename = "sodium-0.5.jar"',
                            'side = "  Client "',
                            'x-prismlauncher-version-number = "0.5.8"',
                            "[download]",
                            'url = "https://example.invalid/sodium.jar"',
                        ]
                    ),
                    encoding="utf-8",
                )
                (out_dir / "no-filename.pw.toml").write_text(
                    'name = "Ignored"\nside = "both"\n',
                    encoding="utf-8",
                )
                (out_dir / "broken.pw.toml").write_text(
                    "not = [valid toml",
                    encoding="utf-8",
                )
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with (
                patch.object(MOD.subprocess, "run", side_effect=fake_extract),
                redirect_stderr(io.StringIO()) as stderr,
            ):
                mods = MOD.parse_packwiz_index("7z", archive)

            self.assertEqual(seen_cmd[:3], ["7z", "e", "-y"])
            self.assertEqual(seen_cmd[-2:], [str(archive), "mods/.index/*.pw.toml"])
            self.assertEqual(list(mods), ["sodium-0.5.jar"])
            mod = mods["sodium-0.5.jar"]
            self.assertEqual(mod.slug, "sodium")
            self.assertEqual(mod.name, "Sodium")
            self.assertEqual(mod.filename, "sodium-0.5.jar")
            self.assertEqual(mod.side, "client")
            self.assertEqual(mod.version, "0.5.8")
            self.assertEqual(mod.download_url, "https://example.invalid/sodium.jar")
            self.assertIn("broken.pw.toml", stderr.getvalue())

    def test_raises_runtime_error_when_7z_fails(self) -> None:
        with (
            patch.object(
                MOD.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(["7z"], 2, "", "bad archive"),
            ),
            self.assertRaisesRegex(RuntimeError, "bad archive"),
        ):
            MOD.parse_packwiz_index("7z", Path("/tmp/mods.7z"))


class ClassifyArchiveModsTests(unittest.TestCase):
    def test_classifies_only_direct_children_of_mods(self) -> None:
        entries = [
            MOD.ArchiveEntry("mods/server.jar", "server.jar", 100, False),
            MOD.ArchiveEntry("mods/client.jar", "client.jar", 100, False),
            MOD.ArchiveEntry("mods\\win_client.jar", "win_client.jar", 100, False),
            MOD.ArchiveEntry("mods\\nested\\win_inner.jar", "win_inner.jar", 100, False),
            MOD.ArchiveEntry("mods/dup.jar.duplicate", "dup.jar.duplicate", 100, False),
            MOD.ArchiveEntry("mods/off.jar.disabled", "off.jar.disabled", 100, False),
            MOD.ArchiveEntry("mods/unindexed.jar", "unindexed.jar", 100, False),
            MOD.ArchiveEntry("mods/nested/inner.jar", "inner.jar", 100, False),
            MOD.ArchiveEntry("mods/deep/sub/inner2.jar", "inner2.jar", 100, False),
            MOD.ArchiveEntry("mods/.index/server.pw.toml", "server.pw.toml", 50, False),
            MOD.ArchiveEntry("mods/.connector/shim.jar", "shim.jar", 50, False),
            MOD.ArchiveEntry("mods/subdir", "subdir", 0, True),
            MOD.ArchiveEntry("config/foo.json", "foo.json", 10, False),
        ]
        packwiz = {
            "server.jar": MOD.PackwizMod("server", "Server Mod", "server.jar", "both"),
            "client.jar": MOD.PackwizMod("client", "Client Mod", "client.jar", "client"),
            "win_client.jar": MOD.PackwizMod("win", "Win Client", "win_client.jar", "client"),
        }

        res = MOD.classify_archive_mods(entries, packwiz)

        self.assertEqual([m.filename for m in res.server_mods_indexed], ["server.jar"])
        self.assertEqual(
            [m.filename for m in res.client_mods_excluded],
            ["client.jar", "win_client.jar"],
        )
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


def _make_zip_bytes(members: dict[str, bytes] | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in (members or {"META-INF/mods.toml": b"mod"}).items():
            zf.writestr(name, content)
    return buf.getvalue()


class DownloadUtilityTests(unittest.TestCase):
    def test_unquotes_percent_encoded_filename_and_writes_jar(self) -> None:
        encoded_url = (
            "https://cdn.modrinth.com/data/4WWQxlQP/versions/rx1c7m6q/"
            "servercore-forge-1.5.2%2B1.20.1.jar"
        )
        util = MOD.UtilityMod(
            name="ServerCore Forge",
            purpose="Optimization",
            default_filename="servercore-forge-1.5.2+1.20.1.jar",
            filename_pattern=r"^servercore-forge-.*\.jar$",
            urls=[encoded_url],
        )
        payload = _make_zip_bytes()

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(
                MOD.urllib.request,
                "urlopen",
                return_value=_FakeHTTPResponse(encoded_url, payload),
            ),
        ):
            target = Path(tmp)
            ok, _msg, path = MOD.download_utility(util, target)

            self.assertTrue(ok)
            dest = target / "servercore-forge-1.5.2+1.20.1.jar"
            self.assertEqual(path, dest)
            self.assertEqual([p.name for p in target.iterdir()], [dest.name])
            self.assertEqual(dest.read_bytes(), payload)
            self.assertEqual(dest.stat().st_mode & 0o777, 0o644)

    def test_rejects_non_zip_payload_and_falls_back(self) -> None:
        bad_url = "https://example.com/bad.jar"
        good_url = "https://example.com/test-good.jar"
        good_payload = _make_zip_bytes({"META-INF/mods.toml": b"good"})
        util = MOD.UtilityMod(
            name="Test Mod",
            purpose="Testing",
            default_filename="test-1.0.jar",
            filename_pattern=r"^test-.*\.jar$",
            urls=[bad_url, good_url],
        )
        responses = [
            _FakeHTTPResponse(bad_url, b"<html>not a jar</html>"),
            _FakeHTTPResponse(good_url, good_payload),
        ]

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(MOD.urllib.request, "urlopen", side_effect=responses),
        ):
            target = Path(tmp)
            ok, _msg, path = MOD.download_utility(util, target)

            self.assertTrue(ok)
            self.assertEqual(path, target / "test-good.jar")
            self.assertEqual([p.name for p in target.iterdir()], ["test-good.jar"])
            self.assertEqual((target / "test-good.jar").read_bytes(), good_payload)

    def test_rejects_corrupt_zip_via_testzip_before_caching(self) -> None:
        url = "https://example.com/corrupt-1.0.jar"
        payload = bytearray(_make_zip_bytes({"META-INF/mods.toml": b"hello world payload"}))
        payload_pos = payload.index(b"hello world payload")
        payload[payload_pos] ^= 0xFF
        util = MOD.UtilityMod(
            name="Corrupt Mod",
            purpose="Testing",
            default_filename="corrupt-1.0.jar",
            filename_pattern=r"^corrupt-.*\.jar$",
            urls=[url],
        )

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(
                MOD.urllib.request,
                "urlopen",
                return_value=_FakeHTTPResponse(url, bytes(payload)),
            ),
        ):
            target = Path(tmp)
            ok, msg, path = MOD.download_utility(util, target)

            self.assertFalse(ok)
            self.assertIsNone(path)
            self.assertIn("integrity", msg.lower())
            self.assertEqual(list(target.iterdir()), [])

    def test_verifies_pinned_sha256_before_caching(self) -> None:
        import hashlib

        url = "https://example.com/pinned-1.0.jar"
        payload = _make_zip_bytes({"META-INF/mods.toml": b"pinned"})
        good_digest = hashlib.sha256(payload).hexdigest()

        bad_util = MOD.UtilityMod(
            name="Pinned Mod",
            purpose="Testing",
            default_filename="pinned-1.0.jar",
            filename_pattern=r"^pinned-.*\.jar$",
            urls=[url],
            sha256={url: "0" * 64},
        )
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(
                MOD.urllib.request,
                "urlopen",
                return_value=_FakeHTTPResponse(url, payload),
            ),
        ):
            target = Path(tmp)
            ok, msg, path = MOD.download_utility(bad_util, target)

            self.assertFalse(ok)
            self.assertIsNone(path)
            self.assertIn("sha-256", msg.lower())
            self.assertEqual(list(target.iterdir()), [])

        good_util = MOD.UtilityMod(
            name="Pinned Mod",
            purpose="Testing",
            default_filename="pinned-1.0.jar",
            filename_pattern=r"^pinned-.*\.jar$",
            urls=[url],
            sha256={url: good_digest.upper()},
        )
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(
                MOD.urllib.request,
                "urlopen",
                return_value=_FakeHTTPResponse(url, payload),
            ),
        ):
            target = Path(tmp)
            ok, _msg, path = MOD.download_utility(good_util, target)

            self.assertTrue(ok)
            self.assertEqual(path, target / "pinned-1.0.jar")
            self.assertEqual(path.read_bytes(), payload)

    def test_fails_when_all_urls_return_invalid_magic_bytes(self) -> None:
        bad_url = "https://example.com/bad.jar"
        util = MOD.UtilityMod(
            name="Bad Mod",
            purpose="Testing",
            default_filename="bad-1.0.jar",
            filename_pattern=r"^bad-.*\.jar$",
            urls=[bad_url],
        )

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(
                MOD.urllib.request,
                "urlopen",
                return_value=_FakeHTTPResponse(bad_url, b"not-a-zip"),
            ),
        ):
            target = Path(tmp)
            ok, msg, path = MOD.download_utility(util, target)

            self.assertFalse(ok)
            self.assertIsNone(path)
            self.assertIn("JAR/ZIP", msg)
            self.assertEqual(list(target.iterdir()), [])

    def test_atomic_write_cleans_up_temp_file_on_replace_failure(self) -> None:
        url = "https://example.com/other.jar"
        util = MOD.UtilityMod(
            name="Atomic Mod",
            purpose="Testing",
            default_filename="atomic-1.0.jar",
            filename_pattern=r"^atomic-.*\.jar$",
            urls=[url],
        )

        new_payload = _make_zip_bytes({"META-INF/mods.toml": b"new"})
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(
                MOD.urllib.request,
                "urlopen",
                return_value=_FakeHTTPResponse(url, new_payload),
            ),
            patch.object(MOD.os, "replace", side_effect=OSError("disk full")),
        ):
            target = Path(tmp)
            existing = target / "other.jar"
            existing.write_bytes(b"PK\x03\x04old")

            ok, _msg, path = MOD.download_utility(util, target)

            self.assertFalse(ok)
            self.assertIsNone(path)
            self.assertEqual([p.name for p in target.iterdir()], ["other.jar"])
            self.assertEqual(existing.read_bytes(), b"PK\x03\x04old")

    def test_rejects_traversal_redirect_filename_and_uses_default(self) -> None:
        url = "https://example.com/download"
        redirected = "https://example.com/..%2Fevil.jar"
        util = MOD.UtilityMod(
            name="Safe Mod",
            purpose="Testing",
            default_filename="safe-1.0.jar",
            filename_pattern=r"^safe-.*\.jar$",
            urls=[url],
        )

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(
                MOD.urllib.request,
                "urlopen",
                return_value=_FakeHTTPResponse(redirected, _make_zip_bytes()),
            ),
        ):
            target = Path(tmp) / "mods"
            ok, _msg, path = MOD.download_utility(util, target)

            self.assertTrue(ok)
            self.assertEqual(path, target / "safe-1.0.jar")
            self.assertEqual([p.name for p in target.iterdir()], ["safe-1.0.jar"])

    def test_rejects_mismatched_and_dot_prefixed_redirect_filenames(self) -> None:
        cases = (
            ("pattern_mismatch", "https://example.com/other-mod-1.0.jar"),
            ("dot_prefixed", "https://example.com/.safe-hidden.jar"),
        )
        url = "https://example.com/download"
        util = MOD.UtilityMod(
            name="Safe Mod",
            purpose="Testing",
            default_filename="safe-1.0.jar",
            filename_pattern=r"^safe-.*\.jar$",
            urls=[url],
        )
        for case_name, redirected in cases:
            with (
                self.subTest(case=case_name),
                tempfile.TemporaryDirectory() as tmp,
                patch.object(
                    MOD.urllib.request,
                    "urlopen",
                    return_value=_FakeHTTPResponse(redirected, _make_zip_bytes()),
                ),
            ):
                target = Path(tmp) / "mods"
                ok, _msg, path = MOD.download_utility(util, target)

                self.assertTrue(ok)
                self.assertEqual(path, target / "safe-1.0.jar")
                self.assertEqual([p.name for p in target.iterdir()], ["safe-1.0.jar"])

    def test_accepts_empty_zip_magic_bytes(self) -> None:
        url = "https://example.com/empty-1.0.jar"
        util = MOD.UtilityMod(
            name="Empty Zip Mod",
            purpose="Testing",
            default_filename="empty-1.0.jar",
            filename_pattern=r"^empty-.*\.jar$",
            urls=[url],
        )
        payload = b"PK\x05\x06" + b"\x00" * 18

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(
                MOD.urllib.request,
                "urlopen",
                return_value=_FakeHTTPResponse(url, payload),
            ),
        ):
            target = Path(tmp)
            ok, _msg, path = MOD.download_utility(util, target)

            self.assertTrue(ok)
            self.assertEqual(path, target / "empty-1.0.jar")

    def test_atomic_write_closes_fd_when_fdopen_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "mod.jar"
            with (
                patch.object(MOD.os, "fdopen", side_effect=OSError("fdopen failed")),
                patch.object(MOD.os, "close", wraps=MOD.os.close) as close_mock,
                self.assertRaises(OSError),
            ):
                MOD._atomic_write_bytes(dest, b"PK\x03\x04data")

            close_mock.assert_called_once()
            self.assertEqual(list(Path(tmp).iterdir()), [])


class UploadViaRsyncOrScpTests(unittest.TestCase):
    def test_uses_rsync_when_available(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(MOD.shutil, "which", return_value="/usr/bin/rsync"),
            patch.object(
                MOD.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(["rsync"], 0),
            ) as run_mock,
        ):
            src = Path(tmp)
            ok = MOD.upload_via_rsync_or_scp(src, "host:/data/mods")

            self.assertTrue(ok)
            run_mock.assert_called_once_with(
                ["rsync", "-avz", "--progress", "--exclude=.*", "--", f"{src}/", "host:/data/mods/"]
            )

    def test_rsync_preserves_trailing_colon_destination(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(MOD.shutil, "which", return_value="/usr/bin/rsync"),
            patch.object(
                MOD.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(["rsync"], 0),
            ) as run_mock,
        ):
            src = Path(tmp)
            ok = MOD.upload_via_rsync_or_scp(src, "host:")

            self.assertTrue(ok)
            run_mock.assert_called_once_with(
                ["rsync", "-avz", "--progress", "--exclude=.*", "--", f"{src}/", "host:"]
            )

    def test_scp_fallback_expands_files_without_literal_glob(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(MOD.shutil, "which", return_value=None),
            patch.object(
                MOD.subprocess,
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

            ok = MOD.upload_via_rsync_or_scp(src, "host:/data/mods")

            self.assertTrue(ok)
            run_mock.assert_called_once_with(
                ["scp", "-r", "--", str(mod_a), str(mod_b), "host:/data/mods/"]
            )

    def test_scp_fallback_empty_dir_returns_false(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(MOD.shutil, "which", return_value=None),
            patch.object(MOD.subprocess, "run") as run_mock,
        ):
            ok = MOD.upload_via_rsync_or_scp(Path(tmp), "host:/data/mods")

            self.assertFalse(ok)
            run_mock.assert_not_called()

    def test_scp_fallback_dry_run_missing_dir_returns_true(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(MOD.shutil, "which", return_value=None),
            patch.object(MOD.subprocess, "run") as run_mock,
        ):
            missing = Path(tmp) / "does-not-exist"
            ok = MOD.upload_via_rsync_or_scp(missing, "host:/data/mods", dry_run=True)

            self.assertTrue(ok)
            run_mock.assert_not_called()


class ExtractServerModsTests(unittest.TestCase):
    def test_empty_extraction_list_returns_false_without_cleaning_or_running_7z(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(MOD.subprocess, "run") as run_mock,
        ):
            target = Path(tmp) / "mods"
            target.mkdir()
            sentinel = target / "existing.jar"
            sentinel.write_bytes(b"keep")

            ok = MOD.extract_server_mods(
                seven_z="7z",
                archive_path=Path(tmp) / "mods.7z",
                target_dir=target,
                entries_to_extract=[],
                clean=True,
            )

            self.assertFalse(ok)
            self.assertTrue(sentinel.is_file())
            self.assertEqual(sentinel.read_bytes(), b"keep")
            run_mock.assert_not_called()

    def test_clean_mode_preserves_existing_target_when_7z_fails(self) -> None:
        entry = MOD.ArchiveEntry(path="mods/new.jar", filename="new.jar", size=10, is_dir=False)
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            target = parent / "mods"
            target.mkdir()
            sentinel = target / "existing.jar"
            sentinel.write_bytes(b"keep")
            seen_out_dir: list[Path] = []

            def fail_extract(
                cmd: list[str], **_kwargs: object
            ) -> subprocess.CompletedProcess[str]:
                out_flag = next(arg for arg in cmd if arg.startswith("-o"))
                out_dir = Path(out_flag[2:])
                seen_out_dir.append(out_dir)
                (out_dir / "partial.jar").write_bytes(b"partial")
                return subprocess.CompletedProcess(cmd, 2, "", "corrupt archive")

            with patch.object(MOD.subprocess, "run", side_effect=fail_extract):
                ok = MOD.extract_server_mods(
                    seven_z="7z",
                    archive_path=parent / "mods.7z",
                    target_dir=target,
                    entries_to_extract=[entry],
                    clean=True,
                )

            self.assertFalse(ok)
            self.assertEqual(len(seen_out_dir), 1)
            self.assertNotEqual(seen_out_dir[0], target)
            self.assertEqual(seen_out_dir[0].parent, parent)
            self.assertEqual([p.name for p in target.iterdir()], ["existing.jar"])
            self.assertEqual(sentinel.read_bytes(), b"keep")
            self.assertEqual([p.name for p in parent.iterdir()], ["mods"])

    def test_clean_mode_stages_in_sibling_dir_and_swaps_on_success(self) -> None:
        entry = MOD.ArchiveEntry(path="mods/new.jar", filename="new.jar", size=10, is_dir=False)
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            target = parent / "mods"
            target.mkdir()
            (target / "old.jar").write_bytes(b"old")
            seen_out_dir: list[Path] = []

            def ok_extract(
                cmd: list[str], **_kwargs: object
            ) -> subprocess.CompletedProcess[str]:
                out_flag = next(arg for arg in cmd if arg.startswith("-o"))
                out_dir = Path(out_flag[2:])
                seen_out_dir.append(out_dir)
                (out_dir / "new.jar").write_bytes(b"new")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with patch.object(MOD.subprocess, "run", side_effect=ok_extract):
                ok = MOD.extract_server_mods(
                    seven_z="7z",
                    archive_path=parent / "mods.7z",
                    target_dir=target,
                    entries_to_extract=[entry],
                    clean=True,
                )

            self.assertTrue(ok)
            self.assertEqual(len(seen_out_dir), 1)
            self.assertNotEqual(seen_out_dir[0], target)
            self.assertEqual(seen_out_dir[0].parent, parent)
            self.assertEqual([p.name for p in target.iterdir()], ["new.jar"])
            self.assertEqual((target / "new.jar").read_bytes(), b"new")
            self.assertEqual([p.name for p in parent.iterdir()], ["mods"])

    def test_clean_mode_restores_existing_target_if_swap_rename_fails(self) -> None:
        entry = MOD.ArchiveEntry(path="mods/new.jar", filename="new.jar", size=10, is_dir=False)
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            target = parent / "mods"
            target.mkdir()
            (target / "existing.jar").write_bytes(b"keep")
            real_rename = MOD.os.rename
            rename_calls = 0

            def ok_extract(
                cmd: list[str], **_kwargs: object
            ) -> subprocess.CompletedProcess[str]:
                out_flag = next(arg for arg in cmd if arg.startswith("-o"))
                (Path(out_flag[2:]) / "new.jar").write_bytes(b"new")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            def fail_second_rename(src: str | Path, dst: str | Path) -> None:
                nonlocal rename_calls
                rename_calls += 1
                if rename_calls == 2:
                    raise OSError("swap failed")
                real_rename(src, dst)

            with (
                patch.object(MOD.subprocess, "run", side_effect=ok_extract),
                patch.object(MOD.os, "rename", side_effect=fail_second_rename),
                self.assertRaises(OSError),
            ):
                MOD.extract_server_mods(
                    seven_z="7z",
                    archive_path=parent / "mods.7z",
                    target_dir=target,
                    entries_to_extract=[entry],
                    clean=True,
                )

            self.assertEqual([p.name for p in target.iterdir()], ["existing.jar"])
            self.assertEqual((target / "existing.jar").read_bytes(), b"keep")
            self.assertEqual([p.name for p in parent.iterdir()], ["mods"])

    def test_clean_mode_replaces_symlink_and_file_targets(self) -> None:
        entry = MOD.ArchiveEntry(path="mods/new.jar", filename="new.jar", size=10, is_dir=False)

        def ok_extract(
            cmd: list[str], **_kwargs: object
        ) -> subprocess.CompletedProcess[str]:
            out_flag = next(arg for arg in cmd if arg.startswith("-o"))
            (Path(out_flag[2:]) / "new.jar").write_bytes(b"new")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        for case in ("symlink_to_dir", "broken_symlink", "regular_file"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                parent = Path(tmp)
                target = parent / "mods"
                external: Path | None = None
                if case == "symlink_to_dir":
                    external = parent / "real_mods"
                    external.mkdir()
                    (external / "keep.jar").write_bytes(b"keep")
                    target.symlink_to(external)
                elif case == "broken_symlink":
                    target.symlink_to(parent / "does_not_exist")
                else:
                    target.write_bytes(b"old")

                with patch.object(MOD.subprocess, "run", side_effect=ok_extract):
                    ok = MOD.extract_server_mods(
                        seven_z="7z",
                        archive_path=parent / "mods.7z",
                        target_dir=target,
                        entries_to_extract=[entry],
                        clean=True,
                    )

                self.assertTrue(ok)
                self.assertFalse(target.is_symlink())
                self.assertTrue(target.is_dir())
                self.assertEqual([p.name for p in target.iterdir()], ["new.jar"])
                expected_names = ["mods", "real_mods"] if external is not None else ["mods"]
                self.assertEqual(sorted(p.name for p in parent.iterdir()), expected_names)
                if external is not None:
                    self.assertEqual((external / "keep.jar").read_bytes(), b"keep")

    def test_clean_mode_restores_broken_symlink_if_swap_rename_fails(self) -> None:
        entry = MOD.ArchiveEntry(path="mods/new.jar", filename="new.jar", size=10, is_dir=False)
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            missing = parent / "does_not_exist"
            target = parent / "mods"
            target.symlink_to(missing)
            real_rename = MOD.os.rename
            rename_calls = 0

            def ok_extract(
                cmd: list[str], **_kwargs: object
            ) -> subprocess.CompletedProcess[str]:
                out_flag = next(arg for arg in cmd if arg.startswith("-o"))
                (Path(out_flag[2:]) / "new.jar").write_bytes(b"new")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            def fail_second_rename(src: str | Path, dst: str | Path) -> None:
                nonlocal rename_calls
                rename_calls += 1
                if rename_calls == 2:
                    raise OSError("swap failed")
                real_rename(src, dst)

            with (
                patch.object(MOD.subprocess, "run", side_effect=ok_extract),
                patch.object(MOD.os, "rename", side_effect=fail_second_rename),
                self.assertRaisesRegex(OSError, "swap failed"),
            ):
                MOD.extract_server_mods(
                    seven_z="7z",
                    archive_path=parent / "mods.7z",
                    target_dir=target,
                    entries_to_extract=[entry],
                    clean=True,
                )

            self.assertTrue(target.is_symlink())
            self.assertEqual(target.readlink(), missing)
            self.assertEqual([p.name for p in parent.iterdir()], ["mods"])

    def test_clean_mode_cleans_up_backup_dir_if_target_rename_fails(self) -> None:
        entry = MOD.ArchiveEntry(path="mods/new.jar", filename="new.jar", size=10, is_dir=False)

        def ok_extract(
            cmd: list[str], **_kwargs: object
        ) -> subprocess.CompletedProcess[str]:
            out_flag = next(arg for arg in cmd if arg.startswith("-o"))
            (Path(out_flag[2:]) / "new.jar").write_bytes(b"new")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        for case in ("directory", "symlink"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                parent = Path(tmp)
                target = parent / "mods"
                if case == "directory":
                    target.mkdir()
                    (target / "existing.jar").write_bytes(b"keep")
                    expected_parent = ["mods"]
                else:
                    real_dir = parent / "real_mods"
                    real_dir.mkdir()
                    target.symlink_to(real_dir)
                    expected_parent = ["mods", "real_mods"]

                with (
                    patch.object(MOD.subprocess, "run", side_effect=ok_extract),
                    patch.object(MOD.os, "rename", side_effect=OSError("rename failed")),
                    self.assertRaisesRegex(OSError, "rename failed"),
                ):
                    MOD.extract_server_mods(
                        seven_z="7z",
                        archive_path=parent / "mods.7z",
                        target_dir=target,
                        entries_to_extract=[entry],
                        clean=True,
                    )

                self.assertEqual(sorted(p.name for p in parent.iterdir()), expected_parent)
                if case == "directory":
                    self.assertEqual((target / "existing.jar").read_bytes(), b"keep")
                else:
                    self.assertTrue(target.is_symlink())


class PatchModIncompatibilitiesTests(unittest.TestCase):
    @staticmethod
    def _write_jar(path: Path, members: dict[str, bytes]) -> None:
        with zipfile.ZipFile(path, "w") as zf:
            for name, content in members.items():
                zf.writestr(name, content)

    def test_patches_all_matching_create_jars_in_sorted_order(self) -> None:
        bad_recipe = "data/create/recipes/blasting/silver_ingot_compat_galosphere.json"
        bad_adv = (
            "data/create/advancements/recipes/misc/smelting/"
            "silver_ingot_compat_galosphere.json"
        )
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)
            addon = target / "create-addon-1.0.jar"
            core = target / "create-core-1.0.jar"
            extra = target / "create-extra-1.0.jar"

            self._write_jar(addon, {"META-INF/mods.toml": b"addon"})
            self._write_jar(core, {"META-INF/mods.toml": b"core", bad_recipe: b"{}"})
            self._write_jar(extra, {"META-INF/mods.toml": b"extra", bad_adv: b"{}"})

            # Return jars in reverse order from Path.glob to verify deterministic sorting.
            with (
                patch.object(Path, "glob", return_value=iter([extra, addon, core])),
                redirect_stdout(io.StringIO()) as stdout,
            ):
                MOD.patch_mod_incompatibilities(target)

            self.assertEqual(
                sorted(p.name for p in target.iterdir()),
                ["create-addon-1.0.jar", "create-core-1.0.jar", "create-extra-1.0.jar"],
            )
            with zipfile.ZipFile(core, "r") as zf:
                self.assertEqual(zf.namelist(), ["META-INF/mods.toml"])
            with zipfile.ZipFile(extra, "r") as zf:
                self.assertEqual(zf.namelist(), ["META-INF/mods.toml"])
            with zipfile.ZipFile(addon, "r") as zf:
                self.assertEqual(zf.namelist(), ["META-INF/mods.toml"])

            output = stdout.getvalue()
            self.assertLess(
                output.index("create-core-1.0.jar"),
                output.index("create-extra-1.0.jar"),
            )

    def test_skips_rewriting_clean_jar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)
            clean_jar = target / "create-clean-1.0.jar"
            self._write_jar(clean_jar, {"META-INF/mods.toml": b"clean"})

            with (
                patch.object(MOD.tempfile, "mkstemp", side_effect=AssertionError("unexpected tmp")),
                patch.object(MOD.os, "replace", side_effect=AssertionError("unexpected replace")),
            ):
                MOD.patch_mod_incompatibilities(target)

            self.assertEqual([p.name for p in target.iterdir()], ["create-clean-1.0.jar"])

    def test_corrupt_zip_cleans_up_temp_file_without_jar_suffix(self) -> None:
        bad_recipe = "data/create/recipes/blasting/silver_ingot_compat_galosphere.json"
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)
            corrupt = target / "create-broken-1.0.jar"
            # Valid zip structure with corrupted member payload so ZipFile opens and fails mid-read.
            self._write_jar(
                corrupt,
                {"META-INF/mods.toml": b"hello world payload", bad_recipe: b"{}"},
            )
            raw = bytearray(corrupt.read_bytes())
            payload_pos = raw.index(b"hello world payload")
            raw[payload_pos] ^= 0xFF
            corrupt.write_bytes(bytes(raw))

            with self.assertRaises(zipfile.BadZipFile):
                MOD.patch_mod_incompatibilities(target)

            self.assertEqual([p.name for p in target.iterdir()], ["create-broken-1.0.jar"])

    def test_uses_non_jar_temp_file_and_cleans_up_on_replace_error(self) -> None:
        bad_recipe = "data/create/recipes/blasting/silver_ingot_compat_galosphere.json"
        seen_temp_paths: list[Path] = []

        def fail_replace(src: str | Path, _dst: str | Path) -> None:
            seen_temp_paths.append(Path(src))
            raise OSError("replace failed")

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)
            jar = target / "create-core-1.0.jar"
            self._write_jar(jar, {"META-INF/mods.toml": b"core", bad_recipe: b"{}"})

            with (
                patch.object(MOD.os, "replace", side_effect=fail_replace),
                self.assertRaises(OSError),
            ):
                MOD.patch_mod_incompatibilities(target)

            self.assertEqual(len(seen_temp_paths), 1)
            self.assertFalse(seen_temp_paths[0].name.endswith(".jar"))
            self.assertEqual([p.name for p in target.iterdir()], ["create-core-1.0.jar"])

    def test_repack_reads_entries_via_zipinfo_objects(self) -> None:
        bad_recipe = "data/create/recipes/blasting/silver_ingot_compat_galosphere.json"
        seen_read_args: list[object] = []
        orig_read = zipfile.ZipFile.read

        def tracking_read(
            self_zf: zipfile.ZipFile,
            name: str | zipfile.ZipInfo,
            pwd: bytes | None = None,
        ) -> bytes:
            seen_read_args.append(name)
            return orig_read(self_zf, name, pwd)

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)
            jar = target / "create-core-1.0.jar"
            self._write_jar(jar, {"META-INF/mods.toml": b"core", bad_recipe: b"{}"})

            with patch.object(zipfile.ZipFile, "read", tracking_read):
                MOD.patch_mod_incompatibilities(target)

            self.assertTrue(seen_read_args)
            self.assertTrue(all(isinstance(arg, zipfile.ZipInfo) for arg in seen_read_args))


class PatchConnectivityConfigTests(unittest.TestCase):
    def test_handles_explicit_null_fields_and_writes_sorted_json(self) -> None:
        cases = (
            ("null_section", {"z": 1, "malformedtraffic": None, "a": 2}),
            (
                "null_nested_fields",
                {
                    "z": 1,
                    "malformedtraffic": {"enabled": None, "proxywhitelist": None},
                    "a": 2,
                },
            ),
        )
        for case_name, payload in cases:
            with self.subTest(case=case_name), tempfile.TemporaryDirectory() as tmp:
                cfg = Path(tmp) / "connectivity.json"
                cfg.write_text(json.dumps(payload), encoding="utf-8")

                with (
                    redirect_stdout(io.StringIO()),
                    redirect_stderr(io.StringIO()) as stderr,
                ):
                    MOD.patch_connectivity_config(Path(tmp))

                self.assertEqual(stderr.getvalue(), "")
                expected = {
                    "a": 2,
                    "malformedtraffic": {
                        "enabled": False,
                        "proxywhitelist": ["0:0:0:0:0:0:0:1", "127.0.0.1", "::1"],
                    },
                    "z": 1,
                }
                self.assertEqual(
                    cfg.read_text(encoding="utf-8"),
                    json.dumps(expected, indent=2, sort_keys=True) + "\n",
                )

    def test_merges_and_sorts_whitelist_deterministically_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "connectivity.json"
            cfg.write_text(
                json.dumps(
                    {
                        "z": 1,
                        "malformedtraffic": {
                            "enabled": True,
                            "proxywhitelist": ["10.0.0.2", "127.0.0.1", "10.0.0.1"],
                        },
                        "a": 2,
                    }
                ),
                encoding="utf-8",
            )

            with redirect_stdout(io.StringIO()):
                MOD.patch_connectivity_config(Path(tmp))

            expected_text = (
                json.dumps(
                    {
                        "a": 2,
                        "malformedtraffic": {
                            "enabled": False,
                            "proxywhitelist": [
                                "0:0:0:0:0:0:0:1",
                                "10.0.0.1",
                                "10.0.0.2",
                                "127.0.0.1",
                                "::1",
                            ],
                        },
                        "z": 1,
                    },
                    indent=2,
                    sort_keys=True,
                )
                + "\n"
            )
            self.assertEqual(cfg.read_text(encoding="utf-8"), expected_text)

            with (
                patch.object(MOD.os, "replace") as replace_mock,
                redirect_stdout(io.StringIO()) as stdout,
            ):
                MOD.patch_connectivity_config(Path(tmp))

            replace_mock.assert_not_called()
            self.assertEqual(stdout.getvalue(), "")

    def test_warns_and_preserves_file_on_invalid_root_or_whitelist(self) -> None:
        cases = (
            ("null_root", "null"),
            ("non_list_whitelist", json.dumps({"malformedtraffic": {"proxywhitelist": "bad"}})),
        )
        for case_name, raw in cases:
            with self.subTest(case=case_name), tempfile.TemporaryDirectory() as tmp:
                cfg = Path(tmp) / "connectivity.json"
                cfg.write_text(raw, encoding="utf-8")

                with redirect_stderr(io.StringIO()) as stderr:
                    MOD.patch_connectivity_config(Path(tmp))

                self.assertIn("[WARN]", stderr.getvalue())
                self.assertEqual(cfg.read_text(encoding="utf-8"), raw)

    def test_warns_and_preserves_file_on_unhashable_whitelist_entries(self) -> None:
        cases = (
            ("dict_entry", json.dumps({"malformedtraffic": {"proxywhitelist": [{"bad": 1}]}})),
            ("list_entry", json.dumps({"malformedtraffic": {"proxywhitelist": [["bad"]]}})),
        )
        for case_name, raw in cases:
            with self.subTest(case=case_name), tempfile.TemporaryDirectory() as tmp:
                cfg = Path(tmp) / "connectivity.json"
                cfg.write_text(raw, encoding="utf-8")

                with redirect_stderr(io.StringIO()) as stderr:
                    MOD.patch_connectivity_config(Path(tmp))

                msg = stderr.getvalue()
                self.assertIn("[WARN]", msg)
                self.assertIn("proxywhitelist", msg)
                self.assertNotIn("unhashable", msg)
                self.assertEqual(cfg.read_text(encoding="utf-8"), raw)

    def test_preserves_distinct_int_and_bool_whitelist_entries_idempotently(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "connectivity.json"
            cfg.write_text(
                json.dumps(
                    {
                        "malformedtraffic": {
                            "enabled": True,
                            "proxywhitelist": [1, True, 0, False, 1, True],
                        }
                    }
                ),
                encoding="utf-8",
            )

            with redirect_stdout(io.StringIO()):
                MOD.patch_connectivity_config(Path(tmp))

            patched = json.loads(cfg.read_text(encoding="utf-8"))
            whitelist = patched["malformedtraffic"]["proxywhitelist"]
            typed_entries = [(type(item), item) for item in whitelist]
            self.assertEqual(len(typed_entries), 7)
            self.assertEqual(
                set(typed_entries),
                {
                    (int, 0),
                    (int, 1),
                    (bool, False),
                    (bool, True),
                    (str, "0:0:0:0:0:0:0:1"),
                    (str, "127.0.0.1"),
                    (str, "::1"),
                },
            )

            with (
                patch.object(MOD.os, "replace") as replace_mock,
                redirect_stdout(io.StringIO()) as stdout,
            ):
                MOD.patch_connectivity_config(Path(tmp))

            replace_mock.assert_not_called()
            self.assertEqual(stdout.getvalue(), "")

    def test_atomic_write_cleans_up_temp_file_on_replace_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)
            cfg = target / "connectivity.json"
            original = '{"malformedtraffic": {"enabled": true}}'
            cfg.write_text(original, encoding="utf-8")

            with (
                patch.object(MOD.os, "replace", side_effect=OSError("disk full")),
                redirect_stderr(io.StringIO()) as stderr,
            ):
                MOD.patch_connectivity_config(target)

            self.assertIn("[WARN]", stderr.getvalue())
            self.assertEqual(cfg.read_text(encoding="utf-8"), original)
            self.assertEqual([p.name for p in target.iterdir()], ["connectivity.json"])


class PrintSummaryTests(unittest.TestCase):
    def test_signature_has_no_dry_run_parameter(self) -> None:
        params = inspect.signature(MOD.print_summary).parameters
        self.assertNotIn("dry_run", params)

    def test_summary_reflects_actual_utilities_in_rich_and_ascii_modes(self) -> None:
        from rich.console import Console

        custom_util = MOD.UtilityMod(
            name="Custom Utility Forge",
            purpose="Testing",
            default_filename="custom-1.0.jar",
            filename_pattern=r"^custom-.*\.jar$",
            urls=["https://example.com/custom-1.0.jar"],
        )
        filter_res = MOD.FilterResult(total_index_mods=1)

        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "mods.7z"
            archive.write_bytes(b"7z")
            target = Path(tmp) / "out"

            # Rich output with custom utility
            rich_buf = io.StringIO()
            test_console = Console(file=rich_buf, width=200, force_terminal=False)
            with (
                patch.object(MOD, "HAS_RICH", True),
                patch.object(MOD, "console", test_console),
            ):
                MOD.print_summary(
                    archive_path=archive,
                    target_dir=target,
                    filter_res=filter_res,
                    utilities=[custom_util],
                )
            rich_out = rich_buf.getvalue()
            self.assertIn("Custom Utility Forge", rich_out)
            self.assertNotIn("FTB Essentials, LuckPerms, Chunky", rich_out)

            # Rich output with empty utilities (--skip-download)
            rich_empty_buf = io.StringIO()
            empty_console = Console(file=rich_empty_buf, width=200, force_terminal=False)
            with (
                patch.object(MOD, "HAS_RICH", True),
                patch.object(MOD, "console", empty_console),
            ):
                MOD.print_summary(
                    archive_path=archive,
                    target_dir=target,
                    filter_res=filter_res,
                    utilities=[],
                )
            rich_empty_out = rich_empty_buf.getvalue()
            self.assertIn("0 (none)", rich_empty_out)
            self.assertNotIn("FTB Essentials, LuckPerms, Chunky", rich_empty_out)

            # ASCII output with custom utility and empty utilities
            ascii_buf = io.StringIO()
            with patch.object(MOD, "HAS_RICH", False), redirect_stdout(ascii_buf):
                MOD.print_summary(
                    archive_path=archive,
                    target_dir=target,
                    filter_res=filter_res,
                    utilities=[custom_util],
                )
            self.assertIn("1 (Custom Utility Forge)", ascii_buf.getvalue())

            ascii_empty_buf = io.StringIO()
            with patch.object(MOD, "HAS_RICH", False), redirect_stdout(ascii_empty_buf):
                MOD.print_summary(
                    archive_path=archive,
                    target_dir=target,
                    filter_res=filter_res,
                    utilities=[],
                )
            self.assertIn("0 (none)", ascii_empty_buf.getvalue())

    def test_escapes_bracketed_names_in_rich_summary_without_markup_error(self) -> None:
        from rich.console import Console

        bracketed_util = MOD.UtilityMod(
            name="Util [bold",
            purpose="Testing [red]tag[/]",
            default_filename="util-[1.20.1].jar",
            filename_pattern=r"^util-.*\.jar$",
            urls=["https://example.com/util.jar"],
        )
        filter_res = MOD.FilterResult(
            total_index_mods=1,
            client_mods_excluded=[
                MOD.PackwizMod(
                    slug="bad",
                    name="Mod [/red]",
                    filename="mod-[client].jar",
                    side="client",
                )
            ],
            unindexed_server_mods=[
                MOD.ArchiveEntry(
                    path="mods/extra-[1.0].jar",
                    filename="extra-[1.0].jar",
                    size=2048,
                    is_dir=False,
                )
            ],
        )

        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "mods-[pack].7z"
            archive.write_bytes(b"7z")
            target = Path(tmp) / "out-[dir]"

            rich_buf = io.StringIO()
            test_console = Console(file=rich_buf, width=200, force_terminal=False)
            with (
                patch.object(MOD, "HAS_RICH", True),
                patch.object(MOD, "console", test_console),
            ):
                MOD.print_summary(
                    archive_path=archive,
                    target_dir=target,
                    filter_res=filter_res,
                    utilities=[bracketed_util],
                    verbose=True,
                    upload_dest="host:/mods/[srv]",
                )
            rich_out = rich_buf.getvalue()
            self.assertIn("Mod [/red]", rich_out)
            self.assertIn("mod-[client].jar", rich_out)
            self.assertIn("extra-[1.0].jar", rich_out)
            self.assertIn("Util [bold", rich_out)
            self.assertIn("util-[1.20.1].jar", rich_out)
            self.assertIn("host:/mods/[srv]", rich_out)


class MainUtilityDownloadFailureTests(unittest.TestCase):
    def test_failed_utility_download_exits_nonzero_before_ssh_upload(self) -> None:
        util_ok = MOD.UtilityMod(
            name="Ok Util",
            purpose="Ok",
            default_filename="ok-1.0.jar",
            filename_pattern=r"^ok-.*\.jar$",
            urls=["https://example.com/ok-1.0.jar"],
        )
        util_fail = MOD.UtilityMod(
            name="Broken Util",
            purpose="Broken",
            default_filename="broken-1.0.jar",
            filename_pattern=r"^broken-.*\.jar$",
            urls=["https://example.com/broken-1.0.jar"],
        )
        entry = MOD.ArchiveEntry("mods/server.jar", "server.jar", 100, False)

        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "mods.7z"
            archive.write_bytes(b"7z")
            extract_dir = Path(tmp) / "out"
            argv = [
                "prepare-minecraft-mods.py",
                "--archive",
                str(archive),
                "--extract-dir",
                str(extract_dir),
                "--upload-ssh",
                "host:/data/mods",
            ]

            with (
                patch.object(sys, "argv", argv),
                patch.object(MOD, "SERVER_UTILITIES", [util_ok, util_fail]),
                patch.object(MOD, "check_7z_installed", return_value="7z"),
                patch.object(MOD, "list_archive_entries", return_value=[entry]),
                patch.object(MOD, "parse_packwiz_index", return_value={}),
                patch.object(MOD, "print_summary"),
                patch.object(MOD, "extract_server_mods", return_value=True),
                patch.object(
                    MOD,
                    "download_utility",
                    side_effect=[
                        (True, "Downloaded", extract_dir / "ok-1.0.jar"),
                        (False, "HTTP 503", None),
                    ],
                ) as dl_mock,
                patch.object(MOD, "patch_mod_incompatibilities") as patch_mock,
                patch.object(MOD, "upload_via_rsync_or_scp") as upload_mock,
            ):
                rc = MOD.main()

            self.assertNotEqual(rc, 0)
            self.assertEqual(dl_mock.call_count, 2)
            patch_mock.assert_not_called()
            upload_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()

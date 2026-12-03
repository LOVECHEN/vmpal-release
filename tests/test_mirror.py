#!/usr/bin/env python3
"""Unit tests for the release mirror (no network).

The tests drive the script with a synthetic in-memory config (placeholder
hosts), so the real upstream hosts / endpoint paths never appear in this repo.
The actual values live only in the VMPAL_MIRROR_CONFIG secret and the private
research repo.
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import mirror  # noqa: E402

FIXTURE = {
    "latest_host": "latest.example.test",
    "files_host": "files.example.test",
    "primary_key": "macos",
    "platforms": [
        {"key": "macos", "label": "macOS", "latest_path": "/r/osx/latest",
         "version_re": r"\d+\.\d+", "assets": ["VMPal.dmg"], "rank": 2, "pad": 3},
        {"key": "windows", "label": "Windows", "latest_path": "/r/win/latest",
         "version_re": r"\d+\.\d+\.\d+", "assets": ["VMPalSetup.exe"], "rank": 1, "pad": 2},
        {"key": "linux", "label": "Linux", "latest_path": "/r/linux/app",
         "version_re": r"\d+", "assets": ["VMPal-aarch64.AppImage", "VMPal-x86_64.AppImage"],
         "rank": 0, "pad": 2},
    ],
}

CONFIG = mirror.load_config(FIXTURE)
MACOS = CONFIG.by_key["macos"]
WINDOWS = CONFIG.by_key["windows"]
LINUX = CONFIG.by_key["linux"]


class ConfigLoading(unittest.TestCase):
    def test_round_trip_fields(self):
        self.assertEqual(CONFIG.latest_host, "latest.example.test")
        self.assertEqual(CONFIG.files_host, "files.example.test")
        self.assertEqual(CONFIG.primary_key, "macos")
        self.assertEqual(sorted(CONFIG.by_key), ["linux", "macos", "windows"])

    def test_latest_and_file_urls(self):
        self.assertEqual(CONFIG.latest_url(MACOS), "https://latest.example.test/r/osx/latest")
        self.assertEqual(
            CONFIG.file_url(MACOS, "0.127", "VMPal.dmg"),
            "https://files.example.test/macos/0.127/VMPal.dmg",
        )

    def test_rejects_missing_fields(self):
        with self.assertRaises(ValueError):
            mirror.load_config({"latest_host": "h", "files_host": "f", "primary_key": "x"})
        with self.assertRaises(ValueError):
            mirror.load_config({**FIXTURE, "platforms": []})

    def test_rejects_bad_regex(self):
        bad = {**FIXTURE, "platforms": [{**FIXTURE["platforms"][0], "version_re": "("}]}
        with self.assertRaises((ValueError, __import__("re").error)):
            mirror.load_config(bad)

    def test_env_loading(self):
        saved = os.environ.get(mirror.CONFIG_ENV)
        try:
            os.environ[mirror.CONFIG_ENV] = json.dumps(FIXTURE)
            cfg = mirror.load_config_from_env(None)
            self.assertEqual(cfg.files_host, "files.example.test")
            os.environ.pop(mirror.CONFIG_ENV)
            with self.assertRaises(ValueError):
                mirror.load_config_from_env(None)
        finally:
            if saved is None:
                os.environ.pop(mirror.CONFIG_ENV, None)
            else:
                os.environ[mirror.CONFIG_ENV] = saved


class TagsAndTitles(unittest.TestCase):
    def test_tag_full_width_unchanged(self):
        self.assertEqual(mirror.Build(MACOS, "0.127").tag, "macos-v0.127")
        self.assertEqual(mirror.Build(WINDOWS, "0.1.11").tag, "windows-v0.1.11")
        self.assertEqual(mirror.Build(LINUX, "11").tag, "linux-v11")

    def test_tag_zero_padded_for_sorting(self):
        self.assertEqual(mirror.Build(MACOS, "0.18").tag, "macos-v0.018")
        self.assertEqual(mirror.Build(MACOS, "0.99").tag, "macos-v0.099")
        self.assertEqual(mirror.Build(WINDOWS, "0.1.2").tag, "windows-v0.1.02")
        self.assertEqual(mirror.Build(LINUX, "1").tag, "linux-v01")
        self.assertLess(mirror.Build(MACOS, "0.99").tag, mirror.Build(MACOS, "0.127").tag)
        self.assertLess(mirror.Build(WINDOWS, "0.1.9").tag, mirror.Build(WINDOWS, "0.1.11").tag)

    def test_title_uses_natural_version(self):
        self.assertEqual(mirror.Build(MACOS, "0.18").title, "VMPal 0.18 · macOS")
        self.assertEqual(mirror.Build(LINUX, "1").title, "VMPal 1 · Linux")


class Urls(unittest.TestCase):
    def test_urls_use_natural_version(self):
        self.assertEqual(
            mirror.Build(MACOS, "0.18").urls(CONFIG),
            [("https://files.example.test/macos/0.18/VMPal.dmg", "VMPal.dmg")],
        )

    def test_urls_multi_asset(self):
        self.assertEqual(
            mirror.Build(LINUX, "11").urls(CONFIG),
            [
                ("https://files.example.test/linux/11/VMPal-aarch64.AppImage", "VMPal-aarch64.AppImage"),
                ("https://files.example.test/linux/11/VMPal-x86_64.AppImage", "VMPal-x86_64.AppImage"),
            ],
        )


class ValidateFileUrl(unittest.TestCase):
    def test_accepts_official(self):
        mirror.validate_file_url(CONFIG, MACOS, "https://files.example.test/macos/0.127/VMPal.dmg", "VMPal.dmg")
        mirror.validate_file_url(CONFIG, WINDOWS, "https://files.example.test/windows/0.1.11/VMPalSetup.exe", "VMPalSetup.exe")
        mirror.validate_file_url(CONFIG, LINUX, "https://files.example.test/linux/11/VMPal-x86_64.AppImage", "VMPal-x86_64.AppImage")

    def test_rejects_wrong_url(self):
        for url in [
            "https://evil.com/macos/0.127/VMPal.dmg",
            "http://files.example.test/macos/0.127/VMPal.dmg",            # not https
            "https://files.example.test:8443/macos/0.127/VMPal.dmg",       # port
            "https://user@files.example.test/macos/0.127/VMPal.dmg",       # userinfo
            "https://files.example.test/macos/0.127/VMPal.dmg?x=1",        # query
            "https://files.example.test/macos/0.127/VMPal.dmg#frag",       # fragment
            "https://files.example.test/windows/0.127/VMPal.dmg",          # wrong platform dir
            "https://files.example.test/macos/0.127/evil.dmg",             # wrong filename
            "https://files.example.test/macos/latest/VMPal.dmg",           # bad version segment
        ]:
            with self.assertRaises(ValueError, msg=url):
                mirror.validate_file_url(CONFIG, MACOS, url, "VMPal.dmg")


class BackfillVersions(unittest.TestCase):
    def test_macos(self):
        self.assertEqual(mirror.backfill_versions(MACOS, "0.5"),
                         ["0.5", "0.4", "0.3", "0.2", "0.1"])

    def test_windows(self):
        self.assertEqual(mirror.backfill_versions(WINDOWS, "0.1.3"),
                         ["0.1.3", "0.1.2", "0.1.1"])

    def test_linux(self):
        self.assertEqual(mirror.backfill_versions(LINUX, "3"), ["3", "2", "1"])


class VersionOrdering(unittest.TestCase):
    def test_version_key(self):
        self.assertEqual(mirror.version_key("0.127"), (0, 127))
        self.assertEqual(mirror.version_key("0.1.11"), (0, 1, 11))
        self.assertEqual(mirror.version_key("11"), (11,))
        self.assertLess(mirror.version_key("0.99"), mirror.version_key("0.100"))
        self.assertLess(mirror.version_key("0.1.9"), mirror.version_key("0.1.10"))

    def test_publish_order_groups_by_platform_then_version(self):
        builds = [
            mirror.Build(MACOS, "0.127"),
            mirror.Build(LINUX, "11"),
            mirror.Build(WINDOWS, "0.1.10"),
            mirror.Build(MACOS, "0.99"),
            mirror.Build(LINUX, "2"),
            mirror.Build(WINDOWS, "0.1.11"),
        ]
        ordered = sorted(builds, key=lambda b: b.publish_key)
        self.assertEqual(
            [b.tag for b in ordered],
            ["linux-v02", "linux-v11",
             "windows-v0.1.10", "windows-v0.1.11",
             "macos-v0.099", "macos-v0.127"],
        )


class ResolveLatest(unittest.TestCase):
    def _patch_opener(self, status, location):
        class FakeResp:
            def __init__(self):
                self.headers = {"Location": location}
            def read(self, *a):
                return b""
            def geturl(self):
                return location
        class FakeOpener:
            def open(self, request, timeout=None):
                if status == 200:
                    return FakeResp()
                raise mirror.urllib.error.HTTPError(
                    request.full_url, status, "redir", {"Location": location}, None
                )
        self._orig = mirror._OPENER
        mirror._OPENER = FakeOpener()

    def tearDown(self):
        if hasattr(self, "_orig"):
            mirror._OPENER = self._orig

    def test_parses_version_from_302(self):
        self._patch_opener(302, "https://files.example.test/macos/0.127/VMPal.dmg")
        self.assertEqual(mirror.resolve_latest(CONFIG, MACOS), "0.127")

    def test_rejects_offsite_redirect(self):
        self._patch_opener(302, "https://evil.com/macos/9.9/VMPal.dmg")
        with self.assertRaises(ValueError):
            mirror.resolve_latest(CONFIG, MACOS)

    def test_rejects_bad_version(self):
        self._patch_opener(302, "https://files.example.test/macos/latest/VMPal.dmg")
        with self.assertRaises(ValueError):
            mirror.resolve_latest(CONFIG, MACOS)


if __name__ == "__main__":
    unittest.main()

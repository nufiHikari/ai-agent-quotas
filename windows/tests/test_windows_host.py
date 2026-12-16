"""Offline tests for the Windows host, snapshot contract and Win32 primitives.

No real quota collection, credentials, network access or system registration
is used.  Collectors are injected fakes and all files live in temp dirs.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
HOST_DIR = REPO_ROOT / "windows" / "host"
for _path in (str(REPO_ROOT), str(HOST_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import ai_quotas  # noqa: E402
import ai_quotas_win  # noqa: E402
import quota_snapshot  # noqa: E402
import win_runtime  # noqa: E402


class FakeClock:
    def __init__(self, wall: float = 1_700_000_000.0, mono: float = 100.0) -> None:
        self.wall = wall
        self.mono = mono

    def wall_fn(self) -> float:
        return self.wall

    def mono_fn(self) -> float:
        return self.mono


def make_groups(*percents: float) -> list[ai_quotas.ProviderQuota]:
    windows = [
        ai_quotas.QuotaWindow(
            key=f"w{index}",
            label=f"5h" if index == 0 else f"W{index}",
            remaining=float(percent),
        )
        for index, percent in enumerate(percents)
    ]
    return [
        ai_quotas.ProviderQuota(
            provider="codex",
            title="Codex (Pro)",
            windows=windows,
            details=["Plan: Pro"],
            accent="#FF9F0A",
        )
    ]


class TempDirTestCase(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data_dir = self.root / "data"
        self.store = quota_snapshot.SnapshotStore(self.data_dir)


class CleanTextTests(unittest.TestCase):
    def test_redacts_secrets_and_control_characters(self):
        secret = "sk-fake-secret-123456"
        text = (
            f"Authorization: Bearer {secret}\nnext\u202e line\x00 "
            "api_key=abc123"
        )
        cleaned = quota_snapshot.clean_text(text, 200)
        self.assertNotIn(secret, cleaned)
        self.assertNotIn("abc123", cleaned)
        self.assertIn("[redacted]", cleaned)
        self.assertNotIn("\n", cleaned)
        self.assertNotIn("\u202e", cleaned)
        self.assertNotIn("\x00", cleaned)

    def test_truncates_and_collapses_whitespace(self):
        self.assertEqual(quota_snapshot.clean_text("  a   b\tc  ", 20), "a b c")
        self.assertEqual(quota_snapshot.clean_text("abcdefghij", 5), "abcd\u2026")
        self.assertEqual(quota_snapshot.clean_text("abcdefghij", 1), "\u2026")
        self.assertEqual(quota_snapshot.clean_text(None, 10), "")
        self.assertEqual(quota_snapshot.clean_text("abc", 0), "")


class SnapshotBuildTests(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.now = dt.datetime(2030, 1, 1, 12, 0, tzinfo=dt.timezone.utc)

    def test_allowlist_schema_and_sanitization(self):
        secret = "sk-fake-secret-123456"
        groups = []
        for index in range(7):
            details = [
                f"detail {index} api_key={secret}",
                "second",
                "third",
            ]
            windows = []
            for w_index in range(6):
                windows.append(
                    ai_quotas.QuotaWindow(
                        key=f"w{w_index}",
                        label="label" + "x" * 50,
                        remaining=[100, 9.9, 24.9, 10, 25, -5][w_index],
                        reset_at=None,
                    )
                )
            groups.append(
                ai_quotas.ProviderQuota(
                    provider=f"p{index}",
                    title=f"  Provider {index}\n",
                    windows=windows,
                    details=details,
                    accent="#123456",
                    icon="dialog-information",
                )
            )
        groups.insert(
            1,
            ai_quotas.ProviderQuota(
                provider="broken",
                title="Broken",
                error=f"Bearer {secret}\nboom\x00",
                details=["ignored detail"],
                windows=[ai_quotas.QuotaWindow("w", "5h", 1.0)],
            ),
        )

        snapshot = quota_snapshot.build_snapshot(
            groups,
            visible=True,
            updated_ms=123456789,
            updated_text="10:35:21",
            attempt_ms=123456790,
            stale=False,
            stale_after_seconds=660,
            notice="",
            now=self.now,
        )

        self.assertEqual(
            list(snapshot.keys()),
            [
                "version",
                "visible",
                "updated_ms",
                "updated_text",
                "attempt_ms",
                "stale",
                "stale_after_seconds",
                "lowest_percent",
                "has_errors",
                "notice",
                "groups",
            ],
        )
        self.assertEqual(snapshot["version"], 1)
        self.assertEqual(len(snapshot["groups"]), quota_snapshot.MAX_GROUPS)
        self.assertEqual(snapshot["groups"][0]["title"], "Provider 0")
        self.assertEqual(
            list(snapshot["groups"][0].keys()),
            ["title", "error", "details", "windows"],
        )
        self.assertEqual(len(snapshot["groups"][0]["details"]), 2)
        self.assertNotIn(secret, json.dumps(snapshot, ensure_ascii=False))
        self.assertEqual(len(snapshot["groups"][0]["windows"]), 4)
        first_windows = snapshot["groups"][0]["windows"]
        self.assertEqual([w["percent"] for w in first_windows], [100, 9, 24, 10])
        self.assertEqual(
            list(first_windows[0].keys()), ["label", "percent", "reset"]
        )
        self.assertLessEqual(
            len(first_windows[0]["label"]), quota_snapshot.MAX_LABEL_LEN
        )
        self.assertEqual(first_windows[0]["reset"], "\u2014")

        broken = snapshot["groups"][1]
        self.assertEqual(broken["title"], "Broken")
        self.assertNotIn(secret, broken["error"])
        self.assertIn("[redacted]", broken["error"])
        self.assertNotIn("\n", broken["error"])
        self.assertEqual(broken["details"], [])
        self.assertEqual(broken["windows"], [])

        # Headline summary is computed before display caps/truncation.  The
        # broken group is still an error, and group 0's capped-out -5% window
        # (clamped to 0) remains part of the true minimum.
        self.assertEqual(snapshot["lowest_percent"], 0)
        self.assertIs(snapshot["has_errors"], True)
        self.assertEqual(quota_snapshot.lowest_percent(snapshot), 0)
        encoded = json.dumps(snapshot).encode("utf-8")
        self.assertLessEqual(len(encoded), quota_snapshot.MAX_SNAPSHOT_BYTES)

    def test_defaults_limits_and_numeric_edges(self):
        long_text = "x" * 500
        group = ai_quotas.ProviderQuota(
            provider="x",
            title="",
            windows=[
                ai_quotas.QuotaWindow("a", "", 50.0),
                ai_quotas.QuotaWindow("b", long_text, float("nan")),
                ai_quotas.QuotaWindow("c", "inf", float("inf")),
                ai_quotas.QuotaWindow("d", "neg", -12.0),
                ai_quotas.QuotaWindow(
                    "e",
                    "future",
                    75.0,
                    reset_at=self.now + dt.timedelta(hours=2),
                ),
            ],
            details=["", "  ", long_text, "extra"],
        )
        snapshot = quota_snapshot.build_snapshot(
            [group], visible=True, now=self.now, stale_after_seconds=0
        )
        self.assertEqual(snapshot["groups"][0]["title"], "Provider")
        self.assertEqual(snapshot["stale_after_seconds"], 1)
        self.assertEqual(snapshot["updated_ms"], 0)
        self.assertEqual(snapshot["attempt_ms"], 0)
        windows = snapshot["groups"][0]["windows"]
        self.assertEqual(
            [w["label"] for w in windows],
            [quota_snapshot.clean_text(long_text, quota_snapshot.MAX_LABEL_LEN), "inf", "neg", "future"],
        )
        self.assertEqual([w["percent"] for w in windows], [0, 0, 0, 75])
        self.assertEqual(len(windows[0]["label"]), quota_snapshot.MAX_LABEL_LEN)
        self.assertIn("2h 0m", windows[3]["reset"])
        self.assertEqual(len(snapshot["groups"][0]["details"]), 2)
        self.assertLessEqual(
            len(snapshot["groups"][0]["details"][0]), quota_snapshot.MAX_DETAIL_LEN
        )
        self.assertEqual(snapshot["lowest_percent"], 0)
        self.assertIs(snapshot["has_errors"], False)

    def test_summary_uses_all_windows_before_display_caps(self):
        groups = [
            ai_quotas.ProviderQuota(
                provider=f"p{index}",
                title=f"Provider {index}",
                windows=[
                    ai_quotas.QuotaWindow(
                        key=f"w{w}", label=f"w{w}", remaining=60.0
                    )
                    for w in range(4)
                ]
                + [ai_quotas.QuotaWindow("low", "low", 3.0)],
            )
            for index in range(5)
        ]
        groups.append(
            ai_quotas.ProviderQuota(
                provider="p6",
                title="Hidden by cap",
                windows=[ai_quotas.QuotaWindow("w", "5h", 5.0)],
            )
        )
        groups.append(
            ai_quotas.ProviderQuota(
                provider="broken", title="Broken", error="offline"
            )
        )
        snapshot = quota_snapshot.build_snapshot(
            groups, visible=True, now=self.now
        )
        self.assertEqual(len(snapshot["groups"]), quota_snapshot.MAX_GROUPS)
        self.assertEqual(len(snapshot["groups"][0]["windows"]), quota_snapshot.MAX_WINDOWS)
        self.assertEqual(snapshot["lowest_percent"], 3)
        self.assertIs(snapshot["has_errors"], True)
        self.assertEqual(quota_snapshot.lowest_percent(snapshot), 3)

    def test_summarize_groups_ignores_error_windows(self):
        groups = [
            ai_quotas.ProviderQuota(
                provider="bad",
                title="Bad",
                error="offline",
                windows=[ai_quotas.QuotaWindow("a", "5h", 1.0)],
            ),
            ai_quotas.ProviderQuota(
                provider="ok",
                title="OK",
                windows=[ai_quotas.QuotaWindow("a", "5h", 35.0)],
            ),
        ]
        lowest, has_errors = quota_snapshot.summarize_groups(groups)
        self.assertEqual(lowest, 35)
        self.assertTrue(has_errors)
        self.assertEqual(quota_snapshot.summarize_groups([]), (None, False))
        low_only, errors_only = quota_snapshot.summarize_groups(
            [ai_quotas.ProviderQuota(provider="x", title="X", error="bad")]
        )
        self.assertIsNone(low_only)
        self.assertTrue(errors_only)

    def test_compose_clamps_and_sanitizes_top_level(self):
        snapshot = quota_snapshot.compose_snapshot(
            visible=1,  # type: ignore[arg-type]
            groups=[],
            updated_ms=-5,
            updated_text="t\n" * 50,
            attempt_ms=-1,
            stale=1,  # type: ignore[arg-type]
            stale_after_seconds=999999,
            lowest_percent=250,
            has_errors=1,  # type: ignore[arg-type]
            notice="Bearer sk-fake-secret-123456\nboom",
        )
        self.assertIs(snapshot["visible"], True)
        self.assertIs(snapshot["stale"], True)
        self.assertEqual(snapshot["updated_ms"], 0)
        self.assertEqual(snapshot["attempt_ms"], 0)
        self.assertEqual(snapshot["stale_after_seconds"], 86400)
        self.assertEqual(snapshot["lowest_percent"], 100)
        self.assertIs(snapshot["has_errors"], True)
        self.assertLessEqual(
            len(snapshot["updated_text"]), quota_snapshot.MAX_UPDATED_TEXT_LEN
        )
        self.assertNotIn("sk-fake-secret", snapshot["notice"])
        self.assertEqual(snapshot["groups"], [])

    def test_lowest_percent_handles_empty_and_errors(self):
        self.assertIsNone(quota_snapshot.lowest_percent({"groups": []}))
        self.assertIsNone(
            quota_snapshot.lowest_percent(
                {
                    "groups": [
                        {"error": "offline", "windows": [{"percent": 5}]},
                        {"error": "", "windows": []},
                    ]
                }
            )
        )
        self.assertEqual(
            quota_snapshot.lowest_percent(
                {
                    "groups": [
                        {"error": "", "windows": [{"percent": 30}, {"percent": 12}]},
                        {"error": "", "windows": [{"percent": 25}]},
                    ]
                }
            ),
            12,
        )

    def test_store_atomic_replace_and_limit(self):
        with tempfile.TemporaryDirectory() as temp:
            store = quota_snapshot.SnapshotStore(Path(temp) / "nested" / "data")
            first = quota_snapshot.compose_snapshot(visible=False, groups=[])
            store.write(first)
            self.assertEqual(store.read(), first)
            second = quota_snapshot.compose_snapshot(
                visible=True, groups=[], updated_text="10:00:00"
            )
            store.write(second)
            self.assertEqual(store.read(), second)
            self.assertEqual(
                [path.name for path in store.data_dir.iterdir()],
                [quota_snapshot.SNAPSHOT_FILENAME],
            )
            with self.assertRaises(ValueError):
                store.write({"version": 1, "pad": "x" * (70 * 1024)})
            self.assertEqual(store.read(), second)
            store.path.write_text("not json", encoding="utf-8")
            self.assertIsNone(store.read())

    def test_resolve_data_dir_precedence(self):
        with mock.patch.dict(
            os.environ,
            {"AI_AGENT_QUOTAS_WIN_DIR": "", "LOCALAPPDATA": str(self.root / "local")},
        ):
            self.assertEqual(
                quota_snapshot.resolve_data_dir(), self.root / "local" / "ai-agent-quotas"
            )
            self.assertEqual(
                quota_snapshot.resolve_data_dir(self.root / "explicit"),
                self.root / "explicit",
            )
        with mock.patch.dict(
            os.environ,
            {
                "AI_AGENT_QUOTAS_WIN_DIR": str(self.root / "envdir"),
                "LOCALAPPDATA": str(self.root / "local"),
            },
        ):
            self.assertEqual(quota_snapshot.resolve_data_dir(), self.root / "envdir")


class ProcessWatcherTests(unittest.TestCase):
    def test_default_watches_delta_and_zed_case_insensitively(self):
        self.assertEqual(
            win_runtime.DEFAULT_PROCESS_NAMES, ("delta-app.exe", "zed.exe")
        )
        self.assertEqual(
            ai_quotas_win.DEFAULT_PROCESS_NAMES, win_runtime.DEFAULT_PROCESS_NAMES
        )
        watcher = win_runtime.ProcessWatcher(lister=lambda: [])
        self.assertEqual(watcher.names, ("delta-app.exe", "zed.exe"))
        entries = [
            (1, "delta-app.exe"),
            (2, "zed.exe"),
            (3, "ZED.EXE"),
            (4, "zeditor.exe"),
            (5, "code.exe"),
            (6, "C:\\Apps\\Zed\\zed.exe"),
        ]
        self.assertEqual(watcher.matching_pids(entries), [1, 2, 3, 6])

    def test_explicit_names_override_default_list(self):
        watcher = win_runtime.ProcessWatcher(["code.exe"], lister=lambda: [])
        self.assertEqual(watcher.names, ("code.exe",))
        entries = [(1, "delta-app.exe"), (2, "zed.exe"), (3, "code.exe")]
        self.assertEqual(watcher.matching_pids(entries), [3])

    def test_matches_multiple_pids_case_insensitively(self):
        watcher = win_runtime.ProcessWatcher(
            ["delta-app.exe", "Delta-App.exe", "helper"], lister=lambda: []
        )
        self.assertEqual(watcher.names, ("delta-app.exe", "helper.exe"))
        entries = [
            (10, "delta-app.exe"),
            (20, "DELTA-APP.EXE"),
            (30, "delta-app-helper.exe"),
            (40, "C:\\Program Files\\Delta\\delta-app.exe"),
            (50, "helper.exe"),
            (60, ""),
        ]
        self.assertEqual(watcher.matching_pids(entries), [10, 20, 40, 50])
        self.assertEqual(watcher.matching_pids([(1, "other.exe")]), [])

    def test_running_pids_reflects_exit_of_only_one_process(self):
        state = {"entries": [(100, "delta-app.exe"), (200, "delta-app.exe")]}
        watcher = win_runtime.ProcessWatcher(["delta-app.exe"], lister=lambda: state["entries"])
        self.assertEqual(watcher.running_pids(), [100, 200])
        state["entries"] = [(200, "delta-app.exe")]
        self.assertEqual(watcher.running_pids(), [200])
        state["entries"] = []
        self.assertEqual(watcher.running_pids(), [])

    def test_lister_failure_is_treated_as_not_running(self):
        def broken():
            raise OSError("snapshot failed")

        watcher = win_runtime.ProcessWatcher(["delta-app.exe"], lister=broken)
        self.assertEqual(watcher.running_pids(), [])

    @unittest.skipUnless(win_runtime.IS_WINDOWS, "Toolhelp is Windows-only")
    def test_toolhelp_enumeration_sees_current_process(self):
        entries = win_runtime.list_process_entries()
        self.assertTrue(entries)
        self.assertIn(os.getpid(), [pid for pid, _name in entries])
        current = dict(entries)[os.getpid()]
        self.assertTrue(current.lower().endswith(".exe"))


class QuotaHostTests(TempDirTestCase):
    def make_host(
        self,
        collector,
        *,
        interval: float = 300.0,
        debounce: float = 1.5,
        stale_after: int = 120,
        clock: FakeClock | None = None,
    ) -> tuple[ai_quotas_win.QuotaHost, FakeClock]:
        fake_clock = clock or FakeClock()
        host = ai_quotas_win.QuotaHost(
            store=self.store,
            collector=collector,
            interval=interval,
            debounce=debounce,
            stale_after_seconds=stale_after,
            clock=fake_clock.wall_fn,
            mono_clock=fake_clock.mono_fn,
        )
        return host, fake_clock

    def test_no_delta_means_hidden_and_zero_collections(self):
        calls = []

        def collector():
            calls.append(1)
            return make_groups(45)

        host, clock = self.make_host(collector)
        host.initialize()
        snapshot = self.store.read()
        self.assertIsNotNone(snapshot)
        assert snapshot is not None
        self.assertFalse(snapshot["visible"])
        self.assertEqual(snapshot["groups"], [])

        host.update_presence(False, [], clock.mono)
        self.assertFalse(host.is_visible)
        self.assertFalse(host.request_refresh("manual"))
        host.maybe_auto_refresh(clock.mono + 1000)
        host._perform_refresh("manual")
        self.assertEqual(calls, [])
        snapshot = self.store.read()
        assert snapshot is not None
        self.assertFalse(snapshot["visible"])

    def test_delta_start_shows_then_refreshes_and_auto_refreshes(self):
        calls = []

        def collector():
            calls.append(1)
            return make_groups(45)

        host, clock = self.make_host(collector, interval=300)
        host.initialize()
        host.update_presence(True, [10, 11], clock.mono)
        self.assertTrue(host.is_visible)
        self.assertEqual(calls, [])
        loading = self.store.read()
        assert loading is not None
        self.assertTrue(loading["visible"])
        self.assertEqual(loading["groups"], [])
        self.assertEqual(loading["updated_ms"], 0)

        host._perform_refresh("presence")
        self.assertEqual(len(calls), 1)
        snapshot = self.store.read()
        assert snapshot is not None
        self.assertTrue(snapshot["visible"])
        self.assertEqual(quota_snapshot.lowest_percent(snapshot), 45)
        self.assertEqual(snapshot["updated_ms"], int(clock.wall * 1000))
        self.assertEqual(snapshot["attempt_ms"], int(clock.wall * 1000))
        self.assertFalse(snapshot["stale"])
        self.assertEqual(snapshot["notice"], "")
        self.assertEqual(len(snapshot["groups"]), 1)
        self.assertEqual(snapshot["groups"][0]["title"], "Codex (Pro)")
        self.assertTrue(snapshot["updated_text"])
        self.assertEqual(snapshot["lowest_percent"], 45)
        self.assertIs(snapshot["has_errors"], False)

        self.assertFalse(host.maybe_auto_refresh(clock.mono + 299))
        self.assertTrue(host.maybe_auto_refresh(clock.mono + 301))
        clock.mono += 301
        clock.wall += 301
        host._perform_refresh("auto")
        self.assertEqual(len(calls), 2)
        snapshot = self.store.read()
        assert snapshot is not None
        self.assertEqual(snapshot["updated_ms"], int(clock.wall * 1000))

    def test_any_watched_editor_keeps_visible_until_last_exits(self):
        calls = []

        def collector():
            calls.append(1)
            return make_groups(60)

        state = {"entries": [(100, "delta-app.exe"), (200, "zed.exe")]}
        watcher = win_runtime.ProcessWatcher(lister=lambda: state["entries"])
        self.assertEqual(watcher.names, ("delta-app.exe", "zed.exe"))
        host, _clock = self.make_host(collector, interval=300, debounce=1.5)
        host.initialize()

        def observe(now: float, entries: list[tuple[int, str]]) -> list[int]:
            state["entries"] = entries
            pids = watcher.running_pids()
            host.update_presence(bool(pids), pids, now)
            return pids

        self.assertEqual(
            observe(10.0, [(100, "delta-app.exe"), (200, "zed.exe")]), [100, 200]
        )
        host._perform_refresh("presence")
        self.assertTrue(host.is_visible)

        # Delta exits while Zed remains: stay visible without a hide timer.
        self.assertEqual(observe(20.0, [(200, "zed.exe")]), [200])
        self.assertTrue(host.is_visible)
        observe(120.0, [(200, "zed.exe")])
        self.assertTrue(host.is_visible)

        # Multiple Zed processes: closing one keeps the display alive.
        observe(130.0, [(201, "zed.exe"), (202, "ZED.EXE")])
        observe(131.0, [(202, "ZED.EXE")])
        self.assertTrue(host.is_visible)

        # Last watched process exits: 1.5 s debounce, cancelled by a restart.
        self.assertEqual(observe(140.0, []), [])
        self.assertTrue(host.is_visible)
        observe(141.4, [])
        self.assertTrue(host.is_visible)
        observe(141.5, [(300, "zed.exe")])
        self.assertTrue(host.is_visible)
        observe(150.0, [])
        self.assertTrue(host.is_visible)
        observe(151.5, [])
        self.assertFalse(host.is_visible)
        snapshot = self.store.read()
        assert snapshot is not None
        self.assertFalse(snapshot["visible"])
        self.assertEqual(len(calls), 1)
        self.assertFalse(host.request_refresh("manual"))

    def test_exit_debounce_cancels_on_quick_restart_and_hides_after_timeout(self):
        calls = []

        def collector():
            calls.append(1)
            return make_groups(60)

        host, clock = self.make_host(collector, interval=300, debounce=1.5)
        host.initialize()
        host.update_presence(True, [1], 10.0)
        host._perform_refresh("presence")
        self.assertEqual(len(calls), 1)

        # One of several Delta processes exits, another is still alive.
        host.update_presence(True, [2], 20.0)
        self.assertTrue(host.is_visible)

        host.update_presence(False, [], 30.0)
        self.assertTrue(host.is_visible)
        host.update_presence(False, [], 31.4)
        self.assertTrue(host.is_visible)
        # Quick restart during the debounce window cancels hiding.
        host.update_presence(True, [3], 31.5)
        self.assertTrue(host.is_visible)
        host.update_presence(False, [], 40.0)
        host.update_presence(False, [], 41.4)
        self.assertTrue(host.is_visible)
        host.update_presence(False, [], 41.5)
        self.assertFalse(host.is_visible)
        snapshot = self.store.read()
        assert snapshot is not None
        self.assertFalse(snapshot["visible"])
        # Cached groups stay in the hidden file for fast re-show, but no
        # refresh is queued or collected while hidden.
        self.assertEqual(quota_snapshot.lowest_percent(snapshot), 60)
        self.assertFalse(host.request_refresh("manual"))
        host.maybe_auto_refresh(clock.mono + 10000)
        host._perform_refresh("manual")
        self.assertEqual(len(calls), 1)
        host.update_presence(True, [4], 45.0)
        self.assertTrue(host.is_visible)
        self.assertEqual(len(calls), 1)

    def test_host_writes_summary_before_group_caps(self):
        groups = [
            ai_quotas.ProviderQuota(
                provider=f"p{index}",
                title=f"Provider {index}",
                windows=[ai_quotas.QuotaWindow("w", "5h", 60.0)],
            )
            for index in range(5)
        ]
        groups.append(
            ai_quotas.ProviderQuota(
                provider="low",
                title="Low beyond cap",
                windows=[ai_quotas.QuotaWindow("w", "5h", 4.0)],
            )
        )
        groups.append(
            ai_quotas.ProviderQuota(provider="bad", title="Bad", error="offline")
        )
        host, clock = self.make_host(lambda: groups)
        host.initialize()
        host.update_presence(True, [1], clock.mono)
        host._perform_refresh("presence")
        snapshot = self.store.read()
        assert snapshot is not None
        self.assertEqual(len(snapshot["groups"]), quota_snapshot.MAX_GROUPS)
        self.assertEqual(snapshot["lowest_percent"], 4)
        self.assertIs(snapshot["has_errors"], True)
        self.assertEqual(quota_snapshot.lowest_percent(snapshot), 4)

    def test_refresh_failure_preserves_last_good_data_and_marks_stale(self):
        secret = "sk-fake-secret-123456"
        state = {"fail": False}

        def collector():
            if state["fail"]:
                raise RuntimeError(f"backend exploded Bearer {secret}")
            return make_groups(45)

        host, clock = self.make_host(collector)
        host.initialize()
        host.update_presence(True, [1], clock.mono)
        host._perform_refresh("presence")
        good = self.store.read()
        assert good is not None

        state["fail"] = True
        clock.wall += 60
        clock.mono += 300
        host._perform_refresh("auto")
        failed = self.store.read()
        assert failed is not None
        self.assertTrue(failed["visible"])
        self.assertTrue(failed["stale"])
        self.assertEqual(failed["groups"], good["groups"])
        self.assertEqual(failed["lowest_percent"], good["lowest_percent"])
        self.assertEqual(failed["has_errors"], good["has_errors"])
        self.assertEqual(failed["updated_ms"], good["updated_ms"])
        self.assertGreater(failed["attempt_ms"], good["attempt_ms"])
        self.assertIn("Refresh failed", failed["notice"])
        self.assertNotIn(secret, failed["notice"])
        self.assertEqual(quota_snapshot.lowest_percent(failed), 45)

        state["fail"] = False
        clock.wall += 60
        clock.mono += 300
        host._perform_refresh("manual")
        recovered = self.store.read()
        assert recovered is not None
        self.assertFalse(recovered["stale"])
        self.assertEqual(recovered["notice"], "")
        self.assertGreater(recovered["updated_ms"], good["updated_ms"])

    def test_failure_before_first_success_has_no_data(self):
        def collector():
            raise RuntimeError("no credentials sk-fake-secret-123456")

        host, clock = self.make_host(collector)
        host.initialize()
        host.update_presence(True, [1], clock.mono)
        host._perform_refresh("presence")
        snapshot = self.store.read()
        assert snapshot is not None
        self.assertTrue(snapshot["visible"])
        self.assertTrue(snapshot["stale"])
        self.assertEqual(snapshot["groups"], [])
        self.assertEqual(snapshot["updated_ms"], 0)
        self.assertEqual(snapshot["updated_text"], "")
        self.assertGreater(snapshot["attempt_ms"], 0)
        self.assertIsNone(quota_snapshot.lowest_percent(snapshot))
        self.assertIn("Refresh failed", snapshot["notice"])
        self.assertNotIn("sk-fake-secret", snapshot["notice"])

    def test_initialize_hides_stale_visible_snapshot(self):
        old = quota_snapshot.compose_snapshot(visible=True, groups=[])
        self.store.write(old)
        host, _clock = self.make_host(lambda: make_groups(50))
        host.initialize()
        snapshot = self.store.read()
        assert snapshot is not None
        self.assertFalse(snapshot["visible"])

    def test_worker_thread_handles_presence_manual_refresh_auto_and_shutdown(self):
        calls: list[float] = []
        lock = threading.Lock()

        def collector():
            with lock:
                calls.append(time.monotonic())
            return make_groups(40)

        host = ai_quotas_win.QuotaHost(
            store=self.store,
            collector=collector,
            interval=0.05,
            debounce=0.01,
            stale_after_seconds=2,
        )
        host.initialize()
        host.start_worker()
        self.addCleanup(host.shutdown)
        try:
            host.update_presence(True, [1], time.monotonic())
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                snapshot = self.store.read()
                if snapshot and quota_snapshot.lowest_percent(snapshot) == 40:
                    break
                time.sleep(0.01)
            else:
                self.fail("worker did not write the first snapshot")

            snapshot = self.store.read()
            assert snapshot is not None
            first_attempt = snapshot["attempt_ms"]
            self.assertTrue(host.request_refresh("manual"))
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                snapshot = self.store.read()
                if snapshot and snapshot["attempt_ms"] > first_attempt:
                    break
                time.sleep(0.01)
            else:
                self.fail("manual refresh was not picked up")

            now = time.monotonic()
            host.update_presence(False, [], now)
            host.update_presence(False, [], now + 0.01)
            self.assertFalse(host.is_visible)
            time.sleep(0.08)
            snapshot = self.store.read()
            assert snapshot is not None
            self.assertFalse(snapshot["visible"])
            with lock:
                count_hidden = len(calls)
            time.sleep(0.15)
            with lock:
                self.assertEqual(len(calls), count_hidden)
        finally:
            host.shutdown()
        snapshot = self.store.read()
        assert snapshot is not None
        self.assertFalse(snapshot["visible"])

    def test_shutdown_hides_and_joins_worker(self):
        host, clock = self.make_host(lambda: make_groups(50))
        host.initialize()
        host.start_worker()
        host.update_presence(True, [1], clock.mono)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not calls_ready(self.store):
            time.sleep(0.01)
        host.shutdown()
        snapshot = self.store.read()
        assert snapshot is not None
        self.assertFalse(snapshot["visible"])
        self.assertFalse(host.request_refresh("manual"))


def calls_ready(store: quota_snapshot.SnapshotStore) -> bool:
    snapshot = store.read()
    return bool(snapshot and quota_snapshot.lowest_percent(snapshot) == 50)


class RuntimePrimitiveTests(unittest.TestCase):
    @unittest.skipUnless(win_runtime.IS_WINDOWS, "Win32 primitives are Windows-only")
    def test_named_mutex_single_instance_roundtrip(self):
        name = rf"Local\AiAgentQuotas.Test.Mutex.{uuid.uuid4().hex}"
        first = win_runtime.SingleInstanceMutex(name)
        self.assertTrue(first.acquired)
        try:
            second = win_runtime.SingleInstanceMutex(name)
            self.assertFalse(second.acquired)
            second.close()
            self.assertTrue(win_runtime.is_host_running(name))
        finally:
            first.close()
        self.assertFalse(win_runtime.is_host_running(name))
        third = win_runtime.SingleInstanceMutex(name)
        self.assertTrue(third.acquired)
        third.close()

    @unittest.skipUnless(win_runtime.IS_WINDOWS, "Win32 primitives are Windows-only")
    def test_refresh_and_stop_events_are_auto_reset(self):
        suffix = uuid.uuid4().hex
        refresh_name = rf"Local\AiAgentQuotas.Test.Refresh.{suffix}"
        stop_name = rf"Local\AiAgentQuotas.Test.Stop.{suffix}"
        signals = win_runtime.HostSignals(refresh_name, stop_name)
        try:
            self.assertEqual(signals.wait(10), "timeout")
            self.assertTrue(signals.request_refresh())
            self.assertEqual(signals.wait(1000), "refresh")
            self.assertEqual(signals.wait(10), "timeout")
            self.assertTrue(win_runtime.signal_refresh(refresh_name))
            self.assertEqual(signals.wait(1000), "refresh")
            self.assertTrue(win_runtime.signal_stop(stop_name))
            self.assertEqual(signals.wait(1000), "stop")
            self.assertEqual(signals.wait(10), "timeout")
        finally:
            signals.close()
        self.assertFalse(win_runtime.signal_refresh(refresh_name))
        self.assertFalse(win_runtime.signal_stop(stop_name))


class CliAndStatusTests(TempDirTestCase):
    def test_format_status_reads_snapshot_without_collecting(self):
        snapshot = quota_snapshot.build_snapshot(
            make_groups(45),
            visible=True,
            updated_ms=123456789,
            updated_text="10:35:21",
            attempt_ms=123456789,
            stale=True,
            notice="Refresh failed: network down",
        )
        self.store.write(snapshot)
        with mock.patch.object(
            ai_quotas, "collect_all", side_effect=AssertionError("must not collect")
        ):
            text = ai_quotas_win.format_status(self.data_dir, False)
        self.assertIn("Host: not running", text)
        self.assertIn("Visible: yes", text)
        self.assertIn("Lowest: 45%", text)
        self.assertIn("Stale: yes", text)
        self.assertIn("Updated: 10:35:21", text)
        self.assertIn("Groups: 1", text)
        self.assertIn("Notice: Refresh failed: network down", text)

    def test_format_status_missing_snapshot(self):
        text = ai_quotas_win.format_status(self.data_dir, True)
        self.assertIn("Host: running", text)
        self.assertIn("missing or unreadable", text)

    def test_refresh_interval_clamping_and_config_fallback(self):
        self.assertEqual(ai_quotas_win.resolve_refresh_seconds(1), 60)
        self.assertEqual(ai_quotas_win.resolve_refresh_seconds(300), 300)
        self.assertEqual(ai_quotas_win.resolve_refresh_seconds(999999), 86400)
        with mock.patch.object(
            ai_quotas, "load_config", return_value={"refresh_seconds": "bad"}
        ):
            self.assertEqual(
                ai_quotas_win.resolve_refresh_seconds(None),
                ai_quotas.DEFAULT_REFRESH_SECONDS,
            )
        with mock.patch.object(
            ai_quotas, "load_config", return_value={"refresh_seconds": 120}
        ):
            self.assertEqual(ai_quotas_win.resolve_refresh_seconds(None), 120)

    def test_cli_help_lists_commands_and_does_not_start_host(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            with self.assertRaises(SystemExit) as raised:
                ai_quotas_win.main(["--help"])
        self.assertEqual(raised.exception.code, 0)
        help_text = out.getvalue()
        for command in ("host", "status", "refresh", "stop"):
            self.assertIn(command, help_text)

    def test_parser_options(self):
        parser = ai_quotas_win.build_parser()
        args = parser.parse_args(
            ["host", "--process", "delta-app.exe", "--process", "zed", "--interval", "90"]
        )
        self.assertEqual(args.command, "host")
        self.assertEqual(args.processes, ["delta-app.exe", "zed"])
        self.assertEqual(args.interval, 90)
        defaults = parser.parse_args(["host"])
        self.assertIsNone(defaults.processes)
        self.assertFalse(defaults.no_watch)
        nowatch = parser.parse_args(["host", "--no-watch"])
        self.assertTrue(nowatch.no_watch)

    def test_host_cli_defaults_process_override_and_no_watch(self):
        with mock.patch.object(ai_quotas_win, "run_host", return_value=0) as run:
            self.assertEqual(
                ai_quotas_win.main(
                    ["host", "--interval", "120", "--data-dir", str(self.root / "a")]
                ),
                0,
            )
            kwargs = run.call_args.kwargs
            self.assertEqual(kwargs["process_names"], ("delta-app.exe", "zed.exe"))
            self.assertEqual(kwargs["process_names"], win_runtime.DEFAULT_PROCESS_NAMES)
            self.assertTrue(kwargs["watch"])

            run.reset_mock()
            ai_quotas_win.main(
                [
                    "host",
                    "--process",
                    "custom.exe",
                    "--interval",
                    "120",
                    "--data-dir",
                    str(self.root / "b"),
                ]
            )
            kwargs = run.call_args.kwargs
            self.assertEqual(kwargs["process_names"], ("custom.exe",))
            self.assertTrue(kwargs["watch"])

            run.reset_mock()
            ai_quotas_win.main(
                [
                    "host",
                    "--no-watch",
                    "--interval",
                    "120",
                    "--data-dir",
                    str(self.root / "c"),
                ]
            )
            kwargs = run.call_args.kwargs
            self.assertEqual(kwargs["process_names"], win_runtime.DEFAULT_PROCESS_NAMES)
            self.assertFalse(kwargs["watch"])


if __name__ == "__main__":
    unittest.main()

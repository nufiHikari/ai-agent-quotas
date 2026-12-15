"""Offline unit tests for the Windows Phase 1 quota collector.

No real credentials are read and no network requests are made: credential
files live in temporary directories and HTTP/subprocess boundaries are mocked.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import ai_quotas


def load_cli_module():
    path = REPO_ROOT / "ai-quotas-cli.py"
    spec = importlib.util.spec_from_file_location("ai_quotas_cli_test", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class IsolatedTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.appdata = self.root / "appdata"
        self.localappdata = self.root / "localappdata"
        self.empty_path = self.root / "empty-path"
        for directory in (self.home, self.appdata, self.localappdata, self.empty_path):
            directory.mkdir(parents=True, exist_ok=True)
        env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "APPDATA": str(self.appdata),
                "LOCALAPPDATA": str(self.localappdata),
                "XDG_DATA_HOME": str(self.root / "xdg-data"),
                "AI_AGENT_QUOTAS_CONFIG": str(self.root / "missing-config.json"),
                "CODEX_HOME": str(self.root / "codex-home"),
                "AGY_BIN": "",
                "OPENCODE_GO_API_KEY": "",
                "PATH": str(self.empty_path),
                "PATHEXT": ".COM;.EXE;.BAT;.CMD",
                "HTTP_PROXY": "",
                "HTTPS_PROXY": "",
                "ALL_PROXY": "",
                "http_proxy": "",
                "https_proxy": "",
                "all_proxy": "",
            },
            clear=False,
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)
        home_patch = mock.patch.object(ai_quotas, "HOME", self.home)
        home_patch.start()
        self.addCleanup(home_patch.stop)

    def patch_windows(self, value: bool):
        patcher = mock.patch.object(ai_quotas, "IS_WINDOWS", value)
        patcher.start()
        self.addCleanup(patcher.stop)
        return patcher


def sample_groups():
    return [
        ai_quotas.ProviderQuota(
            provider="codex",
            title="Codex (Pro)",
            windows=[
                ai_quotas.QuotaWindow(key="5h", label="5h", remaining=50.0)
            ],
            details=["Plan: Pro"],
            accent="#FF9F0A",
        )
    ]


def agy_payload() -> dict:
    return {
        "status": "SUCCESS",
        "command": {
            "data": {
                "groups": [
                    {
                        "name": "Claude",
                        "description": "Claude & GPT models",
                        "buckets": [
                            {
                                "id": "five_hour",
                                "remainingFraction": 0.5,
                                "resetTime": "2030-01-01T00:00:00Z",
                            },
                            {
                                "id": "weekly",
                                "remainingPercent": 20,
                            },
                        ],
                    }
                ]
            }
        },
    }


class RedactionTests(unittest.TestCase):
    FAKE_SECRETS = (
        "sk-fake-secret-123456",
        "oc_sk_fake_secret_123456",
        "fake-bearer-token-123456",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signaturevalue",
    )

    def test_redacts_credential_like_fragments(self):
        text = (
            "Authorization: Bearer fake-bearer-token-123456; "
            "key sk-fake-secret-123456 and oc_sk_fake_secret_123456; "
            "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signaturevalue; "
            'api_key="abc123" password=hunter2secret '
            '{"access_token": "tok123456"}'
        )
        redacted = ai_quotas.redact_sensitive(text)
        for secret in self.FAKE_SECRETS:
            self.assertNotIn(secret, redacted)
        self.assertNotIn("hunter2secret", redacted)
        self.assertNotIn("tok123456", redacted)
        self.assertIn("[redacted]", redacted)

    def test_keeps_ordinary_error_text(self):
        message = "HTTP 429 too many requests; run `codex login`"
        self.assertEqual(ai_quotas.redact_sensitive(message), message)

    def test_error_group_and_outputs_redact_secrets(self):
        secret = "sk-fake-secret-123456"
        group = ai_quotas.error_group("codex", "Codex", f"failed with {secret}")
        self.assertNotIn(secret, group.error)
        self.assertIn("[redacted]", group.error)

        manual = ai_quotas.ProviderQuota(
            provider="opencode",
            title="OpenCode Go",
            error=f"Bearer {secret}",
            details=[f"api_key={secret}"],
        )
        plain = ai_quotas.render_plain([manual])
        payload = json.dumps(ai_quotas.to_json([manual]))
        self.assertNotIn(secret, plain)
        self.assertNotIn(secret, payload)


class ConfigPathTests(IsolatedTestCase):
    def test_linux_config_paths_unchanged(self):
        self.patch_windows(False)
        with mock.patch.dict(os.environ, {"AI_AGENT_QUOTAS_CONFIG": ""}):
            paths = list(ai_quotas._config_paths())
        self.assertEqual(paths, [self.home / ".config" / "ai-agent-quotas.json"])
        override = self.root / "custom.json"
        with mock.patch.dict(os.environ, {"AI_AGENT_QUOTAS_CONFIG": str(override)}):
            paths = list(ai_quotas._config_paths())
        self.assertEqual(
            paths, [override, self.home / ".config" / "ai-agent-quotas.json"]
        )

    def test_windows_config_paths_and_load(self):
        self.patch_windows(True)
        canonical = self.appdata / "ai-agent-quotas" / "config.json"
        alternative = self.appdata / "ai-agent-quotas.json"
        with mock.patch.dict(os.environ, {"AI_AGENT_QUOTAS_CONFIG": ""}):
            paths = list(ai_quotas._config_paths())
            self.assertEqual(
                paths,
                [
                    canonical,
                    alternative,
                    self.home / ".config" / "ai-agent-quotas.json",
                ],
            )
            canonical.parent.mkdir(parents=True)
            canonical.write_text('{"timeout": 12}', encoding="utf-8")
            self.assertEqual(ai_quotas.load_config(), {"timeout": 12})
            canonical.unlink()
            alternative.write_text('{"timeout": 9}', encoding="utf-8")
            self.assertEqual(ai_quotas.load_config(), {"timeout": 9})

    def test_windows_config_paths_fallback_without_appdata(self):
        self.patch_windows(True)
        with mock.patch.dict(
            os.environ,
            {"APPDATA": "", "AI_AGENT_QUOTAS_CONFIG": ""},
        ):
            paths = list(ai_quotas._config_paths())
        self.assertEqual(
            paths[0],
            self.home / "AppData" / "Roaming" / "ai-agent-quotas" / "config.json",
        )

    def test_override_takes_precedence(self):
        self.patch_windows(True)
        override = self.root / "override.json"
        override.write_text('{"timeout": 7}', encoding="utf-8")
        canonical = self.appdata / "ai-agent-quotas" / "config.json"
        canonical.parent.mkdir(parents=True)
        canonical.write_text('{"timeout": 12}', encoding="utf-8")
        with mock.patch.dict(
            os.environ, {"AI_AGENT_QUOTAS_CONFIG": str(override)}
        ):
            self.assertEqual(ai_quotas.load_config(), {"timeout": 7})

    def test_cloudflare_hint_uses_platform_config_path(self):
        failure = ai_quotas.HttpFailure(
            "HTTP 403", 403, "browser_signature_banned"
        )
        self.patch_windows(True)
        self.assertIn(
            r"%APPDATA%\ai-agent-quotas\config.json",
            ai_quotas._http_error_text(failure),
        )
        ai_quotas.IS_WINDOWS = False
        self.assertIn(
            "~/.config/ai-agent-quotas.json",
            ai_quotas._http_error_text(failure),
        )


class PathAndLookupTests(IsolatedTestCase):
    def test_windows_augmented_path(self):
        self.patch_windows(True)
        first = str(self.root / "first")
        second = str(self.root / "second")
        with mock.patch.dict(os.environ, {"PATH": f"{first};{second};{first}"}):
            entries = ai_quotas.augmented_path().split(";")
        self.assertEqual(entries[:2], [first, second])
        self.assertIn(str(self.appdata / "npm"), entries)
        self.assertIn(
            str(self.localappdata / "Programs" / "Antigravity" / "bin"), entries
        )
        self.assertIn(str(self.localappdata / "Microsoft" / "WindowsApps"), entries)
        self.assertIn(str(self.home / ".opencode" / "bin"), entries)
        self.assertIn(str(self.home / ".antigravity" / "bin"), entries)
        self.assertEqual(len(entries), len({entry.lower() for entry in entries}))

    def test_linux_augmented_path_unchanged(self):
        self.patch_windows(False)
        relative_home = Path("relhome")
        with mock.patch.object(ai_quotas, "HOME", relative_home), mock.patch.dict(
            os.environ, {"PATH": "/custom/bin:/usr/bin:/custom/bin"}
        ):
            entries = ai_quotas.augmented_path().split(":")
        self.assertEqual(entries[:2], ["/custom/bin", "/usr/bin"])
        for expected in (
            "/usr/local/sbin",
            "/usr/local/bin",
            "/usr/sbin",
            "/usr/bin",
            "/sbin",
            "/bin",
            str(relative_home / ".local" / "bin"),
            str(relative_home / ".opencode" / "bin"),
            str(relative_home / ".npm-global" / "bin"),
            str(relative_home / ".bun" / "bin"),
            "/opt/homebrew/bin",
        ):
            self.assertIn(expected, entries)
        self.assertEqual(len(entries), len(set(entries)))

    def test_find_agy_windows_env_override_and_extension(self):
        self.patch_windows(True)
        tools = self.root / "tools"
        tools.mkdir()
        expected = tools / "agy.cmd"
        expected.write_text("@echo off\r\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"AGY_BIN": str(tools / "agy")}):
            self.assertEqual(Path(ai_quotas.find_agy()), expected)
        with mock.patch.dict(os.environ, {"AGY_BIN": str(expected)}):
            self.assertEqual(Path(ai_quotas.find_agy()), expected)

    def test_find_codex_windows_appdata_npm(self):
        self.patch_windows(True)
        npm = self.appdata / "npm"
        npm.mkdir()
        expected = npm / "codex.cmd"
        expected.write_text("@echo off\r\n", encoding="utf-8")
        self.assertEqual(Path(ai_quotas.find_codex()), expected)

    def test_find_codex_linux_layout(self):
        self.patch_windows(False)
        binary_dir = self.home / ".local" / "bin"
        binary_dir.mkdir(parents=True)
        expected = binary_dir / "codex"
        expected.write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(expected, 0o755)
        self.assertEqual(Path(ai_quotas.find_codex()), expected)

    def test_find_terminal_windows_is_empty(self):
        self.patch_windows(True)
        self.assertEqual(ai_quotas.find_terminal(), "")


class OpenCodePathTests(IsolatedTestCase):
    def test_windows_auth_paths(self):
        self.patch_windows(True)
        paths = list(ai_quotas._opencode_auth_paths())
        self.assertEqual(
            paths[:3],
            [
                self.root / "xdg-data" / "opencode" / "auth.json",
                self.appdata / "opencode" / "auth.json",
                self.localappdata / "opencode" / "auth.json",
            ],
        )
        self.assertIn(self.home / ".local/share/opencode/auth.json", paths)

    def test_linux_auth_paths_unchanged(self):
        self.patch_windows(False)
        paths = list(ai_quotas._opencode_auth_paths())
        self.assertNotIn(self.appdata / "opencode" / "auth.json", paths)
        self.assertNotIn(self.localappdata / "opencode" / "auth.json", paths)
        self.assertEqual(
            paths,
            [
                self.root / "xdg-data" / "opencode" / "auth.json",
                self.home / ".local/share/opencode/auth.json",
                self.home / ".config/opencode/auth.json",
                self.home / ".opencode/auth.json",
                self.home / "Library/Application Support/opencode/auth.json",
            ],
        )

    def test_opencode_key_reads_windows_auth_json(self):
        self.patch_windows(True)
        auth = self.appdata / "opencode" / "auth.json"
        auth.parent.mkdir(parents=True)
        auth.write_text(
            json.dumps({"opencode-go": {"key": "oc_fake_auth_key_123456"}}),
            encoding="utf-8",
        )
        with mock.patch.object(ai_quotas, "load_config", return_value={}):
            self.assertEqual(ai_quotas.opencode_key(), "oc_fake_auth_key_123456")

    def _write_db(self, schema: str, rows: list[tuple]) -> None:
        self.patch_windows(True)
        db_dir = self.localappdata / "opencode"
        db_dir.mkdir(parents=True)
        connection = sqlite3.connect(db_dir / "opencode.db")
        connection.execute(schema)
        if rows:
            placeholders = ", ".join("?" for _ in rows[0])
            connection.executemany(f"insert into credential values ({placeholders})", rows)
        connection.commit()
        connection.close()

    def test_opencode_key_reads_windows_db(self):
        self._write_db(
            "create table credential (label text, value text)",
            [("opencode-go", json.dumps({"key": "oc_sk_fake_db_key_123456"}))],
        )
        with mock.patch.object(ai_quotas, "load_config", return_value={}):
            self.assertEqual(ai_quotas.opencode_key(), "oc_sk_fake_db_key_123456")

    def test_opencode_key_reads_new_schema_active_opencode_credential(self):
        self._write_db(
            "create table credential "
            "(integration_id text, label text, value text, active integer)",
            [
                (
                    "opencode",
                    "OpenCode",
                    "oc_sk_disabled_123456",
                    0,
                ),
                (
                    "google",
                    "Google",
                    "oc_sk_google_123456",
                    1,
                ),
                (
                    "opencode",
                    "OpenCode Go",
                    json.dumps({"key": "oc_sk_active_123456"}),
                    1,
                ),
            ],
        )
        with mock.patch.object(ai_quotas, "load_config", return_value={}):
            self.assertEqual(ai_quotas.opencode_key(), "oc_sk_active_123456")

    def test_opencode_key_new_schema_matches_integration_id_exactly(self):
        self._write_db(
            "create table credential "
            "(integration_id text, value text, active integer)",
            [
                (
                    "opencode-google",
                    json.dumps({"key": "oc_sk_other_123456"}),
                    1,
                ),
                (
                    "google",
                    json.dumps({"key": "oc_sk_google_123456"}),
                    1,
                ),
            ],
        )
        with mock.patch.object(ai_quotas, "load_config", return_value={}):
            self.assertEqual(ai_quotas.opencode_key(), "")

    def test_opencode_key_new_schema_accepts_exact_opencode_go_integration(self):
        self._write_db(
            "create table credential "
            "(integration_id text, value text, active integer)",
            [
                (
                    "opencode-go",
                    json.dumps({"key": "oc_sk_go_integration_123456"}),
                    1,
                )
            ],
        )
        with mock.patch.object(ai_quotas, "load_config", return_value={}):
            self.assertEqual(
                ai_quotas.opencode_key(), "oc_sk_go_integration_123456"
            )

    def test_opencode_key_new_schema_skips_inactive_rows(self):
        self._write_db(
            "create table credential "
            "(integration_id text, value text, active integer)",
            [
                (
                    "opencode",
                    json.dumps({"key": "oc_sk_disabled_123456"}),
                    0,
                )
            ],
        )
        with mock.patch.object(ai_quotas, "load_config", return_value={}):
            self.assertEqual(ai_quotas.opencode_key(), "")

    def test_opencode_key_old_schema_requires_exact_label(self):
        self._write_db(
            "create table credential (label text, value text)",
            [
                (
                    "my-opencode-go",
                    json.dumps({"key": "oc_sk_fuzzy_123456"}),
                ),
                (
                    "opencode-google",
                    json.dumps({"key": "oc_sk_google_123456"}),
                ),
                (
                    "OpenCode Go",
                    json.dumps({"key": "oc_sk_exact_label_123456"}),
                ),
            ],
        )
        with mock.patch.object(ai_quotas, "load_config", return_value={}):
            self.assertEqual(ai_quotas.opencode_key(), "oc_sk_exact_label_123456")

    def test_opencode_key_auth_json_ignores_google_entry(self):
        self.patch_windows(True)
        auth = self.appdata / "opencode" / "auth.json"
        auth.parent.mkdir(parents=True)
        auth.write_text(
            json.dumps(
                {
                    "google": {"key": "oc_fake_google_key_123456"},
                    "opencode-google": {"key": "oc_fake_other_key_123456"},
                }
            ),
            encoding="utf-8",
        )
        with mock.patch.object(ai_quotas, "load_config", return_value={}):
            self.assertEqual(ai_quotas.opencode_key(), "")


class ProxyTests(IsolatedTestCase):
    def test_windows_system_proxy_after_config_and_env_before_direct(self):
        self.patch_windows(True)
        with mock.patch.object(
            ai_quotas, "load_config", return_value={"proxy": "http://config-proxy:1111"}
        ), mock.patch.dict(
            os.environ, {"HTTPS_PROXY": "http://env-proxy:2222"}
        ), mock.patch.object(
            ai_quotas.urllib.request,
            "getproxies",
            return_value={"https": "http://system-proxy:3333"},
        ) as getproxies:
            self.assertEqual(
                ai_quotas.proxy_candidates(),
                [
                    "http://config-proxy:1111",
                    "http://env-proxy:2222",
                    "http://system-proxy:3333",
                    "",
                ],
            )
        getproxies.assert_called_once_with()

    def test_windows_system_proxy_normalizes_and_prefers_https(self):
        self.patch_windows(True)
        with mock.patch.object(
            ai_quotas, "load_config", return_value={}
        ), mock.patch.object(
            ai_quotas.urllib.request,
            "getproxies",
            return_value={"HTTP": "http://http-proxy:80", "HTTPS": "system-proxy:443"},
        ):
            self.assertEqual(
                ai_quotas.proxy_candidates(), ["http://system-proxy:443", ""]
            )

    def test_non_windows_does_not_use_system_proxy(self):
        self.patch_windows(False)
        with mock.patch.object(
            ai_quotas, "load_config", return_value={}
        ), mock.patch.object(
            ai_quotas, "_gnome_proxy", return_value=""
        ), mock.patch.object(
            ai_quotas.urllib.request,
            "getproxies",
            return_value={"https": "http://system-proxy:3333"},
        ) as getproxies:
            self.assertEqual(ai_quotas.proxy_candidates(), [""])
        getproxies.assert_not_called()

    def test_windows_system_proxy_errors_are_ignored(self):
        self.patch_windows(True)
        with mock.patch.object(
            ai_quotas, "load_config", return_value={}
        ), mock.patch.object(
            ai_quotas.urllib.request,
            "getproxies",
            side_effect=OSError("registry unavailable"),
        ):
            self.assertEqual(ai_quotas.proxy_candidates(), [""])

    def test_fetch_json_tries_system_proxy_before_direct(self):
        self.patch_windows(True)
        payload = {"usage": {"rolling": {"percent": 10}}}
        calls: list[str] = []

        def fake_request(_url, _headers, _timeout, proxy, _user_agent):
            calls.append(proxy)
            if proxy:
                raise ai_quotas.HttpFailure("proxy timed out")
            return payload

        with mock.patch.object(
            ai_quotas, "load_config", return_value={}
        ), mock.patch.object(
            ai_quotas.urllib.request,
            "getproxies",
            return_value={"https": "http://system-proxy:3333"},
        ), mock.patch.object(
            ai_quotas, "_request_json", side_effect=fake_request
        ):
            result = ai_quotas._fetch_json(["https://example.invalid/usage"], {}, 5)
        self.assertEqual(result, payload)
        self.assertEqual(calls, ["http://system-proxy:3333", ""])


class FetchTests(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        proxy_patch = mock.patch.object(ai_quotas, "preferred_proxy", return_value="")
        proxy_patch.start()
        self.addCleanup(proxy_patch.stop)

    def test_fetch_antigravity_windows_options_and_parse(self):
        self.patch_windows(True)
        completed = subprocess.CompletedProcess(
            ["agy.cmd"], 0, stdout=json.dumps(agy_payload()), stderr=""
        )
        with mock.patch.object(
            ai_quotas, "find_agy", return_value="C:\\fake\\agy.cmd"
        ), mock.patch.object(ai_quotas.subprocess, "run", return_value=completed) as run:
            groups = ai_quotas.fetch_antigravity(timeout=5.5)
        argv, kwargs = run.call_args
        self.assertEqual(argv[0], ["C:\\fake\\agy.cmd", "usage", "--json"])
        self.assertTrue(kwargs["capture_output"])
        self.assertTrue(kwargs["text"])
        self.assertEqual(kwargs["encoding"], "utf-8")
        self.assertEqual(kwargs["errors"], "replace")
        self.assertEqual(kwargs["timeout"], 5.5)
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["env"]["PATH"], ai_quotas.augmented_path())
        self.assertTrue(kwargs["creationflags"] & 0x08000000)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0].title, "Antigravity · Claude & GPT")
        self.assertEqual([window.label for window in groups[0].windows], ["5h", "Weekly"])
        self.assertEqual(groups[0].windows[0].remaining, 50.0)
        self.assertEqual(groups[0].windows[1].remaining, 20.0)

    def test_fetch_antigravity_linux_keeps_unix_options(self):
        self.patch_windows(False)
        completed = subprocess.CompletedProcess(
            ["agy"], 0, stdout=json.dumps(agy_payload()), stderr=""
        )
        with mock.patch.object(
            ai_quotas, "find_agy", return_value="/usr/local/bin/agy"
        ), mock.patch.object(ai_quotas.subprocess, "run", return_value=completed) as run:
            groups = ai_quotas.fetch_antigravity(timeout=3)
        _argv, kwargs = run.call_args
        self.assertNotIn("creationflags", kwargs)
        self.assertEqual(kwargs["encoding"], "utf-8")
        self.assertEqual(kwargs["errors"], "replace")
        self.assertEqual(len(groups), 1)

    def test_fetch_antigravity_redacts_error_output(self):
        self.patch_windows(True)
        secret = "sk-fake-secret-123456"
        completed = subprocess.CompletedProcess(
            ["agy.cmd"], 1, stdout="", stderr=f"fatal: Authorization: Bearer {secret}\n"
        )
        with mock.patch.object(
            ai_quotas, "find_agy", return_value="C:\\fake\\agy.cmd"
        ), mock.patch.object(ai_quotas.subprocess, "run", return_value=completed):
            groups = ai_quotas.fetch_antigravity(timeout=2)
        self.assertNotIn(secret, groups[0].error)
        self.assertIn("[redacted]", groups[0].error)
        self.assertNotIn(secret, ai_quotas.render_plain(groups))
        self.assertNotIn(secret, json.dumps(ai_quotas.to_json(groups)))

    def test_fetch_antigravity_timeout_error(self):
        self.patch_windows(True)
        with mock.patch.object(
            ai_quotas, "find_agy", return_value="C:\\fake\\agy.cmd"
        ), mock.patch.object(
            ai_quotas.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(["agy"], 2),
        ):
            groups = ai_quotas.fetch_antigravity(timeout=2)
        self.assertIn("timed out after 2s", groups[0].error)

    def test_run_cli_decodes_utf8_child_output(self):
        proc = ai_quotas._run_cli(
            [
                sys.executable,
                "-c",
                "import sys; sys.stdout.buffer.write('中文'.encode('utf-8'))",
            ],
            30,
            os.environ.copy(),
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "中文")

    @unittest.skipUnless(os.name == "nt", ".cmd launcher check is Windows-only")
    def test_windows_cmd_launcher_with_utf8_and_spaces(self):
        script = self.root / "emit.py"
        script.write_text(
            "import sys; sys.stdout.buffer.write('{\"ok\": \"中文\"}'.encode('utf-8'))\n",
            encoding="utf-8",
        )
        cmd_path = self.root / "fake agy.cmd"
        cmd_path.write_bytes(
            f'@echo off\r\n"{sys.executable}" "{script}"\r\n'.encode("utf-8")
        )
        with mock.patch.dict(os.environ, {"AGY_BIN": str(cmd_path)}):
            self.assertEqual(Path(ai_quotas.find_agy()), cmd_path)
            proc = ai_quotas._run_cli(
                [ai_quotas.find_agy(), "usage", "--json"],
                30,
                os.environ.copy(),
            )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(json.loads(proc.stdout), {"ok": "中文"})

    def test_fetch_codex_offline(self):
        payload = {
            "plan_type": "pro",
            "rate_limit": {
                "primary_window": {"used_percent": 25, "reset_after_seconds": 600},
                "secondary_window": {"used_percent": 40},
            },
            "credits": {"balance": "0"},
            "rate_limit_reset_credits": {"available_count": 2},
        }
        with mock.patch.object(
            ai_quotas, "_codex_credentials", return_value=("fake-token", "fake-account")
        ), mock.patch.object(ai_quotas, "_fetch_json", return_value=payload) as fetch:
            groups = ai_quotas.fetch_codex(timeout=4)
        self.assertEqual(groups[0].title, "Codex (Pro)")
        self.assertEqual(
            [(window.label, window.remaining) for window in groups[0].windows],
            [("5h", 75.0), ("Weekly", 60.0)],
        )
        self.assertIsNotNone(groups[0].windows[0].reset_at)
        self.assertIn("Plan: Pro", groups[0].details)
        self.assertIn("Rate-limit reset credits: 2", groups[0].details)
        _urls, headers, timeout = fetch.call_args[0]
        self.assertEqual(headers["Authorization"], "Bearer fake-token")
        self.assertEqual(timeout, 4)

    def test_fetch_codex_redacts_http_error_text(self):
        secret = "sk-fake-secret-123456"
        failure = ai_quotas.HttpFailure(
            "HTTP 500",
            500,
            json.dumps({"error": {"message": f"upstream rejected {secret}"}}),
        )
        with mock.patch.object(
            ai_quotas, "_codex_credentials", return_value=("fake-token", "")
        ), mock.patch.object(ai_quotas, "_fetch_json", side_effect=failure):
            groups = ai_quotas.fetch_codex(timeout=4)
        self.assertNotIn(secret, groups[0].error)
        self.assertIn("[redacted]", groups[0].error)

    def test_fetch_opencode_offline(self):
        payload = {
            "usage": {
                "rolling": {
                    "percent": 30,
                    "resetsAt": "2030-01-01T00:00:00Z",
                },
                "weekly": {"percent": 55},
            }
        }
        with mock.patch.object(
            ai_quotas, "opencode_key", return_value="oc_fake_key_123456"
        ), mock.patch.object(ai_quotas, "_fetch_json", return_value=payload) as fetch:
            groups = ai_quotas.fetch_opencode(timeout=6)
        self.assertEqual(groups[0].title, "OpenCode Go")
        self.assertEqual(
            [(window.label, window.remaining) for window in groups[0].windows],
            [("5h", 70.0), ("Weekly", 45.0)],
        )
        self.assertIsNotNone(groups[0].windows[0].reset_at)
        _urls, headers, timeout = fetch.call_args[0]
        self.assertEqual(headers["Authorization"], "Bearer oc_fake_key_123456")
        self.assertEqual(timeout, 6)

    def test_collect_all_order_and_redacted_exception(self):
        secret = "sk-fake-secret-123456"
        antigravity = ai_quotas.ProviderQuota(
            provider="antigravity", title="Antigravity"
        )
        opencode = ai_quotas.ProviderQuota(
            provider="opencode", title="OpenCode Go"
        )

        def fetch_antigravity(_timeout):
            return [antigravity]

        def fetch_codex(_timeout):
            raise RuntimeError(f"boom access_token={secret}")

        def fetch_opencode(_timeout):
            return [opencode]

        with mock.patch.object(
            ai_quotas, "fetch_antigravity", new=fetch_antigravity
        ), mock.patch.object(
            ai_quotas, "fetch_codex", new=fetch_codex
        ), mock.patch.object(
            ai_quotas, "fetch_opencode", new=fetch_opencode
        ), mock.patch.object(ai_quotas, "load_config", return_value={}):
            groups = ai_quotas.collect_all(timeout=1)
        self.assertEqual(
            [group.provider for group in groups],
            ["antigravity", "codex", "opencode"],
        )
        self.assertIn("boom", groups[1].error)
        self.assertNotIn(secret, groups[1].error)
        self.assertIn("[redacted]", groups[1].error)


class CliTests(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.cli = load_cli_module()

    def test_cli_text_output_default_and_dump(self):
        with mock.patch.object(
            ai_quotas, "collect_all", return_value=sample_groups()
        ) as collect, contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(self.cli.main([]), 0)
        collect.assert_called_once_with(timeout=None)
        text = out.getvalue()
        self.assertIn("AI Agent Quotas", text)
        self.assertIn("Codex (Pro)", text)
        self.assertIn("5h", text)
        self.assertIn("50%", text)
        with mock.patch.object(
            ai_quotas, "collect_all", return_value=sample_groups()
        ), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(self.cli.main(["--dump"]), 0)
        self.assertIn("Codex (Pro)", out.getvalue())

    def test_cli_json_output_redacted_and_timeout(self):
        secret = "sk-fake-secret-123456"
        groups = sample_groups() + [
            ai_quotas.ProviderQuota(
                provider="opencode",
                title="OpenCode Go",
                error=f"Bearer {secret}",
                details=[f"api_key={secret}"],
            )
        ]
        with mock.patch.object(
            ai_quotas, "collect_all", return_value=groups
        ) as collect, contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(self.cli.main(["--json", "--timeout", "2.5"]), 0)
        collect.assert_called_once_with(timeout=2.5)
        raw = out.getvalue()
        self.assertNotIn(secret, raw)
        data = json.loads(raw)
        self.assertEqual(data["groups"][0]["provider"], "codex")
        self.assertEqual(data["groups"][1]["error"], "Bearer [redacted]")
        self.assertEqual(data["groups"][0]["windows"][0]["remaining"], 50.0)

    def test_cli_exception_is_redacted_without_traceback(self):
        secret = "sk-fake-secret-123456"
        with mock.patch.object(
            ai_quotas,
            "collect_all",
            side_effect=RuntimeError(f"Authorization: Bearer {secret}"),
        ), contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(
            io.StringIO()
        ) as err:
            self.assertEqual(self.cli.main([]), 1)
        self.assertEqual(out.getvalue(), "")
        stderr = err.getvalue()
        self.assertIn("ai-quotas:", stderr)
        self.assertIn("[redacted]", stderr)
        self.assertNotIn(secret, stderr)
        self.assertNotIn("Traceback", stderr)

    def test_cli_rejects_non_positive_timeout(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit) as raised:
                self.cli.main(["--timeout", "0"])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("--timeout", err.getvalue())

    def test_cli_runs_without_gtk(self):
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "ai-quotas-cli.py"), "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            stdin=subprocess.DEVNULL,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--json", proc.stdout)
        self.assertIn("--dump", proc.stdout)


if __name__ == "__main__":
    unittest.main()

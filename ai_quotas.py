"""Collect remaining quota for Antigravity, Codex and OpenCode Go."""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

HOME = Path.home()
DEFAULT_TIMEOUT = 20.0
DEFAULT_REFRESH_SECONDS = 300
USER_AGENT = "ai-agent-quotas/1.0"
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
IS_WINDOWS = os.name == "nt"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
_DEFAULT_WINDOWS_PATHEXT = (".com", ".exe", ".bat", ".cmd")
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+"),
        "Bearer [redacted]",
    ),
    (
        re.compile(r"\b(?:sk|oc)[_-][A-Za-z0-9_-]{6,}"),
        "[redacted]",
    ),
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}"),
        "[redacted]",
    ),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|id[_-]?token|"
            r"token|authorization|password|secret)"
            r"([\"']?\s*[:=]\s*[\"']?)"
            r"([^\"'\s,;}]+)"
        ),
        r"\1\2[redacted]",
    ),
)


class HttpFailure(RuntimeError):
    def __init__(self, message: str, status: int = 0, body: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.body = body


@dataclass
class QuotaWindow:
    key: str
    label: str
    remaining: float
    reset_at: dt.datetime | None = None
    status: str = "ok"
    detail: str = ""
    order: int = 9

    def row_text(self, now: dt.datetime | None = None) -> str:
        pct = display_percent(self.remaining)
        return (
            f"{self.label:<7} {format_bar(self.remaining)} "
            f"{pct:3d}%  ({format_reset(self.reset_at, now)})"
        )


@dataclass
class ProviderQuota:
    provider: str
    title: str
    windows: list[QuotaWindow] = field(default_factory=list)
    error: str = ""
    details: list[str] = field(default_factory=list)
    accent: str = "#8E8E93"
    icon: str = "dialog-information"

    def lowest_remaining(self) -> float | None:
        values = [window.remaining for window in self.windows]
        return min(values) if values else None


def redact_sensitive(text: object) -> str:
    """Mask credential-like fragments before they reach logs or reports."""
    value = str(text)
    for pattern, replacement in _SECRET_PATTERNS:
        value = pattern.sub(replacement, value)
    return value


def error_group(
    provider: str,
    title: str,
    message: str,
    *,
    accent: str = "#FF453A",
    details: list[str] | None = None,
) -> ProviderQuota:
    return ProviderQuota(
        provider=provider,
        title=title,
        error=redact_sensitive(message),
        accent=accent,
        icon="dialog-error",
        details=details or [],
    )


def display_percent(remaining: float) -> int:
    return int(math.floor(max(0.0, min(100.0, float(remaining))) + 1e-9))


def format_bar(remaining: float, cells: int = 10) -> str:
    remaining = max(0.0, min(100.0, float(remaining)))
    filled = remaining / 100.0 * cells
    full = int(math.floor(filled))
    fraction = filled - full
    bar = "█" * full
    if full < cells:
        if fraction >= 0.5:
            bar += "▌"
            full += 1
        bar += "░" * (cells - full)
    return bar


def format_reset(reset_at: dt.datetime | None, now: dt.datetime | None = None) -> str:
    if reset_at is None:
        return "—"
    if reset_at.tzinfo is None:
        reset_at = reset_at.replace(tzinfo=dt.timezone.utc)
    now = now or dt.datetime.now(dt.timezone.utc)
    seconds = (reset_at - now).total_seconds()
    if seconds <= 0:
        duration = "now"
    else:
        minutes = int(seconds // 60)
        days, remainder = divmod(minutes, 24 * 60)
        hours, minutes = divmod(remainder, 60)
        if days:
            duration = f"{days}d {hours}h"
        elif hours:
            duration = f"{hours}h {minutes}m"
        else:
            duration = f"{minutes}m"
    local = reset_at.astimezone()
    if local.date() == now.astimezone().date():
        stamp = local.strftime("%H:%M")
    else:
        stamp = local.strftime("%m-%d %H:%M")
    return f"{duration} · {stamp}"


def _config_paths():
    paths: list[Path] = []
    override = os.environ.get("AI_AGENT_QUOTAS_CONFIG", "").strip()
    if override:
        paths.append(Path(override).expanduser())
    if IS_WINDOWS:
        appdata = os.environ.get("APPDATA", "").strip()
        if appdata:
            base = Path(appdata).expanduser()
            paths.append(base / "ai-agent-quotas" / "config.json")
            paths.append(base / "ai-agent-quotas.json")
        else:
            paths.append(HOME / "AppData" / "Roaming" / "ai-agent-quotas" / "config.json")
    paths.append(HOME / ".config" / "ai-agent-quotas.json")
    seen: set[str] = set()
    for path in paths:
        key = str(path)
        if key not in seen:
            seen.add(key)
            yield path


def _config_hint() -> str:
    if IS_WINDOWS:
        return r"%APPDATA%\ai-agent-quotas\config.json"
    return "~/.config/ai-agent-quotas.json"


def load_config() -> dict:
    for path in _config_paths():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            return data
    return {}


def _normalize_proxy(value) -> str:
    if not value:
        return ""
    value = str(value).strip()
    if not value or value.lower() == "none":
        return ""
    if "://" not in value:
        value = f"http://{value}"
    if value.lower().startswith("socks"):
        return ""
    return value


def _gnome_proxy() -> str:
    try:
        from gi.repository import Gio
    except Exception:
        return ""
    try:
        mode = Gio.Settings.new("org.gnome.system.proxy").get_string("mode")
        if mode != "manual":
            return ""
        for schema in ("org.gnome.system.proxy.https", "org.gnome.system.proxy.http"):
            settings = Gio.Settings.new(schema)
            host = settings.get_string("host").strip()
            port = settings.get_int("port")
            if host and port:
                return f"http://{host}:{port}"
    except Exception:
        return ""
    return ""


def _system_proxy() -> str:
    if not IS_WINDOWS:
        return ""
    try:
        proxies = urllib.request.getproxies()
    except Exception:
        return ""
    if not isinstance(proxies, dict):
        return ""
    normalized = {str(key).lower(): value for key, value in proxies.items()}
    for scheme in ("https", "http"):
        proxy = _normalize_proxy(normalized.get(scheme, ""))
        if proxy:
            return proxy
    return ""


def proxy_candidates() -> list[str]:
    config = load_config()
    values = [config.get("proxy", "")]
    for key in (
        "HTTPS_PROXY",
        "https_proxy",
        "HTTP_PROXY",
        "http_proxy",
        "ALL_PROXY",
        "all_proxy",
    ):
        values.append(os.environ.get(key, ""))
    values.append(_gnome_proxy())
    values.append(_system_proxy())
    result: list[str] = []
    for value in values:
        proxy = _normalize_proxy(value)
        if proxy and proxy not in result:
            result.append(proxy)
    result.append("")
    return result


def preferred_proxy() -> str:
    for proxy in proxy_candidates():
        if proxy:
            return proxy
    return ""


def _path_separator() -> str:
    return ";" if IS_WINDOWS else ":"


def _extra_path_entries() -> list[str]:
    if IS_WINDOWS:
        entries = [
            str(HOME / ".local/bin"),
            str(HOME / ".opencode/bin"),
            str(HOME / ".npm-global/bin"),
            str(HOME / ".bun/bin"),
            str(HOME / ".antigravity/bin"),
        ]
        appdata = os.environ.get("APPDATA", "").strip()
        if appdata:
            entries.append(str(Path(appdata).expanduser() / "npm"))
        localappdata = os.environ.get("LOCALAPPDATA", "").strip()
        if localappdata:
            local = Path(localappdata).expanduser()
            entries.append(str(local / "Programs" / "Antigravity" / "bin"))
            entries.append(str(local / "Microsoft" / "WindowsApps"))
        return entries
    return [
        "/usr/local/sbin",
        "/usr/local/bin",
        "/usr/sbin",
        "/usr/bin",
        "/sbin",
        "/bin",
        str(HOME / ".local/bin"),
        str(HOME / ".opencode/bin"),
        str(HOME / ".npm-global/bin"),
        str(HOME / ".bun/bin"),
        "/opt/homebrew/bin",
    ]


def augmented_path() -> str:
    separator = _path_separator()
    entries = [
        part for part in os.environ.get("PATH", "").split(separator) if part
    ]
    entries.extend(_extra_path_entries())
    seen: set[str] = set()
    result: list[str] = []
    for entry in entries:
        if IS_WINDOWS:
            entry = entry.strip().strip('"')
        if not entry:
            continue
        key = entry.lower() if IS_WINDOWS else entry
        if key in seen:
            continue
        seen.add(key)
        result.append(entry)
    return separator.join(result)


def _extract_json(text: str):
    text = text.strip()
    if not text:
        raise ValueError("empty output")
    try:
        return json.loads(text)
    except ValueError:
        pass
    cleaned = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text)
    start = cleaned.find("{")
    if start < 0:
        raise ValueError("no JSON object in output")
    value, _ = json.JSONDecoder().raw_decode(cleaned[start:])
    return value


def _parse_time(value) -> dt.datetime | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return dt.datetime.fromtimestamp(float(value), tz=dt.timezone.utc)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        try:
            return dt.datetime.fromtimestamp(float(text), tz=dt.timezone.utc)
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed


def _http_error_text(exc: HttpFailure) -> str:
    body = (exc.body or "").strip()
    if "browser_signature_banned" in body:
        return f"request blocked by Cloudflare; set a proxy in {_config_hint()}"
    try:
        data = json.loads(body)
    except ValueError:
        data = None
    if isinstance(data, dict):
        for key in ("error_description", "message", "detail", "error"):
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                return redact_sensitive(value.strip())[:200]
            if isinstance(value, dict):
                nested = value.get("message")
                if isinstance(nested, str) and nested.strip():
                    return redact_sensitive(nested.strip())[:200]
    if body and not body.startswith("<"):
        return f"HTTP {exc.status}: {redact_sensitive(body)[:200]}"
    if exc.status:
        return f"HTTP {exc.status}"
    return redact_sensitive(str(exc))[:200]


def _request_json(
    url: str,
    headers: dict[str, str],
    timeout: float,
    proxy: str,
    user_agent: str | None,
) -> dict:
    final_headers = dict(headers)
    if user_agent:
        final_headers["User-Agent"] = user_agent
    request = urllib.request.Request(url, headers=final_headers)
    if proxy:
        handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy})
    else:
        handler = urllib.request.ProxyHandler({})
    opener = urllib.request.build_opener(handler)
    try:
        with opener.open(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:
            body = ""
        raise HttpFailure(f"HTTP {exc.code}", exc.code, body) from exc
    except Exception as exc:
        raise HttpFailure(str(exc)) from exc
    try:
        data = json.loads(body)
    except ValueError as exc:
        raise HttpFailure("response was not JSON", 0, body[:500]) from exc
    if not isinstance(data, dict):
        raise HttpFailure("unexpected response shape", 0, body[:500])
    return data


def _fetch_json(
    urls: list[str],
    headers: dict[str, str],
    timeout: float,
    user_agents: tuple[str, ...] = (USER_AGENT,),
) -> dict:
    last_error: HttpFailure | None = None
    for proxy in proxy_candidates():
        for url in urls:
            for user_agent in user_agents:
                try:
                    return _request_json(url, headers, timeout, proxy, user_agent)
                except HttpFailure as exc:
                    last_error = exc
                    if exc.status in (401, 402, 429):
                        raise
                    if exc.status == 403:
                        continue
                    break
    if last_error is not None:
        raise last_error
    raise HttpFailure("request failed")


def _windows_pathext() -> list[str]:
    extensions: list[str] = []
    for part in os.environ.get("PATHEXT", "").split(";"):
        ext = part.strip().lower()
        if not ext:
            continue
        if not ext.startswith("."):
            ext = "." + ext
        if ext not in extensions:
            extensions.append(ext)
    for ext in _DEFAULT_WINDOWS_PATHEXT:
        if ext not in extensions:
            extensions.append(ext)
    return extensions


def _candidate_paths(base: Path) -> list[Path]:
    if not IS_WINDOWS or base.suffix:
        return [base]
    return [base.with_name(base.name + ext) for ext in _windows_pathext()] + [base]


def _is_executable_file(path: Path) -> bool:
    try:
        if not path.is_file():
            return False
    except OSError:
        return False
    if IS_WINDOWS:
        return path.suffix.lower() in _windows_pathext()
    return os.access(path, os.X_OK)


def _first_executable(candidates: list[str], name: str) -> str:
    for candidate in candidates:
        if not candidate:
            continue
        base = Path(candidate).expanduser()
        for path in _candidate_paths(base):
            if _is_executable_file(path):
                return str(path)
    found = shutil.which(name, path=augmented_path())
    return found or ""


def find_agy() -> str:
    candidates = [os.environ.get("AGY_BIN", "")]
    if IS_WINDOWS:
        candidates.extend(
            [
                str(HOME / ".local/bin/agy"),
                str(HOME / ".antigravity/bin/agy"),
                str(HOME / ".npm-global/bin/agy"),
            ]
        )
        localappdata = os.environ.get("LOCALAPPDATA", "").strip()
        if localappdata:
            local = Path(localappdata).expanduser()
            candidates.extend(
                [
                    str(local / "Programs/Antigravity/bin/agy"),
                    str(local / "Antigravity/bin/agy"),
                ]
            )
        appdata = os.environ.get("APPDATA", "").strip()
        if appdata:
            candidates.append(str(Path(appdata).expanduser() / "npm/agy"))
    else:
        candidates.extend(
            [
                str(HOME / ".local/bin/agy"),
                "/opt/homebrew/bin/agy",
                "/usr/local/bin/agy",
                str(HOME / ".antigravity/bin/agy"),
                "/Applications/Antigravity.app/Contents/MacOS/agy",
            ]
        )
    return _first_executable(candidates, "agy")


def find_codex() -> str:
    if IS_WINDOWS:
        candidates = [
            str(HOME / ".local/bin/codex"),
            str(HOME / ".npm-global/bin/codex"),
            str(HOME / ".codex/plugins/.plugin-appserver/codex"),
        ]
        appdata = os.environ.get("APPDATA", "").strip()
        if appdata:
            candidates.append(str(Path(appdata).expanduser() / "npm/codex"))
    else:
        candidates = [
            str(HOME / ".local/bin/codex"),
            str(HOME / ".npm-global/bin/codex"),
            "/usr/local/bin/codex",
            "/opt/homebrew/bin/codex",
            "/usr/lib/chatgpt/resources/codex",
            str(HOME / ".codex/plugins/.plugin-appserver/codex"),
            "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
        ]
    return _first_executable(candidates, "codex")


def find_terminal() -> str:
    if IS_WINDOWS:
        return ""
    for candidate in ("gnome-terminal", "kgx", "x-terminal-emulator", "xterm"):
        path = shutil.which(candidate)
        if path:
            return path
    return ""


def _agy_window(bucket: dict) -> tuple[str, int]:
    raw = " ".join(
        str(bucket.get(key, "")) for key in ("window", "id", "name")
    ).lower()
    if "5h" in raw or "five" in raw:
        return "5h", 0
    if "week" in raw:
        return "Weekly", 1
    if "month" in raw:
        return "Monthly", 2
    label = str(bucket.get("name") or bucket.get("id") or "Window")
    label = label.replace(" Limit Remaining", "").strip()
    return label or "Window", 9


def _agy_title(name: str) -> str:
    text = name.strip()
    lower = text.lower()
    if lower.startswith("claude"):
        return "Antigravity · Claude & GPT"
    if lower.startswith("gemini"):
        return "Antigravity · Gemini Models"
    return f"Antigravity · {text}" if text else "Antigravity"


def _agy_accent(name: str) -> str:
    lower = name.lower()
    if lower.startswith("claude"):
        return "#BF5AF2"
    if lower.startswith("gemini"):
        return "#64D2FF"
    return "#5AC8FA"


def _parse_agy_buckets(buckets) -> list[QuotaWindow]:
    windows: list[QuotaWindow] = []
    if not isinstance(buckets, list):
        return windows
    for bucket in buckets:
        if not isinstance(bucket, dict):
            continue
        label, order = _agy_window(bucket)
        remaining = None
        for key in ("remaining_fraction", "remainingFraction"):
            if bucket.get(key) is not None:
                remaining = float(bucket[key]) * 100.0
                break
        if remaining is None:
            for key in (
                "remaining_percent",
                "remainingPercent",
                "remaining",
            ):
                if bucket.get(key) is not None:
                    remaining = float(bucket[key])
                    break
        if remaining is None and bucket.get("used_fraction") is not None:
            remaining = (1.0 - float(bucket["used_fraction"])) * 100.0
        if remaining is None:
            continue
        reset_at = _parse_time(
            bucket.get("reset_time")
            or bucket.get("resetTime")
            or bucket.get("resetsAt")
            or bucket.get("reset_at")
        )
        windows.append(
            QuotaWindow(
                key=str(bucket.get("id") or label),
                label=label,
                remaining=remaining,
                reset_at=reset_at,
                status=str(bucket.get("status") or "ok"),
                detail=str(bucket.get("description") or ""),
                order=order,
            )
        )
    windows.sort(key=lambda window: getattr(window, "order", 9))
    return windows


def _parse_agy_response_text(text: str) -> list[ProviderQuota]:
    grouped: dict[str, dict[str, QuotaWindow]] = {}
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) < 4:
            continue
        group_name, bucket_name, percent_text, reset_text = parts[:4]
        match = re.search(r"(\d+(?:\.\d+)?)", percent_text)
        if not match:
            continue
        remaining = float(match.group(1))
        bucket = {
            "name": bucket_name,
            "reset_time": reset_text,
            "remaining_percent": remaining,
        }
        label, order = _agy_window(bucket)
        window = QuotaWindow(
            key=f"{group_name}:{label}",
            label=label,
            remaining=remaining,
            reset_at=_parse_time(reset_text),
            order=order,
        )
        grouped.setdefault(group_name, {})[label] = window
    result: list[ProviderQuota] = []
    for group_name, buckets in grouped.items():
        windows = sorted(buckets.values(), key=lambda window: getattr(window, "order", 9))
        result.append(
            ProviderQuota(
                provider="antigravity",
                title=_agy_title(group_name),
                windows=windows,
                accent=_agy_accent(group_name),
                icon="applications-science",
            )
        )
    return result


def _set_env_default(env: dict[str, str], key: str, value: str) -> None:
    if IS_WINDOWS:
        upper = key.upper()
        if any(existing.upper() == upper for existing in env):
            return
    else:
        if key in env:
            return
    env[key] = value


def _set_env_path(env: dict[str, str], value: str) -> None:
    if IS_WINDOWS:
        for existing in list(env):
            if existing.upper() == "PATH":
                del env[existing]
    env["PATH"] = value


def _run_cli(
    argv: list[str], timeout: float, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    kwargs: dict = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
        "env": env,
        "stdin": subprocess.DEVNULL,
    }
    if IS_WINDOWS and CREATE_NO_WINDOW:
        kwargs["creationflags"] = CREATE_NO_WINDOW
    return subprocess.run(argv, **kwargs)


def fetch_antigravity(timeout: float = DEFAULT_TIMEOUT) -> list[ProviderQuota]:
    binary = find_agy()
    if not binary:
        return [
            error_group(
                "antigravity",
                "Antigravity",
                "agy CLI not found",
                accent="#64D2FF",
            )
        ]
    env = os.environ.copy()
    _set_env_path(env, augmented_path())
    proxy = preferred_proxy()
    if proxy:
        proxy_keys = (
            ("HTTPS_PROXY", "HTTP_PROXY")
            if IS_WINDOWS
            else ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")
        )
        for key in proxy_keys:
            _set_env_default(env, key, proxy)
        no_proxy_keys = ("NO_PROXY",) if IS_WINDOWS else ("NO_PROXY", "no_proxy")
        for key in no_proxy_keys:
            _set_env_default(env, key, "localhost,127.0.0.1")
    try:
        proc = _run_cli([binary, "usage", "--json"], timeout, env)
    except subprocess.TimeoutExpired:
        return [
            error_group(
                "antigravity",
                "Antigravity",
                f"agy usage timed out after {timeout:g}s",
                accent="#64D2FF",
            )
        ]
    except Exception as exc:
        return [
            error_group(
                "antigravity",
                "Antigravity",
                f"failed to run agy: {exc}",
                accent="#64D2FF",
            )
        ]
    output = proc.stdout or ""
    if proc.returncode != 0:
        detail = (proc.stderr or output).strip()
        detail = (
            redact_sensitive(detail.splitlines()[-1])[:200]
            if detail
            else f"exit code {proc.returncode}"
        )
        return [
            error_group(
                "antigravity",
                "Antigravity",
                detail,
                accent="#64D2FF",
            )
        ]
    try:
        payload = _extract_json(output)
    except Exception as exc:
        return [
            error_group(
                "antigravity",
                "Antigravity",
                f"could not parse agy output: {exc}",
                accent="#64D2FF",
            )
        ]
    status = str(payload.get("status") or "").upper()
    if status and status != "SUCCESS":
        message = str(payload.get("response") or payload.get("error") or status)[:200]
        return [
            error_group(
                "antigravity",
                "Antigravity",
                message,
                accent="#64D2FF",
            )
        ]
    command = payload.get("command") if isinstance(payload.get("command"), dict) else {}
    data = command.get("data") if isinstance(command.get("data"), dict) else {}
    groups = data.get("groups") if isinstance(data.get("groups"), list) else []
    result: list[ProviderQuota] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        name = str(group.get("name") or "Antigravity").strip()
        windows = _parse_agy_buckets(group.get("buckets"))
        if not windows:
            continue
        details = []
        description = str(group.get("description") or "").strip()
        if description:
            details.append(description)
        result.append(
            ProviderQuota(
                provider="antigravity",
                title=_agy_title(name),
                windows=windows,
                details=details,
                accent=_agy_accent(name),
                icon="applications-science",
            )
        )
    if result:
        return result
    response_text = str(payload.get("response") or "")
    if response_text:
        fallback = _parse_agy_response_text(response_text)
        if fallback:
            return fallback
    return [
        error_group(
            "antigravity",
            "Antigravity",
            "agy returned no quota groups",
            accent="#64D2FF",
        )
    ]


def _codex_credentials() -> tuple[str, str]:
    home = Path(os.environ.get("CODEX_HOME") or (HOME / ".codex")).expanduser()
    auth_path = home / "auth.json"
    try:
        data = json.loads(auth_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "", ""
    tokens = data.get("tokens") if isinstance(data.get("tokens"), dict) else {}
    token = tokens.get("access_token") or data.get("OPENAI_API_KEY") or ""
    account = tokens.get("account_id") or data.get("account_id") or ""
    return str(token).strip(), str(account).strip()


def _codex_window(win: dict, label: str) -> QuotaWindow | None:
    used = win.get("used_percent")
    if used is None:
        return None
    reset_at = _parse_time(win.get("reset_at"))
    if reset_at is None and win.get("reset_after_seconds") is not None:
        reset_at = dt.datetime.now(dt.timezone.utc) + dt.timedelta(
            seconds=float(win["reset_after_seconds"])
        )
    remaining = 100.0 - float(used)
    status = "rate-limited" if win.get("limit_reached") else "ok"
    return QuotaWindow(
        key=label,
        label=label,
        remaining=remaining,
        reset_at=reset_at,
        status=status,
    )


def fetch_codex(timeout: float = DEFAULT_TIMEOUT) -> list[ProviderQuota]:
    token, account = _codex_credentials()
    if not token:
        return [
            error_group(
                "codex",
                "Codex",
                "Codex is not signed in — run `codex login`",
                accent="#FF9F0A",
            )
        ]
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    if account:
        headers["ChatGPT-Account-Id"] = account
    try:
        payload = _fetch_json(
            [
                "https://chatgpt.com/backend-api/wham/usage",
                "https://chatgpt.com/backend-api/codex/usage",
            ],
            headers,
            timeout,
            user_agents=("codex_cli_rs/1.0 (ai-agent-quotas)", BROWSER_USER_AGENT),
        )
    except HttpFailure as exc:
        if exc.status in (401, 403):
            message = "Codex login expired or rejected — run `codex login`"
        else:
            message = _http_error_text(exc)
        return [
            error_group(
                "codex",
                "Codex",
                message,
                accent="#FF9F0A",
            )
        ]
    plan = str(payload.get("plan_type") or "").strip()
    title = f"Codex ({plan.title()})" if plan else "Codex"
    rate_limit = payload.get("rate_limit")
    if isinstance(rate_limit, list):
        rate_limit = rate_limit[0] if rate_limit else {}
    if not isinstance(rate_limit, dict):
        rate_limit = {}
    windows: list[QuotaWindow] = []
    for key, label in (("primary_window", "5h"), ("secondary_window", "Weekly")):
        window = rate_limit.get(key)
        if not isinstance(window, dict):
            continue
        parsed = _codex_window(window, label)
        if parsed is not None:
            windows.append(parsed)
    if not windows:
        return [
            error_group(
                "codex",
                title,
                "Codex returned no usage windows",
                accent="#FF9F0A",
            )
        ]
    details = [f"Plan: {plan.title()}" if plan else "Plan: unknown"]
    credits = payload.get("credits")
    if isinstance(credits, dict):
        balance = credits.get("balance")
        if balance not in (None, "", "0", 0) and not credits.get("unlimited"):
            details.append(f"Credits balance: {balance}")
    reset_credits = payload.get("rate_limit_reset_credits")
    if isinstance(reset_credits, dict):
        count = reset_credits.get("available_count")
        if count:
            details.append(f"Rate-limit reset credits: {count}")
    return [
        ProviderQuota(
            provider="codex",
            title=title,
            windows=windows,
            details=details,
            accent="#FF9F0A",
            icon="utilities-terminal",
        )
    ]


def _opencode_state_dirs():
    dirs: list[Path] = []
    data_home = os.environ.get("XDG_DATA_HOME", "").strip()
    if data_home:
        dirs.append(Path(data_home).expanduser() / "opencode")
    if IS_WINDOWS:
        for env_name in ("APPDATA", "LOCALAPPDATA"):
            base = os.environ.get(env_name, "").strip()
            if base:
                dirs.append(Path(base).expanduser() / "opencode")
    dirs.extend(
        [
            HOME / ".local/share/opencode",
            HOME / ".config/opencode",
            HOME / ".opencode",
            HOME / "Library/Application Support/opencode",
        ]
    )
    seen: set[str] = set()
    for path in dirs:
        key = str(path)
        if key not in seen:
            seen.add(key)
            yield path


def _opencode_auth_paths():
    for directory in _opencode_state_dirs():
        yield directory / "auth.json"


def _key_from_entry(entry) -> str:
    if isinstance(entry, str):
        text = entry.strip()
        if text.startswith("oc_") or text.startswith("sk-"):
            return text
        return ""
    if not isinstance(entry, dict):
        return ""
    for key in ("key", "apiKey", "api_key", "token", "access_token"):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _is_active_credential(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == 1
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true")
    return False


def _key_from_db_value(value) -> str:
    if isinstance(value, bytes):
        text = value.decode("utf-8", "replace")
    else:
        text = str(value)
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    key = _key_from_entry(parsed)
    if key:
        return key
    match = re.search(r"oc_sk_[A-Za-z0-9_\-]+", text)
    if match:
        return match.group(0)
    return ""


_OPENCODE_DB_INTEGRATIONS = ("opencode", "opencode-go")
_OPENCODE_DB_LABELS = ("opencode-go", "opencode go", "opencode_go")


def _key_from_opencode_db() -> str:
    for directory in _opencode_state_dirs():
        path = directory / "opencode.db"
        if not path.is_file():
            continue
        connection = None
        try:
            connection = sqlite3.connect(
                f"{path.as_uri()}?mode=ro", uri=True, timeout=2
            )
            columns = [
                row[1] for row in connection.execute("pragma table_info(credential)")
            ]
            if "value" not in columns:
                continue
            fields = ["value"]
            for name in ("integration_id", "active", "label"):
                if name in columns:
                    fields.append(name)
            selected = ", ".join(fields)
            for row in connection.execute(f"select {selected} from credential"):
                record = dict(zip(fields, row))
                if "active" in record and not _is_active_credential(record["active"]):
                    continue
                if "integration_id" in record:
                    integration = str(record["integration_id"] or "").strip().lower()
                    if integration not in _OPENCODE_DB_INTEGRATIONS:
                        continue
                else:
                    label = str(record.get("label") or "").strip().lower()
                    if label not in _OPENCODE_DB_LABELS:
                        continue
                key = _key_from_db_value(record["value"])
                if key:
                    return key
        except Exception:
            continue
        finally:
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass
    return ""


def opencode_key() -> str:
    config = load_config()
    explicit = config.get("opencode_go_key") or os.environ.get("OPENCODE_GO_API_KEY")
    if explicit:
        return str(explicit).strip()
    for path in _opencode_auth_paths():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        for name in ("opencode-go", "opencode-go-api", "opencode_go"):
            key = _key_from_entry(data.get(name))
            if key:
                return key
    return _key_from_opencode_db()


def fetch_opencode(timeout: float = DEFAULT_TIMEOUT) -> list[ProviderQuota]:
    key = opencode_key()
    if not key:
        return [
            error_group(
                "opencode",
                "OpenCode Go",
                "OpenCode Go API key not found — run `opencode auth login`",
                accent="#30D158",
            )
        ]
    headers = {
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
    }
    try:
        payload = _fetch_json(
            [
                "https://opencode.ai/inference/go/v1/usage",
                "https://opencode.ai/zen/go/v1/usage",
            ],
            headers,
            timeout,
            user_agents=("opencode/1.0", BROWSER_USER_AGENT),
        )
    except HttpFailure as exc:
        if exc.status == 401:
            message = "OpenCode Go key rejected"
        elif exc.status == 403:
            message = "OpenCode Go key has no Go subscription, or the request was blocked"
        else:
            message = _http_error_text(exc)
        return [
            error_group(
                "opencode",
                "OpenCode Go",
                message,
                accent="#30D158",
            )
        ]
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        usage = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    windows: list[QuotaWindow] = []
    for key_name, label in (("rolling", "5h"), ("weekly", "Weekly"), ("monthly", "Monthly")):
        window = usage.get(key_name)
        if not isinstance(window, dict):
            continue
        percent = window.get("percent")
        if percent is None:
            continue
        windows.append(
            QuotaWindow(
                key=key_name,
                label=label,
                remaining=100.0 - float(percent),
                reset_at=_parse_time(window.get("resetsAt") or window.get("resets_at")),
                status=str(window.get("status") or "ok"),
            )
        )
    if not windows:
        return [
            error_group(
                "opencode",
                "OpenCode Go",
                "OpenCode Go returned no usage windows",
                accent="#30D158",
            )
        ]
    return [
        ProviderQuota(
            provider="opencode",
            title="OpenCode Go",
            windows=windows,
            accent="#30D158",
            icon="applications-development",
        )
    ]


def collect_all(timeout: float | None = None) -> list[ProviderQuota]:
    if timeout is None:
        try:
            timeout = float(load_config().get("timeout", DEFAULT_TIMEOUT))
        except (TypeError, ValueError):
            timeout = DEFAULT_TIMEOUT
    fetchers = (fetch_antigravity, fetch_codex, fetch_opencode)
    groups: list[ProviderQuota] = []
    with ThreadPoolExecutor(max_workers=len(fetchers)) as executor:
        futures = {executor.submit(fetcher, timeout): fetcher for fetcher in fetchers}
        for future in as_completed(futures):
            fetcher = futures[future]
            try:
                result = future.result()
            except Exception as exc:
                provider = fetcher.__name__.removeprefix("fetch_")
                result = [
                    error_group(
                        provider,
                        provider.title(),
                        str(exc),
                    )
                ]
            groups.extend(result)
    order = {"antigravity": 0, "codex": 1, "opencode": 2}
    groups.sort(key=lambda group: order.get(group.provider.split(":")[0], 9))
    return groups


def worst_remaining(groups: list[ProviderQuota]) -> float | None:
    values = [
        window.remaining
        for group in groups
        if not group.error
        for window in group.windows
    ]
    return min(values) if values else None


def any_errors(groups: list[ProviderQuota]) -> bool:
    return any(group.error for group in groups)


def summary_text(groups: list[ProviderQuota]) -> str:
    parts = []
    for group in groups:
        if group.error:
            parts.append(f"{group.title}: error")
            continue
        lowest = group.lowest_remaining()
        if lowest is not None:
            parts.append(f"{group.title}: {display_percent(lowest)}%")
    if not parts:
        return "AI Agent Quotas"
    return "AI Agent Quotas — " + " · ".join(parts)


def render_plain(groups: list[ProviderQuota]) -> str:
    now = dt.datetime.now(dt.timezone.utc)
    lines = ["AI Agent Quotas (Remaining %)", "─" * 34]
    for group in groups:
        lines.append(group.title)
        if group.error:
            lines.append(f"  ⚠ {redact_sensitive(group.error)}")
        else:
            for window in group.windows:
                lines.append("  " + window.row_text(now))
        lines.append("")
    lines.append(f"Updated: {dt.datetime.now().strftime('%H:%M:%S')}")
    return "\n".join(lines)


def to_json(groups: list[ProviderQuota]) -> dict:
    now = dt.datetime.now().astimezone()
    return {
        "updated": now.isoformat(timespec="seconds"),
        "groups": [
            {
                "provider": group.provider,
                "title": group.title,
                "error": redact_sensitive(group.error),
                "accent": group.accent,
                "details": [redact_sensitive(item) for item in group.details],
                "windows": [
                    {
                        "key": window.key,
                        "label": window.label,
                        "remaining": round(window.remaining, 3),
                        "reset_at": window.reset_at.isoformat()
                        if window.reset_at
                        else None,
                        "status": window.status,
                    }
                    for window in group.windows
                ],
            }
            for group in groups
        ],
    }

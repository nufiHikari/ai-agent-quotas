# AI Agent Quotas

Remaining-quota reports for Antigravity, Codex and OpenCode Go.

## Ubuntu

The GTK top-bar indicator is unchanged:

```bash
./install.sh
python3 ai-quotas-tray.py --dump
python3 ai-quotas-tray.py --json
```

## Windows 10 taskbar (x64)

The **AI Quotas** toolbar shows the lowest remaining percentage across providers.
Click it for reset times, per-provider details and manual refresh. The Python
host watches Delta and Zed by default. It keeps refreshing while either editor
is running and hides the quotas 1.5 seconds after both exit.

See the [Windows overview](windows/README.md) and [build, installation and
removal guide](windows/DEPLOY.md). Building does not register the toolbar.

## Windows command line

The one-shot collector needs only the Python standard library and works
without installing the toolbar. The commands below use
the Python 3.13 install at `%LOCALAPPDATA%\Programs\Python\Python313`; substitute
your interpreter if it lives elsewhere:

```bat
%LOCALAPPDATA%\Programs\Python\Python313\python.exe ai-quotas-cli.py
%LOCALAPPDATA%\Programs\Python\Python313\python.exe ai-quotas-cli.py --json
%LOCALAPPDATA%\Programs\Python\Python313\python.exe ai-quotas-cli.py --dump --timeout 15
```

`ai-quotas.cmd` is a small launcher that uses that Python when present and
falls back to `py -3`:

```bat
ai-quotas.cmd --json
```

Windows adaptations in `ai_quotas.py`:

- PATH augmentation uses `;`, `%APPDATA%\npm`, `%LOCALAPPDATA%\Programs\Antigravity\bin`,
  `%LOCALAPPDATA%\Microsoft\WindowsApps` and the user tool directories (`.local\bin`,
  `.opencode\bin`, `.npm-global\bin`, `.bun\bin`, `.antigravity\bin`).
- `agy` and `codex` lookup checks `AGY_BIN`, those directories, `%APPDATA%\npm` and
  `PATH`, resolving `PATHEXT` (`.exe`, `.cmd`, `.bat`, `.com`).
- Subprocesses run UTF-8 with replacement decoding and `CREATE_NO_WINDOW`, so no
  console window flashes and non-ASCII output does not break JSON parsing.
- Redirected CLI output is reconfigured to UTF-8 so bars/emoji print on non-UTF-8
  Windows code pages.
- OpenCode auth/DB lookup and the config path use the Windows profile directories:
  `%APPDATA%\opencode`, `%LOCALAPPDATA%\opencode` and `%APPDATA%\ai-agent-quotas`.

### Config

- All platforms: `AI_AGENT_QUOTAS_CONFIG` overrides the config file location.
- Ubuntu: `~/.config/ai-agent-quotas.json` (unchanged).
- Windows: `%APPDATA%\ai-agent-quotas\config.json` (primary), then
  `%APPDATA%\ai-agent-quotas.json`, then `%USERPROFILE%\.config\ai-agent-quotas.json`.
- Supported keys: `timeout`, `proxy`, `opencode_go_key`, `refresh_seconds` (tray).

### Sensitive output

Review reports before sharing them, especially error messages from providers.
Error messages are passed through `ai_quotas.redact_sensitive()`: `Bearer ...`,
`sk-...`, `oc_...`, JWT-like strings and `token`/`api_key`/`password`-style
assignments are masked as `[redacted]`. The CLI catches unexpected exceptions and
prints a single redacted line instead of a traceback.

### Tests (offline)

```bash
%LOCALAPPDATA%\Programs\Python\Python313\python.exe -m unittest discover -s tests -v
```

On Ubuntu use `python3 -m unittest discover -s tests -v`. Tests use temporary
files and mocks only: no network access, no real credentials and no system
changes.

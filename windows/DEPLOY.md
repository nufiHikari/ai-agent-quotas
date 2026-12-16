# Windows 构建、部署与卸载说明

本文供实际启用时手动执行。仓库内的脚本不会自动运行，构建脚本不会修改系统。下例以仓库位于 `D:\src\ai-agent-quotas`、Python 3.13 位于 `%LOCALAPPDATA%\Programs\Python\Python313` 为例，按实际路径替换。

## 1. 构建与离线验证

前置：Windows 10 x64、MSVC Build Tools 2022（MSVC v143 x64 + Windows 10 SDK 19041）、Python 3.13 x64。

```powershell
cd D:\src\ai-agent-quotas
powershell -NoProfile -ExecutionPolicy Bypass -File windows\build.ps1
```

默认输出到 `windows\build\`：

- `AiQuotasDeskBand.dll`（x64 Native COM DLL）
- `DeskBandTests.exe`

脚本会依次执行 MSVC 编译、C++ 离线测试、COM 加载/QueryInterface 冒烟测试和 Python 离线测试；任何一步失败都会以非零退出。脚本不会注册 COM、写入注册表、复制文件到系统目录、启动后台或重启 Explorer。

可选参数：

```powershell
# 输出到临时目录（不把二进制留在仓库）
powershell -NoProfile -ExecutionPolicy Bypass -File windows\build.ps1 -OutputDir $env:TEMP\ai-quota-build

# 显式指定 Python
powershell -NoProfile -ExecutionPolicy Bypass -File windows\build.ps1 -Python C:\Python313\python.exe
```

单独跑 Python 离线测试（推荐加 `PYTHONDONTWRITEBYTECODE=1`）：

```powershell
$env:PYTHONDONTWRITEBYTECODE = '1'
& "$env:LOCALAPPDATA\Programs\Python\Python313\python.exe" -m unittest discover -s windows\tests -p "test_*.py" -v
```

## 2. 部署前准备

### 2.1 目录选择（权限分离）

DLL 会被 Explorer 加载，并且注册项写在 HKLM 下，因此 **DLL 必须安装在管理员保护的目录**，例如 `%ProgramFiles%\AI Agent Quotas\`。不要把 HKLM 注册的 DLL 放到普通用户可写的 `%LOCALAPPDATA%`、临时目录或用户仓库目录，否则同用户或其他进程可替换 DLL 并被 Explorer 以高权限环境加载。Python 后台以当前用户身份运行，可以继续放在用户目录或仓库中，无需管理员权限。

```text
C:\Program Files\AI Agent Quotas\              # 管理员安装，普通用户不可写
  AiQuotasDeskBand.dll
  scripts\
    register.ps1
    unregister.ps1
    status.ps1

%LOCALAPPDATA%\Programs\ai-agent-quotas\     # 用户后台（可选；也可直接用仓库目录）
  ai_quotas.py
  windows\
    host\
      ai_quotas_win.py
      quota_snapshot.py
      win_runtime.py
```

`ai_quotas_win.py` 通过 `Path(__file__).resolve().parents[2]` 找到根目录的 `ai_quotas.py`，因此用户后台目录必须保留同样的相对层级（`<root>\windows\host\ai_quotas_win.py` 与 `<root>\ai_quotas.py`）。也可以直接把仓库本身作为后台稳定目录，只把 DLL 与管理脚本安装到 `%ProgramFiles%\AI Agent Quotas\`。

### 2.2 配置（可选）

复用根目录 `ai_quotas.py` 的配置：`%APPDATA%\ai-agent-quotas\config.json`（或 `%APPDATA%\ai-agent-quotas.json`、`%USERPROFILE%\.config\ai-agent-quotas.json`，优先级见根 README）。

- `refresh_seconds`：自动刷新间隔，默认 300，合法范围 60–86400。
- `timeout`：单次采集超时（秒），由 `ai_quotas.collect_all()` 使用。
- `proxy`：由 `ai_quotas` 用于访问上游；本项目不额外读取或输出它。

后台采集沿用 `ai_quotas.py` 原有的本机登录/凭据发现逻辑，不需要把 token 写入本项目或聊天。日志与快照都只包含安全展示字段和脱敏后的错误。

## 3. 启动 Python 后台

后台必须由当前用户的桌面会话运行（`Local\` 命名事件/互斥量与 Explorer 同会话）。建议用 `pythonw.exe` 启动以避免控制台窗口。

默认监视 `delta-app.exe` 和 `zed.exe`：任一进程运行即保持显示，全部退出后防抖 1.5 秒隐藏。`--process <IMAGE>`（可重复）会**覆盖**默认列表，只监视显式给定的进程；`--no-watch` 禁用进程监视、始终显示并按间隔刷新。

### 首次手动验证（前台）

```powershell
& "$env:LOCALAPPDATA\Programs\Python\Python313\python.exe" `
  D:\src\ai-agent-quotas\windows\host\ai_quotas_win.py host --console
```

- `host` 默认单实例；若已有实例运行，会记录日志并以 0 退出。
- 默认监视 `delta-app.exe` 与 `zed.exe`；可用 `--process custom.exe`（可重复）覆盖列表，或用 `--no-watch` 始终显示。
- 按 `Ctrl+C` 退出会写 `visible=false` 并关闭进程。
- 不要同时启动多个 host；互斥量保证只保留一个。

### 登录后自动运行

在文件资源管理器地址栏打开 `shell:startup`，为 `pythonw.exe` 创建快捷方式：

- 目标：`"%LOCALAPPDATA%\Programs\Python\Python313\pythonw.exe" "D:\src\ai-agent-quotas\windows\host\ai_quotas_win.py" host`
- 起始位置：`D:\src\ai-agent-quotas`
- 可选项：默认已监视 `delta-app.exe` 和 `zed.exe`；`--process <IMAGE>`（可重复）显式覆盖监视列表；`--no-watch` 不监视进程而始终显示；`--interval 300` 覆盖自动刷新秒数。

也可在“任务计划程序”创建“登录时”任务（当前用户、无需管理员）运行同一命令。

### 后台命令

```powershell
$py = "$env:LOCALAPPDATA\Programs\Python\Python313\python.exe"
$host = "D:\src\ai-agent-quotas\windows\host\ai_quotas_win.py"

& $py $host status                  # 只读：host 是否运行、快照概要；不采集
& $py $host refresh                 # 请求运行中的 host 立即刷新
& $py $host stop                    # 请求运行中的 host 正常退出（写 visible=false）
```

数据文件（默认）：

```text
%LOCALAPPDATA%\ai-agent-quotas\taskbar-snapshot.json   # DeskBand 读取的唯一数据文件
%LOCALAPPDATA%\ai-agent-quotas\host.log                # 脱敏日志，>256 KiB 轮转一次为 host.log.1
```

开发/测试可用 `--data-dir <目录>` 或环境变量 `AI_AGENT_QUOTAS_WIN_DIR`；正常部署请使用默认目录，并让 Explorer 与 host 环境一致（Explorer 的环境变量在启动时继承，不建议依赖该变量）。

## 4. 注册并启用 DeskBand

> 以下步骤会写 HKLM 64 位注册表，需要管理员权限，并且只在手动确认后执行。

1. 以管理员身份打开 64 位 PowerShell，把构建出的 DLL 和注册/卸载/状态脚本安装到管理员保护目录（`%ProgramFiles%\AI Agent Quotas\`）。从仓库根执行：

   ```powershell
   $target = Join-Path $env:ProgramFiles 'AI Agent Quotas'
   New-Item -ItemType Directory -Path (Join-Path $target 'scripts') -Force | Out-Null
   Copy-Item .\windows\build\AiQuotasDeskBand.dll $target -Force
   Copy-Item -Path .\windows\scripts\register.ps1, .\windows\scripts\unregister.ps1, .\windows\scripts\status.ps1 `
             -Destination (Join-Path $target 'scripts') -Force
   ```

   `%ProgramFiles%` 继承系统 ACL（普通用户只读/执行、写入需管理员），不要改放到 `%LOCALAPPDATA%` 或其他用户可写路径。
2. 仍在管理员 64 位 PowerShell 中，从受保护目录运行注册脚本：

   ```powershell
   $target = Join-Path $env:ProgramFiles 'AI Agent Quotas'
   powershell -NoProfile -ExecutionPolicy Bypass -File `
     "$target\scripts\register.ps1" `
     -DllPath "$target\AiQuotasDeskBand.dll"
   ```

   注册项只包括本组件 CLSID `{6F2B8C1E-4A7D-4E93-9C5B-1D8E7A3F2B64}`、CATID_DeskBand、Toolbar 列表值和 Approved 值；不复制文件，不重启 Explorer，不动其他工具栏（包括旧 WinSwiftBar 的 CLSID）。
3. 手动重启 Explorer（任务管理器 → Windows 资源管理器 → 重新启动）或注销重新登录，让工具栏列表刷新。
4. 右键任务栏空白处 → “工具栏 / Toolbars” → 勾选 **AI Quotas**。
5. 启动 Delta 或 Zed（默认监视 `delta-app.exe`、`zed.exe`）。host 检测到任一被监视进程后写入 `visible=true`，任务栏出现 `AI …` 并在首次采集完成后更新为 `AI NN%`。

## 5. 运行行为与人工验收

### 验收清单

- [ ] 未启动 Delta 和 Zed 时任务栏不显示本条目或条目折叠不可见；`host.log` 中没有采集日志。
- [ ] 启动 Delta 或 Zed（可有多个同名进程或两者同时运行）：1–2 秒内出现 `AI …`，网络采集完成后变为 `AI NN%`。
- [ ] 剩余额度 ≥25% 显示绿色圆点；10%–24% 黄色；<10% 红色；任一 provider 错误时至少黄色。
- [ ] 左键/右键点击条目打开详情弹窗；显示各 provider 标题、窗口百分比、重置时间、错误、更新时间；不抢焦点以外的异常行为，无额外任务栏按钮。
- [ ] 点击 `Refresh now`（或 Enter/Space）：按钮变为 `Refreshing…`，随后更新时间/数据变化；后台未运行时显示 `Background host is not running.`。
- [ ] host 停止后点击刷新不应启动任何进程，也不应导致 Explorer 崩溃。
- [ ] 等待超过一个自动刷新周期（默认 5 分钟，可临时用 `--interval 60` 验证）：`updated_text` 更新；`host.log` 记录刷新结果。
- [ ] 仅关闭一个 Delta/Zed 进程（或关闭其中一个但另一个仍在运行）：显示保持；全部被监视进程退出后约 1.5–2 秒隐藏；在 1.5 秒内重新启动任一被监视进程不闪烁。
- [ ] 使用 `--process <IMAGE>` 时只按显式给定的进程联动（不再默认监视 Delta/Zed）；使用 `--no-watch` 时无需启动 Delta/Zed 也保持显示。
- [ ] 退出/强杀 host：正常 `stop` 会隐藏；强杀时冻结快照，超过 `stale_after_seconds` 后标签加 ` !`、圆点变黄。
- [ ] 重启 Explorer：任务栏条目重新加载后按快照自动恢复；后台无需重启。
- [ ] 断开网络后刷新失败：保留旧数据和 `AI NN% !`，弹窗显示 `Refresh failed: ...`（已脱敏），不泄露 token。
- [ ] 任务栏浅色/深色主题、不同 DPI/多显示器下文字可读；隐藏后任务栏空间确实释放（见已知边界）。
- [ ] 执行卸载后任务栏工具栏列表不再出现 AI Quotas，注册表无本组件残留。

### 已知运行边界（需实测确认）

- 任务栏条目宽度变化依赖 Explorer 的 ReBar 接受 `RB_SETBANDINFOW` 重排请求；如果某个 Explorer 版本不立即应用，`visible=false` 后可能要到下次任务栏布局才收缩，需在目标机器上确认。
- 弹窗位置按条目所在显示器的 `rcWork` 计算并尽量放在任务栏上方/下方；多显示器、自动隐藏任务栏、垂直任务栏位置需实测微调。
- 旧 WinSwiftBar 若仍在任务栏启用，会与本组件并列显示且互不影响；本组件不读取或调用它的 DLL。
- Windows 11 不支持 DeskBand，本项目仅在 Windows 10（目标 build 19041+ x64）有效。

## 6. 升级、停用与卸载

### 仅停用显示（保留注册）

- 右键任务栏 → 工具栏 → 取消勾选 **AI Quotas**；或在 host 运行时执行 `host stop`（写 `visible=false`）。

### 升级 DLL

Explorer 会加载并锁定 DLL；替换前先：

1. 右键任务栏取消勾选 AI Quotas；
2. 关闭/重启 Explorer 或注销（释放 DLL 文件锁）；
3. 以管理员身份覆盖 `%ProgramFiles%\AI Agent Quotas\AiQuotasDeskBand.dll`（同时更新 `scripts\` 下的脚本；建议先复制到新路径再重新注册）；
4. 重新勾选工具栏。

### 完整卸载（回滚）

1. 取消勾选任务栏工具栏 **AI Quotas**。
2. 停止后台：`python ai_quotas_win.py stop`；若无法停止，结束对应 `pythonw.exe` 的 `ai_quotas_win.py host` 进程。
3. 删除 `shell:startup` 中创建的快捷方式或计划任务。
4. 以管理员身份运行受保护目录中的卸载脚本：

   ```powershell
   $target = Join-Path $env:ProgramFiles 'AI Agent Quotas'
   powershell -NoProfile -ExecutionPolicy Bypass -File `
     "$target\scripts\unregister.ps1"
   ```

   该脚本仅删除本组件 CLSID 及其 Toolbar/Approved 值，不删除旧 WinSwiftBar 等其他组件的注册项。
5. 重启 Explorer 或注销重新登录。
6. 以管理员身份删除 `%ProgramFiles%\AI Agent Quotas\`；按需删除用户后台目录（如果曾复制到 `%LOCALAPPDATA%\Programs\ai-agent-quotas\`）及 `%LOCALAPPDATA%\ai-agent-quotas\`（快照与日志）。不会修改 `%APPDATA%\ai-agent-quotas\config.json` 中的用户配置。

## 7. 故障排查

| 现象 | 检查 |
|---|---|
| 工具栏列表没有 AI Quotas | 运行 `%ProgramFiles%\AI Agent Quotas\scripts\status.ps1`（或仓库 `windows\scripts\status.ps1`）查看注册项是否齐全；确认注册指向 `%ProgramFiles%` 下的 DLL；是否已手动重启 Explorer；DLL 是否为 x64；是否被安全软件拦截 |
| 有 AI Quotas 但一直不可见 | 是否启动 Delta 或 Zed（或检查启动快捷方式是否用了 `--process` / `--no-watch`）；`host status` 的 Host/Visible/Snapshot；`%LOCALAPPDATA%\ai-agent-quotas\host.log`；`host.log` 是否提示另一个 host 已运行 |
| 显示 `AI …` 不更新 | 后台首次采集仍在进行或全部 provider 失败；查看快照 `notice`/`host.log`；`host refresh` 手动触发 |
| 标签带 ` !` | 刷新失败或超过 `stale_after_seconds` 未成功更新；见 `notice` 和日志 |
| 点击 Refresh 显示 host 不在线 | `python ai_quotas_win.py status`；确认从 `shell:startup` 启动的是同一用户会话的 `pythonw.exe`；检查启动快捷方式路径 |
| `host` 立即退出 | 读取日志中 `another AI Agent Quotas host is already running`（单实例正常退出）或互斥量/事件创建错误 |
| 注册脚本拒绝 DLL | 只接受有效的 x64 PE；确认使用 `build.ps1` 的 Release 输出且未被截断 |
| 需要彻底回滚 | 按“完整卸载”步骤依次停 host、注销、删除启动项、删除数据目录 |

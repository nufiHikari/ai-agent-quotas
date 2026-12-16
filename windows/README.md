# AI Agent Quotas — Windows 任务栏版本

在 Windows 10 原生任务栏工具栏（DeskBand）中显示 AI 服务最低剩余额度，点击展开详情/刷新，并由独立 Python 后台复用仓库根目录的 `ai_quotas.py` 采集数据、监听 Delta / Zed 进程联动显隐。

Explorer 进程内只运行原生 C++ DLL：不执行 Python、不联网、不读取凭据、不启动进程。后台是唯一执行采集/网络请求的进程，并且只把经过脱敏和限长处理的“展示数据”原子写入本地快照文件。

本目录独立于旧的 WinSwiftBar 模拟 DLL：使用自己的 CLSID `{6F2B8C1E-4A7D-4E93-9C5B-1D8E7A3F2B64}`，不引用、不覆盖、不修改旧组件及其注册项。

## 架构

```mermaid
flowchart LR
    A["Delta / Zed 进程：delta-app.exe、zed.exe"] -->|"Toolhelp 轮询 (0.5s, 全部 PID)"| B["Python host\nwindows/host/ai_quotas_win.py"]
    C["ai_quotas.collect_all()"] --> B
    B -->|"原子写入\n%LOCALAPPDATA%\\ai-agent-quotas\\taskbar-snapshot.json"| D["C++ DeskBand DLL\n(Explorer 进程)"]
    D -->|"OpenEvent/SetEvent\nLocal\\AiAgentQuotas.RefreshEvent"| B
    D --> E["任务栏 AI 45% + 阈值颜色圆点"]
    D --> F["原生弹出详情 / Refresh now"]
```

- 后台单实例：`Local\AiAgentQuotas.HostMutex`；停止/刷新/状态事件均为会话内命名对象。
- 后台线程：主循环负责 Delta/Zed（或 `--process` 指定进程）检测、1.5 秒退出防抖、自动刷新调度；单个工作线程串行执行 `ai_quotas.collect_all()`，避免并发采集。
- DeskBand 每 500 ms 检查快照文件属性，仅在文件变化或过期状态变化时重读（≤64 KiB）并重绘；不会在 UI 线程做网络或进程调用。
- 刷新按钮只对命名事件调用 `SetEvent`，不会启动 Python 或任何进程。

## 功能与规则

| 项目 | 行为 |
|---|---|
| 最低 AI 百分比 | 在展示列表截断前，对全部无错误 provider/窗口计算最小值（`lowest_percent`），任务栏显示 `AI 45%` 形式；详情列表最多保留 5 组 × 4 窗口，不影响最低值/错误标记 |
| 阈值 | `<10%` 红色（Critical）；`10%–24%` 黄色（Warning）；`≥25%` 绿色（Normal）；任一 provider 出错或数据过期时，不低于 Warning；无数据灰色 + `AI …` |
| 点击详情 | 左键或右键点击任务栏条目，打开原生弹出窗口，显示各 provider 标题、窗口百分比、重置时间、错误、更新时间和刷新按钮 |
| 手动刷新 | 弹窗内 `Refresh now` / Enter / Space 触发后台立即刷新；等待期间显示 `Refreshing…`，后台不在线时显示 `Background host is not running.` |
| 自动刷新 | 后台默认每 300 秒刷新（`refresh_seconds`，范围 60–86400 秒）；Delta 或 Zed 启动立即刷新；从睡眠恢复后立即重查并刷新 |
| Delta / Zed 多进程联动 | 默认同时监视 `delta-app.exe` 和 `zed.exe` 的所有 PID（可用 `--process <IMAGE>` 显式覆盖默认列表，`--no-watch` 禁用监视）：任一进程存活即显示（包括两者同时运行或各自多开）；仅一个或一部分退出不隐藏；全部退出后 1.5 秒内若任一重新出现则取消隐藏；超时后写入 `visible=false` 并隐藏 |
| 无被监视进程时 | 默认监视模式下不调用 `ai_quotas.collect_all()`（零数据请求），后台保持轻量轮询；`--no-watch` 则始终显示并按间隔刷新 |
| 异常/过期 | 刷新失败保留上次有效快照，`stale=true`，标签加 ` !`，弹窗提示失败并显示旧数据；文件损坏/缺失时保留上次有效内容并标记过期；文件本身超过 10 秒未更新也会按 `stale_after_seconds` 判过期 |
| Explorer 重启 | 后台快照仍在，Explorer 重新加载 DLL 后立即按快照恢复显示 |
| 安全数据 | 快照仅含允许字段；后台对标题、错误、详情、标签、重置时间等脱敏、去控制字符/双向控制符、截断；C++ 解析器再次做长度/字符/脱敏防御并使用 `DT_NOPREFIX` 绘制，不执行任何文本/URL |

## 文件结构

```text
windows/
├── deskband/src/
│   ├── AiQuotasDeskBand.cpp   # COM DeskBand、绘制、弹窗、命名事件刷新请求
│   ├── AiQuotasDeskBand.def   # 仅导出 DllCanUnloadNow / DllGetClassObject
│   ├── snapshot.h/.cpp        # 有界 JSON 解析、UTF-8/限制/防御性脱敏
│   └── presentation.h/.cpp    # 最低百分比、10/25 阈值、过期与标签规则
├── host/
│   ├── ai_quotas_win.py       # 单实例 host、Delta/Zed 轮询、防抖、自动刷新、CLI
│   ├── quota_snapshot.py      # 快照白名单构建、脱敏限长、原子写入
│   └── win_runtime.py         # ctypes Win32 互斥量/事件/Toolhelp 进程枚举
├── tests/
│   ├── DeskBandTests.cpp      # C++ 离线测试（185 项断言）+ COM 加载/导出测试（41 项）
│   └── test_windows_host.py   # Python 离线测试（34 项）
├── scripts/
│   ├── register.ps1           # 可选：管理员注册本组件（不自动执行）
│   ├── unregister.ps1         # 可选：仅移除本组件注册项
│   └── status.ps1             # 只读状态检查
├── build.ps1                  # MSVC x64 构建 + C++/Python 离线测试
├── DEPLOY.md                  # 详细构建、部署、卸载与验收说明
└── README.md
```

## 快照契约（version 1）

路径：`%LOCALAPPDATA%\ai-agent-quotas\taskbar-snapshot.json`（可用环境变量 `AI_AGENT_QUOTAS_WIN_DIR` 覆盖整个数据目录，测试和开发用；正常部署不要依赖 Explorer 继承该变量）。

```json
{
  "version": 1,
  "visible": true,
  "updated_ms": 1700000000000,
  "updated_text": "10:35:21",
  "attempt_ms": 1700000000000,
  "stale": false,
  "stale_after_seconds": 660,
  "lowest_percent": 45,
  "has_errors": false,
  "notice": "",
  "groups": [
    {
      "title": "Codex (Pro)",
      "error": "",
      "details": ["Plan: Pro"],
      "windows": [
        {"label": "5h", "percent": 45, "reset": "2h 10m · 12:30"}
      ]
    }
  ]
}
```

- 上限：文件 ≤64 KiB；组 ≤5；每组窗口 ≤4、详情 ≤2；标题 64、错误 160、通知 160、标签 24、重置文本 64、详情 80、更新时间 32（UTF-16 单元/码点上限由两端一致约束）。
- 不包含：provider 内部 ID、URL、原始响应体、token/API key、文件路径、命令或可执行内容。
- 字段：`lowest_percent`（null 表示无有效窗口）与 `has_errors` 在详情列表截断前按全部服务计算，DeskBand 优先使用它们决定最低值和预警阈值；`updated_ms` 为最后一次成功刷新的 Unix 毫秒；`attempt_ms` 为最后一次刷新尝试（成功或失败）的 Unix 毫秒，供弹窗判断手动刷新是否完成；`visible=false` 时任务栏条目折叠隐藏。C++ 解析器对缺少 summary 字段的旧输入会回退到从 `groups` 推导，但后台始终同时写入两者。
- 原子写入：先写同目录临时文件再 `os.replace`；Windows 上读者短暂占用导致替换失败时重试 20 次，避免丢失刷新结果。

## 构建与离线测试

要求：Windows 10 x64、MSVC Build Tools 2022（x64 C++ 工具链）、Windows 10 SDK 19041、Python 3.13 x64。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File windows\build.ps1
```

脚本只编译并运行离线测试，不注册、不安装、不启动后台、不重启 Explorer。产物位于 `windows\build`（已 `.gitignore`，不提交二进制）。可用 `-OutputDir <目录>` 输出到别处。

测试不访问网络、不读取真实凭据、不读写系统注册表（仅测试临时目录、将构建出的 DLL 加载进测试进程做 COM QI/卸载计数测试，以及唯一命名的 Win32 同步对象）：

- C++：`DeskBandTests.exe` — 快照解析、字段上限、控制字符/双向控制符/防御性脱敏、畸形 JSON 拒绝、10/25/正常阈值、截断前 summary 覆盖、跨组最小值与错误组忽略、隐藏/显式过期/时间过期/强制过期、输出保留。
- COM 加载测试：`DeskBandTests.exe --com AiQuotasDeskBand.dll` — 验证 `DllGetClassObject`/`DllCanUnloadNow` 导出、未知 CLSID、`IClassFactory::CreateInstance`、`IDeskBand2`/`IDeskBand`/`IDockingWindow`/`IOleWindow`/`IObjectWithSite`/`IPersistStream`/`IPersist` 的 QueryInterface 矩阵、`GetBandInfo` 默认隐藏尺寸/标题、无 site 时 `GetWindow`/`GetSite` 行为，以及对象/工厂释放后的卸载计数。
- Python：`windows/tests/test_windows_host.py` — 快照白名单/脱敏/限长/数值边界、截断前最低值与错误标记、原子写入与 Windows 替换重试、数据目录解析、默认 Delta/Zed 多 PID 匹配与 `--process` 覆盖、混合多进程任一存活与最后退出 1.5 秒防抖/快速重启取消、`--no-watch`、无被监视进程时零采集、失败保留旧数据并标记过期、自动/手动刷新、单实例互斥量、自动复位事件、状态格式化与 CLI 参数。

单独运行 Python 测试：

```powershell
$env:PYTHONDONTWRITEBYTECODE = '1'
%LOCALAPPDATA%\Programs\Python\Python313\python.exe -m unittest discover -s windows\tests -p "test_*.py" -v
```

## 已知边界与未验证项

- 部署时 DLL 及其注册/卸载脚本必须安装到管理员保护的 `%ProgramFiles%` 子目录（例如 `%ProgramFiles%\AI Agent Quotas\`），不要放在用户可写的 `%LOCALAPPDATA%`；Python 后台仍可按当前用户身份安装/运行。详见 [DEPLOY.md](DEPLOY.md)。
- 构建脚本不会自动注册 DeskBand 或启动后台。安装后请按 [DEPLOY.md](DEPLOY.md) 检查任务栏布局、弹窗位置、点击和重排效果。
- DeskBand 通过向父级 `ReBarWindow32` 发送 `RB_GETBANDINFOW`/`RB_SETBANDINFOW` 请求更新宽度，并在自己窗口上 `SetWindowPos`/`SetWindowRgn`；如果某些 Explorer 版本不立即重排，条目宽度可能在下次任务栏布局或 Explorer 重载时更新，需要实测确认 `visible=false` 时空间释放。
- Windows 11 已移除任务栏 DeskBand 支持；本项目目标为 Windows 10 x64。
- 旧 WinSwiftBar 原型如仍注册在系统中，与本组件互不干扰；需要移除时请使用其自己的卸载脚本，本项目的 `unregister.ps1` 只操作本组件 CLSID。
- 未实现控制台快捷链接/终端命令菜单，以保持 Explorer 内零进程启动；详情里只展示安全数据与 Refresh 按钮。
- 后台依赖用户登录后启动（见部署说明）。正常 `stop` 退出会写入 `visible=false`；如果后台被强杀，DeskBand 会保留最后有效值并在 `stale_after_seconds` 后显示 `!`。

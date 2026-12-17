# Windows 云电脑端 Agent 部署指南（`cloud-agent/`）

本目录用于在 **Windows 天翼云电脑（Cloud PC）** 内运行剪贴板 RPC 代理。

## 1. 运行环境

- 在 Windows 云电脑当前已登录、未锁屏的交互式桌面会话下，使用 **64 位 Windows PowerShell 5.1（STA 模式）** 运行 `Start-Agent.cmd`。
- 启动脚本已内置 `-ExecutionPolicy Bypass`，并取消了强制哈希校验、强制 PSK、强制前台限制、写操作审批票据及默认空闲自动退出限制。

## 2. 文件清单

- `agent.ps1`：云端剪贴板 RPC 核心脚本（支持无密钥 `nosig` 与可选 PSK HMAC 两种模式）
- `Start-Agent.ps1`：语法检查、可选密钥加载与 STA 启动脚本
- `Start-Agent.cmd`：批处理启动入口（透传参数至 `Start-Agent.ps1`）
- `agent.sha256`：`agent.ps1` 的参考 SHA-256 值（仅在 `-Check` 时提示，不阻断启动）
- `webget/`：随包提供的 Windows x64 浏览器程序、SHA256 清单和第三方许可。
- `Setup-Webget.ps1` 和 `setup_webget.py`：只负责离线校验与复制浏览器程序。

### 可选，准备浏览器批任务

需要 64 位 Windows、Python 3.9+、Chrome 或 Edge 和本地 NTFS 目录。请保留整个 `cloud-agent` 目录结构，在该目录中运行一次 `.\Setup-Webget.ps1`。如果 Python 不在 PATH，使用 `.\Setup-Webget.ps1 -Python 'C:\Tools\Python\python.exe'`。仅检查随包文件可使用 `.\Setup-Webget.ps1 -Check`。也可以直接运行 `python.exe -I -B .\setup_webget.py`。

脚本不联网、不修改 PATH、不覆盖冲突文件、不启动 Agent 或浏览器。已有相同版本时重复运行不会重写文件。浏览器操作示例见[批任务手册](../references/webget.md)。

## 3. 启动方式

### 无密钥直接启动（推荐）
```powershell
.\Start-Agent.cmd -NoKey
```
或直接运行 `.\Start-Agent.cmd`，在首次提示输入密钥时直接按回车，即以 `psk=off`（`nosig`）模式启动。

### 使用 PSK 密钥启动（可选）
```powershell
.\Start-Agent.cmd -Key "<64-hex-key>"
```
或交互运行 `.\Start-Agent.cmd` 输入 64 位十六进制密钥（首次输入将通过 Windows DPAPI 保存至 `%LOCALAPPDATA%\ctyun-agent-skill\key.dpapi`，后续自动加载）。

### 仅做离线语法检查
```powershell
.\Start-Agent.cmd -Check
```

## 4. 运行说明

- 正常启动后窗口显示 `PI clipboard agent v4`、`host`、`user`、`psk=on|off`、`idleexit=0s`（默认不因空闲自动退出，可通过 `PI_IDLE_EXIT` 环境变量自定义秒数）。
- 注意避免鼠标点进控制台窗口内部停留导致控制台进入文本选择暂停状态；如误触可按 `Esc` 恢复。
- 日志文件位于 `%TEMP%\ctyun-agent-skill.log`。

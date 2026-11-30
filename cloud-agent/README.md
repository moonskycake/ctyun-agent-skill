# Windows 云电脑端 Agent 部署指南（`cloud-agent/`）

本目录用于在 **Windows 天翼云电脑（Cloud PC）** 内运行剪贴板 RPC 代理。

> 文档作者：Gemini 4 Argon（`opencode-go/gemini-4-argon`）。运行本脚本仅需 Windows PowerShell，无需调用 Gemini。本轮仅在 macOS 完成离线测试，Windows 云电脑实机与 DPAPI 落盘尚未在本轮做线上往返验证。

## 1. 运行环境与边界

- **运行环境**：仅在 Windows 云电脑内当前已登录、未锁屏的交互式普通用户会话下，使用 **64 位 Windows PowerShell 5.1（STA 模式）** 运行，无需管理员提权。不要在 macOS 或连接云电脑的本地 Windows 宿主机上运行。
- **系统边界**：不修改已有部署目录、不注册开机自启、不支持热升级、不修改系统 PowerShell 执行策略（`ExecutionPolicy`）。

## 2. 文件清单与策略要求

请通过租户允许的文件传输通道将宿主机上的整份 `cloud-agent/` 完整复制到 Windows 云电脑的一个**新建目录**（若已有旧版 Agent 运行，请先手动关闭旧窗口，不要覆盖旧目录）：
- `agent.ps1`：云端核心剪贴板 RPC 脚本（仓库 `.gitattributes` 保持行尾不变；须与宿主机逐字节一致，勿转换换行符或编码）
- `agent.sha256`：`agent.ps1` 的 SHA-256 校验值（切勿手工修改）
- `Start-Agent.cmd`：批处理启动与离线检查入口
- `Start-Agent.ps1`：哈希核验、DPAPI 密钥加载与 STA 启动脚本
- `README.md`：本文档

**执行策略说明**：启动器需要当前系统 PowerShell 执行策略允许运行脚本。`agent.sha256` 仅校验传输字节完整性，并非操作系统数字签名；若企业策略阻止运行，请联系管理员走批准或签名流程，本工具不提供绕过方法。

## 3. 部署与启动步骤

### 第一步：查询云电脑真实身份（供宿主机 `configure` 使用）
在云电脑 Windows PowerShell 中执行以下命令，记录输出的机器名与用户名（严格保留原始大小写）：
```powershell
$env:COMPUTERNAME
$env:USERNAME
```

### 第二步：离线完整性与语法检查（`-Check`）
在云电脑 PowerShell 中进入 `cloud-agent` 目录，执行：
```powershell
.\Start-Agent.cmd -Check
```
该命令核对 `agent.ps1` 的 SHA-256 与 `agent.sha256` 是否一致，并检查 PowerShell AST 语法；它**不启动** Agent，也**不操作**剪贴板或密钥文件。若哈希不符，请从宿主机重新完整复制，不要手改 `agent.sha256`。

### 第三步：录入共享密钥并启动 Agent
在 PowerShell 中运行（或在资源管理器双击 `Start-Agent.cmd`）：
```powershell
.\Start-Agent.cmd
```
- **首次启动**：脚本以遮蔽回显方式提示输入共享密钥。请手工输入与宿主机一致的 **64 个十六进制字符**密钥（区分大小写，不通过命令行参数或同步剪贴板传递）。校验格式后，脚本通过 Windows **DPAPI**（`CurrentUser` 作用域，绑定当前用户与机器）加密保存至 `%LOCALAPPDATA%\ctyun-agent-skill\key.dpapi`。
- **后续启动**：自动读取并解密 `key.dpapi` 启动。共享密钥仅用于本地 HMAC 验证，不会发送到剪贴板。

## 4. 运行维护、密钥轮换与回退

- **运行状态**：正常启动后窗口显示 `PI clipboard agent v4`、当前 `host`、`user` 及 `psk=on`。请保持该可见进程运行（可最小化到任务栏）。运行日志位于云电脑 `%TEMP%\ctyun-agent-skill.log`（含本地路径与会话标识，若用于公开排障请先脱敏）。
- **避免控制台选择暂停**：不要用鼠标点击控制台窗口内部并停留（进入控制台文本选择状态会挂起 PowerShell 进程，导致宿主机 `E_TIMEOUT`）；若误点，可在窗口内按 `Esc` 恢复。
- **停止与空闲退出**：默认连续空闲约 1 小时后自动退出；也可直接关闭窗口或按 `Ctrl+C` 停止。退出或重启后需手动重新运行 `Start-Agent.cmd`。
- **密钥轮换**：关闭正在运行的 Agent 窗口，移开或删除 `%LOCALAPPDATA%\ctyun-agent-skill\key.dpapi`（若保留备份须按密钥级别保护，泄露密钥不可复用）及宿主机 `host.json`，在宿主机重新生成并配置密钥后，再次运行 `.\Start-Agent.cmd` 并由宿主机执行 `check` 验收。
- **版本回退**：手动关闭新版 Agent 窗口，切回未改动的原部署目录启动旧版 Agent（旧版与本包握手协议及哈希校验不兼容，不可混用）。

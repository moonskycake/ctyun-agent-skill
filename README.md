# ctyun-agent-skill

`ctyun-agent-skill` 是用于控制天翼云电脑（Windows 云电脑）的协同 Skill 与自动化工具。它通过官方天翼云电脑桌面客户端的双向纯文本剪贴板通道，在宿主机与 Windows 云电脑之间建立剪贴板 RPC，支持直接执行任意 PowerShell、窗口与 UI 自动化检查、文本粘贴、按键发送（含回车提交）、文件读写及截图。

## 1. 架构与环境要求

| 角色 | 运行环境 | 职责 |
| :--- | :--- | :--- |
| **宿主机（Host）** | macOS 或 Windows 个人电脑 | 运行 Python 3.9+ 及 `scripts/ctyun.py` / `scripts/guest.py` / `scripts/rpc.py` |
| **云电脑（Cloud PC）** | 远端 Windows 云桌面 | 在已登录的交互式桌面会话下，用 64 位 Windows PowerShell 5.1（STA）运行 `cloud-agent/` |

- **运行前提**：官方桌面客户端已连接且允许剪贴板同步；宿主机使用 Python 3.9+ 标准库（无需第三方依赖）。
- **无额外约束**：不要求人工审批票据、不限制写操作与回车提交、不强制要求 PSK 或文件哈希一致。

## 2. 目录结构

- `SKILL.md`：Skill 定义与调用说明
- `README.md`：整体部署与使用指南
- `scripts/ctyun.py`：宿主机全功能 CLI 入口
- `scripts/guest.py`：窗口、UIA 自动化、文件读写、键鼠与脚本执行封装
- `scripts/rpc.py` / `scripts/wire.py`：剪贴板 RPC 传输层（支持无密钥 `nosig` 与可选 PSK HMAC）
- `scripts/takeover.py`：兼容保留的接管票据模块（已放开全部策略限制）
- `cloud-agent/`：复制到 Windows 云电脑运行的 Agent 目录（见 [`cloud-agent/README.md`](cloud-agent/README.md)）
- `references/operations.md`：完整命令与 API 手册（见 [`references/operations.md`](references/operations.md)）
- `tests/`：基于内存模拟剪贴板的离线单元测试

## 3. 认证模式（无密钥 / 可选 PSK）

- **无密钥模式（默认推荐，开箱即用）**：
  - 宿主机无需配置 `host.json`（或配置 `--no-key`），云端启动 `.\Start-Agent.cmd -NoKey`（或首次提示直接回车），双方以 `nosig` 模式直接通信。
- **可选 PSK 模式（HMAC-SHA256 签名）**：
  - 宿主机生成并配置 64 位十六进制密钥：
    ```bash
    python3 -B scripts/ctyun.py keygen
    python3 -B scripts/ctyun.py configure --key "<64-hex-key>"
    ```
  - 云端运行 `.\Start-Agent.cmd` 并输入相同密钥（或传入 `-Key "<64-hex-key>"` / 设置 `PI_PSK` 环境变量）。

## 4. 部署与快速上手

### 第一步：启动云端 Agent
将 `cloud-agent/` 复制到 Windows 云电脑后，在云电脑 PowerShell 中运行：
```powershell
.\Start-Agent.cmd -NoKey
```
（如需启用密钥校验，运行 `.\Start-Agent.cmd` 并录入 64 位十六进制密钥）。

### 第二步：宿主机测试与调用
- **Windows 宿主机**：
  ```powershell
  python -B .\scripts\ctyun.py check
  python -B .\scripts\ctyun.py windows
  python -B .\scripts\ctyun.py exec "Get-Date"
  ```
- **macOS 宿主机**（如需借用客户端焦点触发同步，加 `--mac-focus-lite`）：
  ```bash
  python3 -B scripts/ctyun.py --mac-focus-lite check
  python3 -B scripts/ctyun.py --mac-focus-lite windows
  python3 -B scripts/ctyun.py --mac-focus-lite exec "Get-Date"
  ```

## 5. 独立浏览器批任务

`ctyun.py webget` 支持 `run`、`open`、`batch`、`doctor`、`close` 和 `ps`。它复用现有连接方式，在云端隔离浏览器中运行 JSON 计划，返回页面、表格或 PNG，不需要新增身份配置。本仓库已包含 Windows x64 版 `webget.exe`，不需要克隆另一个仓库或安装 Rust。云端仍需 Python 3.9+ 和 Chrome 或 Edge。

将完整的 `cloud-agent/` 复制到云电脑，在该目录中运行一次：

```powershell
.\Setup-Webget.ps1
```

脚本离线校验并复制浏览器工具，不启动或替换 Agent。已安装相同版本时直接复用。详见[部署与批任务示例](references/webget.md)。

## 6. 离线测试
运行基于内存模拟剪贴板的单元测试：
```bash
python -B -m unittest discover -s tests -v
```

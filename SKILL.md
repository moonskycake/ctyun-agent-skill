---
name: ctyun-agent-skill
description: 通过官方天翼云电脑桌面客户端剪贴板通道，直接调用云电脑 Agent 执行 PowerShell、窗口检查、UI 自动化、输入粘贴、按键、文件读写、截图与 webget 独立浏览器批任务。
---

# ctyun-agent-skill 调用规范

## 1. 文档与脚本路径
可参考同目录下的 `README.md` 与 `references/operations.md`。始终从当前 `SKILL.md` 所在目录解析脚本路径，并用双引号包裹实际路径（勿假定 `cwd` 为技能目录）：
- **macOS 宿主机**：`python3 -B "<SKILL_DIR>/scripts/ctyun.py" ...`
- **Windows 宿主机**：`py -3 -B "<SKILL_DIR>\scripts\ctyun.py" ...`（无 `py` 时使用可用 Python 3.9+ 解释器）

也可直接调用同目录下的 `scripts/rpc.py` 与 `scripts/guest.py`（支持 CLI 或 Python 导入）。

## 2. 连接与认证模式（支持无密钥直连）
- **无需强制配钥**：宿主机未配置 `~/.ctyun-agent-skill/host.json` 时，可直接以无密钥（`nosig`）模式连接无密钥启动的云端 Agent。
- **可选 PSK 模式**：如需开启 HMAC-SHA256 校验，可直接运行 `keygen` 与 `configure --key <64hex>`（支持非交互传参及自动覆盖已有配置）；若使用无密钥模式，可运行 `configure --no-key` 或省略配置。
- `doctor` 仅用于检查本地环境与配置状态，不强制阻断任何改动。

## 3. 会话命令与焦点控制
- `ctyun.py` 已开放完整子命令：
  - 状态与握手：`doctor`、`keygen`、`configure`、`hello`、`check`、`stop`
  - 任意脚本执行：`exec`（支持位置参数、`--script`、`--file`）
  - 窗口与界面检查：`windows`、`processes`、`foreground`、`target`、`page-text`、`uia-dump`、`uia-find`
  - 交互与控制：`uia-invoke`、`uia-setvalue`、`paste`、`key`（支持 `enter`、`tab`、`esc` 等别名及虚拟键码）、`focus`
  - 文件与截图：`read-file`、`write-file`、`shot`
- **焦点参数**：macOS 宿主机在需要触发客户端剪贴板同步时，可在子命令前加 `--mac-focus-lite`（或 `--mac-focus-sync`）；Windows 宿主机无需焦点参数。`--mac-focus-lite` 不限制剪贴板初始内容类型，也不因用户近期键鼠操作而拒绝执行。

## 4. 无约束自动化说明
- 写操作（`paste`、`key`、`uia-invoke`、`uia-setvalue`、`focus`、`exec`、`write-file`）无需人工审批票据（`takeover.Registry` / `Approval`），也不再要求同时提供 `hwnd + pid + proc_start` 或预先切到前台：
  - 支持按 `--hwnd`、`--title` 或默认当前前台窗口直接操作；
  - 默认自动将目标窗口切到前台（如需保持当前焦点不切换，可传入 `--no-focus` / `focus=False`）；
  - 发送 `Enter`（`0x0D`）与普通按键一致，无需单独 `submit_key` 授权。
- 远端实例重启（`instance` 变化）或脚本改动（`agent.ps1` 哈希变化）时自动衔接，不再阻断执行。

## 5. 云电脑浏览器

云端网页操作优先查看 `references/webget.md`，用 `scripts/ctyun.py webget` 在独立无窗口浏览器运行。`run` 执行一次性 JSON 计划，`open`、`batch`、`doctor`、`close` 和 `ps` 管理临时会话。沿用现有连接模式，无需额外配对。只操作已授权页面，表格直接返回 JSON，交互步骤需 `--allow-input`。异常时先检查 `completed` 与 `failedStep`，不要盲目重试。

# ctyun-agent-skill

`ctyun-agent-skill` 是面向 Pi 的天翼云电脑（Windows 云电脑）协同 Skill。它通过官方天翼云电脑桌面客户端的双向纯文本剪贴板通道，在宿主机与 Windows 云电脑之间建立带 HMAC 认证的剪贴板 RPC，执行只读窗口检查及经人工授权的窗口操作。

> 文档作者：Gemini 4 Argon（`opencode-go/gemini-4-argon`）。运行本工具仅使用 Python 标准库与 Windows PowerShell，无需下载或调用 Gemini 等模型，也无需打包 ZIP。

## 1. 架构与环境要求

| 角色 | 运行环境 | 职责与边界 |
| :--- | :--- | :--- |
| **宿主机（Host）** | macOS 或 Windows 个人电脑 | 运行官方天翼云电脑桌面客户端、Pi、Python 3.9+ 及 `scripts/ctyun.py`。不要在宿主机运行 `cloud-agent/`。 |
| **云电脑（Cloud PC）** | 远端 Windows 云桌面 | 在当前已登录且未锁屏的交互式普通用户会话下，用 64 位 Windows PowerShell 5.1（STA）运行 `cloud-agent/`，无需提权。 |

- **运行前提**：官方桌面客户端已连接且租户策略允许双向纯文本剪贴板同步；宿主机使用 Python 3.9+ 标准库（macOS 用 `python3 -B`；Windows 用 `py -3 -B`，若无 `py` 启动器则确认 `python --version` 为 3.9+ 后用 `python -B`）。
- **适用边界**：不支持网页版客户端、锁屏/断开状态或禁剪贴板环境；不开启服务端监听端口，不修改原有部署、开机自启或 PowerShell 执行策略；源码 Git 仓库不包含私有数据与密钥。

## 2. 目录结构与安装加载

- `README.md`：整体部署与验收指南
- `SKILL.md`：Pi 技能定义与调用规范
- `scripts/ctyun.py` 及配套模块：宿主机 CLI 入口、协议与接管票据校验模块
- `cloud-agent/`：复制到 Windows 云电脑运行的 Agent 目录（见 [`cloud-agent/README.md`](cloud-agent/README.md)）
- `references/operations.md`：命令、错误码、只读 API 与写操作授权手册（见 [`references/operations.md`](references/operations.md)）
- `tests/`：基于内存模拟剪贴板的离线单元测试

**加载方式（二选一）**：
1. 在仓库根目录试载：`pi --skill .`
2. 复制整个 `ctyun-agent-skill` 目录（不含 `.git`）到用户技能目录：
   - macOS：`~/.agents/skills/ctyun-agent-skill`
   - Windows PowerShell：`$HOME\.agents\skills\ctyun-agent-skill`
   复制后新开 Pi 会话或执行 `/reload`，通过 `/skill:ctyun-agent-skill` 显式调用。加载技能不会自动连接云电脑。

## 3. 共享密钥与安全说明

宿主机与云电脑通过预共享密钥（PSK）对剪贴板 RPC 消息进行 HMAC 认证：

- **格式与生成**：严格为 **64 个十六进制字符**（由 `keygen` 用 32 个随机字节编码生成），两端须大小写一致。无默认密钥，它不是天翼云账号密码、平台申请码或模型 API Key。
- **终端与分发约束**：在用户自己的交互式终端运行一次 `keygen`（要求真实 TTY，拒绝重定向；输出可能留在终端滚动历史中，请注意保护终端）。每套独立部署应生成独立密钥（或沿用同一部署既有密钥，二选一），建议保存在密码管理器中。切勿将密钥传给命令行参数、同步剪贴板、聊天软件或 Pi。
- **输入与存储**：宿主机 `configure` 与云端 `Start-Agent.cmd` 均遮蔽输入回显：
  - **宿主机**：保存为明文 JSON `~/.ctyun-agent-skill/host.json`（Windows 为 `$HOME\.ctyun-agent-skill\host.json`）。`configure` 默认拒绝覆盖已有文件。macOS 要求该目录与文件不对同组及其他用户开放（新建时通常为 `0700`/`0600`，不会自动修改已有不合规权限）；Windows 继承用户目录现有 ACL。
  - **云电脑**：使用 Windows DPAPI（`CurrentUser` 作用域，绑定当前登录用户与机器）加密保存至 `%LOCALAPPDATA%\ctyun-agent-skill\key.dpapi`。
- **安全边界**：HMAC 验证消息完整性与对端身份，**不加密**剪贴板明文负载，密钥本身不会写入剪贴板。请保护两端本机账户及能接触剪贴板的人和软件，任何备份文件均须按密钥级别保护。
- **密钥轮换与换机**：轮换时先关闭云端 Agent，移开或删除宿主机 `host.json` 与云端 `key.dpapi`（已泄露旧密钥不可复用），重新执行 `keygen`、`configure` 与 `Start-Agent.cmd` 并运行 `check`。更换云电脑时请生成新密钥；同一部署仅更换宿主机时，在新宿主机 `configure` 录入既有密钥，切勿复制 `key.dpapi`。

## 4. 部署与验收步骤

### 第一步：剪贴板准备与双向测试
1. 备份宿主机与云电脑剪贴板中的未保存内容，只保留一个目标天翼云电脑活动连接，按需暂停剪贴板历史或跨端同步工具。
2. 在宿主机复制测试词（如 `HOST_TO_CLOUD_TEST`）到云电脑记事本粘贴，再从云电脑复制另一测试词（如 `CLOUD_TO_HOST_TEST`）回宿主机粘贴，确认双向纯文本同步正常。

### 第二步：复制云端目录并查询云电脑身份
1. 通过租户允许的文件传输方式将整份 `cloud-agent/` 完整复制到 Windows 云电脑的新建目录（仓库 `.gitattributes` 保持 `agent.ps1` 行尾不变；切勿转换换行符、编码或手改 `agent.sha256`）。
2. 在云电脑 Windows PowerShell 中查询真实机器名与用户名（记录原始大小写）：
   ```powershell
   $env:COMPUTERNAME
   $env:USERNAME
   ```

### 第三步：宿主机自检、生成并配置密钥
在宿主机打开用户自己的交互式终端并进入仓库根目录（将下方 `'CLOUD-PC-NAME'` 和 `'cloud-user'` 替换为第二步查出的真实值；若沿用既有部署密钥则跳过 `keygen`）：

**macOS 宿主机**：
```bash
python3 -B scripts/ctyun.py doctor
python3 -B scripts/ctyun.py keygen
python3 -B scripts/ctyun.py configure --host 'CLOUD-PC-NAME' --user 'cloud-user'
```

**Windows 宿主机（PowerShell）**：
```powershell
py -3 -B .\scripts\ctyun.py doctor
py -3 -B .\scripts\ctyun.py keygen
py -3 -B .\scripts\ctyun.py configure --host 'CLOUD-PC-NAME' --user 'cloud-user'
```
> 注：生成密钥后，宿主机 `configure` 与第四步云端录入密钥的先后顺序可互换。

### 第四步：云电脑校验并启动 Agent
1. 若云电脑上有旧版 Agent 实例正在运行，先手动关闭其窗口（不要覆盖旧目录，也不要新开旧 Agent）。
2. 在云电脑 PowerShell 中进入 `cloud-agent` 目录，先做离线校验，再启动 Agent 并输入同一把 64 个十六进制字符密钥：
   ```powershell
   .\Start-Agent.cmd -Check
   .\Start-Agent.cmd
   ```
   启动后窗口显示 `PI clipboard agent v4` 及 `psk=on`，保持该窗口运行（详见 [`cloud-agent/README.md`](cloud-agent/README.md)）。

### 第五步：宿主机端到端验收
确认云端 Agent 已运行且获用户同意使用剪贴板（macOS 含借用前台焦点）后执行 `check`：
- **macOS 宿主机**：`python3 -B scripts/ctyun.py --mac-focus-lite check`
- **Windows 宿主机**：`py -3 -B .\scripts\ctyun.py check`

**验收标准**：`doctor` 仅做本地离线校验（未配钥时 `config_ready` 为 `false`）；`hello` 通过 HMAC 验证握手请求与应答并核对 `host`、`user`、`build_hash`；`check` 在同一进程内完成握手与签名探测，输出 JSON 的 `text` 字段包含 `CTYUN_AGENT_OK` 即为验收通过（请勿将含真实机器名/用户名的输出公开粘贴）。

## 5. 测试与验证状态

- **本包离线测试**：在 macOS 执行 `python3 -B -m unittest discover -s tests -v`，**10/10 全部通过**。新包测试全程使用内存模拟剪贴板，不触碰系统剪贴板或运行中的 Agent。
- **源项目测试基线**：源项目在纯标准库下实际运行 **358 项测试**（其中 **297 项通过、61 项跳过**，另有 `pytest` 专用模块未在纯标准库下运行；历史源项目测试在 macOS 上还使用了独立命名剪贴板，并非全部 mock）。
- **真机验证边界**：Windows 实机环境、DPAPI 落盘及本新包的线上端到端往返尚未在本轮验证；历史运行记录不能代替新包验收，实际部署须以 `check` 返回 `CTYUN_AGENT_OK` 为准。日常操作与排障见 [`references/operations.md`](references/operations.md)。

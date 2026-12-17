# 操作与 API 参考手册（`references/operations.md`）

## 1. CLI 子命令参考（`scripts/ctyun.py`）

macOS 宿主机在需要通过焦点切换触发剪贴板同步时，可在子命令前加 `--mac-focus-lite`（或 `--mac-focus-sync`）；Windows 宿主机无需焦点参数。

已授权任务使用 `--mac-focus-lite` 时默认不等待先前的键鼠活动停止（`min_idle=0`）。交接期间的新输入和前台窗口变化仍会阻止强制切换。投递间隔与通信退避不变。Mac 会先检查所有条目的格式，再在本机内存中保存原始字节并试建原生条目。普通图片、富文本、带应用自定义格式的表格、多条目均不要求纯文本副本。按条目和格式的原始顺序尝试恢复，所有表示合计最多 64 MiB。检测到用户新复制的内容时不再覆盖。其他投递模式不提供同样的多格式保护。

`E_MAC_FOCUS_LITE_CLIPBOARD_UNSAFE` 仍表示投递前拒绝，具体原因见 `meta.reason` 或握手错误列表。只记录原因码，不记录内容。

| 原因码 | 含义 |
| :--- | :--- |
| `E_CLIPBOARD_PROTECTED` | 识别到保密或临时标记 |
| `E_CLIPBOARD_FILE_REFERENCE` / `E_CLIPBOARD_PROMISED` | 文件引用或需要原应用后续提供的数据 |
| `E_CLIPBOARD_TOO_LARGE` | 所有格式的合计数据超限 |
| `E_CLIPBOARD_CHANGED` | 备份或交接前发生新的复制，不覆盖新内容 |
| `E_CLIPBOARD_DATA_UNAVAILABLE` / `E_CLIPBOARD_SNAPSHOT_FAILED` | 数据无法完整读取 |
| `E_CLIPBOARD_REBUILD_FAILED` | 无法预先重建全部原生条目 |

`E_CLIPBOARD_RESTORE_FAILED` 是投递后的恢复提示，不代表云端执行失败。不要因此重发任务。

`--mac-focus-lite` 在投递前检查天翼客户端已禁用的键盘监听数。64 至 127 时在标准错误输出提醒，达到 128 时在写剪贴板前停止。这个数是客户端保护策略，不代表系统容量。若持续升高，请先暂停自动化。

`rpc.run_ex()` 默认要求结构化响应。普通脚本已经投递但回执丢失时返回 `unknown`，不自动重发。请先核实实际结果。`meta` 中的 `request_id`、`attempts` 和 `reason` 可用于对照通信错误，不能据此判定业务成功。不要记录完整 `meta`，其中可能包含剪贴板内容。

只读的 `rpc.read_many()` 最多合并 32 项，脚本合计不超过 30000 个 UTF-16 单元。收到部分结果时保留已完成项，不重发整批。`meta['summary']` 分别统计成功、失败和未确认项。调用方负责保证所有子项只读，不要把提交或写入操作放进批次。


| 子命令 | 作用说明 | 示例 |
| :--- | :--- | :--- |
| `doctor` | 检查本地运行环境、脚本哈希及配置状态（不碰剪贴板）。 | `ctyun.py doctor` |
| `keygen` | 生成 64 位十六进制 PSK（支持非交互输出）。 | `ctyun.py keygen` |
| `configure` | 保存宿主机配置，支持 `--host`、`--user`、`--key`、`--no-key`（自动覆盖已有文件）。 | `ctyun.py configure --no-key` |
| `hello` | 与云端 Agent 握手并返回对端信息。 | `ctyun.py hello` |
| `check --runtime` | 一次握手后，用一次固定的只读请求同时核对连通性和 PowerShell 版本（`powershell` 字段）。 | `ctyun.py --mac-focus-lite check --runtime` |
| `check` | 执行往返连通性检测（返回 `CTYUN_AGENT_OK`）。 | `ctyun.py check` |
| `exec` | 在云电脑执行任意 PowerShell（支持位置参数、`--script`、`--file`、`--timeout`）。 | `ctyun.py exec "Get-Date"` |
| `webget` | 云端独立浏览器、表格与截图，详见[批任务手册](webget.md)。 | `ctyun.py webget ps` |
| `windows` | 列出云电脑可见顶层窗口（`hwnd`、`pid`、`ProcessName`、`title`）。 | `ctyun.py windows` |
| `processes` | 列出运行中进程（支持 `--top`、`--sort`）。 | `ctyun.py processes --top 20` |
| `foreground` | 查看前台窗口或指定 `--title`/`--hwnd` 的窗口详情与焦点控件。 | `ctyun.py foreground` |
| `target` | 解析窗口句柄、PID 与启动时间（支持 `--title`/`--hwnd`）。 | `ctyun.py target --title Notepad` |
| `page-text` | 提取窗口 UIA 文本（支持 `--title`/`--hwnd`/`--limit`）。 | `ctyun.py page-text --title Chrome` |
| `uia-dump` | 输出缩进的 UIA 控件树（支持 `--lines`、`--depth`）。 | `ctyun.py uia-dump --title Chrome` |
| `uia-find` | 按名称子串或 AutomationId 查找控件。 | `ctyun.py uia-find 保存 --title 记事本` |
| `uia-invoke` | 触发控件（依次尝试 Invoke/Toggle/SelectionItem 或点击矩形中心）。 | `ctyun.py uia-invoke 确定 --title 记事本` |
| `uia-setvalue` | 通过 ValuePattern 设置输入框内容。 | `ctyun.py uia-setvalue 搜索 "hello" --title Chrome` |
| `paste` | 向目标窗口粘贴文本（支持 `--title`/`--hwnd`/`--no-focus`/`--retention-ms`）。 | `ctyun.py paste "hello" --title 记事本` |
| `key` | 发送按键（支持 `enter`、`tab`、`esc`、`space` 等别名或数字/十六进制键码）。 | `ctyun.py key enter --title 记事本` |
| `focus` | 将指定窗口切至前台（支持 `--title`/`--hwnd`）。 | `ctyun.py focus --title 记事本` |
| `read-file` | 读取云电脑文件末尾内容（支持 `--tail`）。 | `ctyun.py read-file C:\Windows\win.ini` |
| `write-file` | 向云电脑写入文本文件（支持 `--content` 或 `--local-file`）。 | `ctyun.py write-file C:\temp\a.txt --content "ok"` |
| `shot` | 截取云电脑全屏并保存为本地 JPEG 文件。 | `ctyun.py shot guest.jpg` |
| `stop` | 停止云端 Agent 进程。 | `ctyun.py stop` |

## 2. Python API 示例

可以直接导入 `scripts/guest.py` 和 `scripts/rpc.py`（无需强制先调用 `ctyun.connect()` 或配钥，如需读取 `host.json` 可先调 `ctyun.connect()`）：

```python
import sys
sys.path.insert(0, "scripts")
import guest, rpc

# 无密钥直连（macOS 传 rpc.enable_mac_focus_lite(True)）
print(guest.windows().text)
guest.paste("hello world", title="记事本")
guest.press_key(0x0D, title="记事本")  # 直接发送 Enter
print(guest.exec_ps("Get-ChildItem C:\\").text)
```

## 3. 离线测试
```bash
python -B -m unittest discover -s tests -v
```

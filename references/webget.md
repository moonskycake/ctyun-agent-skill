# 云电脑浏览器任务

`ctyun.py webget` 在 Windows 云电脑的独立、无窗口 Chrome 或 Edge 中运行 [webget-rust](https://github.com/moonskycake/webget-rust)。浏览器不使用日常配置或已有标签。该命令复用当前 CLI 的连接设置，不要求新建 `host.json`、配钥或提供主机名、用户名和 Agent 哈希。剪贴板通道不保证数据保密，请勿发送口令、令牌或敏感页面数据。

## 一次性准备

云端需要 Python 3.9+、Chrome 或 Edge，以及 [Windows x64 程序](https://github.com/moonskycake/webget-rust/blob/8fee9ba69ae0977d23ac3645ffc2a6d431ca01f7/bin/webget.exe)。通过获准的文件传输方式放到下面的版本目录。已部署相同版本时不用重复复制。

- 路径：`%LOCALAPPDATA%\webget-cloud\wg-a3f3b1a18cd00ce1\webget.exe`
- SHA256：`a3f3b1a18cd00ce17d78a7539924cf4aae9677accb136160e04890c488d75579`
- 用 `Get-FileHash -Algorithm SHA256` 核对程序。版本目录使用摘要前 16 位，执行前校验完整文件摘要，避免误用不同版本。这不是 Agent 身份校验。
- 云端 Python 不在 PATH 时，在 `webget` 后、子命令前指定 `--python 'C:\Tools\Python\python.exe'`。不需要修改注册表、启动项或全局环境变量。

## 运行

下面示例使用 macOS 终端，在 Skill 根目录执行。先确认只有一个目标云桌面，并留意客户端的剪贴板和焦点切换。Windows 宿主机可改用 `py -3 -B scripts/ctyun.py`，不传 Mac 焦点参数，计划文件用 UTF-8 JSON。

```sh
python3 -B scripts/ctyun.py --mac-focus-lite webget run 'data:text/html,<table><tr><th>ID</th></tr><tr><td>001</td></tr></table>' - <<'JSON'
{"version":1,"steps":[{"op":"wait","selector":"table"},{"op":"table","selector":"table"}]}
JSON
```

`run` 创建临时会话，完成批任务后关闭。需要多次查看同一页时使用命名会话，空闲 600 秒回收：

```sh
python3 -B scripts/ctyun.py --mac-focus-lite webget open demo 'data:text/html,<button>Go</button>'
python3 -B scripts/ctyun.py --mac-focus-lite webget doctor demo
python3 -B scripts/ctyun.py --mac-focus-lite webget batch demo - <<'JSON'
{"version":1,"steps":[{"op":"snapshot"},{"op":"read"}]}
JSON
python3 -B scripts/ctyun.py --mac-focus-lite webget close demo
python3 -B scripts/ctyun.py --mac-focus-lite webget ps
```

`webget doctor` 和 `webget ps` 查询云端浏览器，区别于只检查本地配置的 `ctyun.py doctor`。

- `-` 可换成本地计划文件名。每个计划 1 至 100 步，整个请求限 64 KiB，批任务时限 55 秒。
- 默认允许等待、断言、页面检查、控件快照、正文、框架、表格与截图。只打开授权网址。已确认的填写、点击、选择、按键、悬停和滚动需给 `run` 或 `batch` 加 `--allow-input`。不支持自定义脚本、文件上传、接管外部浏览器或任意输出路径。
- `table` 直接返回 JSON。截图例如 `{"op":"screenshot","output":"report.png","selector":"table"}`，图片通过 `outputs[].result.pngBase64` 返回，临时文件自动清理。单张图片不超过 1,500,000 字节，整个未压缩响应不超过 2,800,000 字节。
- 退出码 0 表示成功，1 表示批任务中断，2 表示调用、参数或传输错误。检查 `completed`、`failedStep` 和 `sessionPreserved`。已执行的操作不会回滚，超时或结果不明时先检查状态，不重放整批。

## 本地验证

将 `WEBGET_TEST_BINARY` 指向同平台的受信任 webget 可执行文件后，执行 `python3 -B -m unittest discover -s tests -v`，将额外测试隔离浏览器。测试使用模拟 RPC，不接触真实剪贴板或云桌面。

# 串口调试助手 · Windows / WSL

面向嵌入式开发的 Python 串口工具。调试助手持有物理串口，本地终端和 AI 客户端通过共享接口读取同一份数据。DVR 支持交互，CAT1 日志口只读。

## 快速安装

Windows 需要 Python 3.10+（含 tkinter）、WSL 2 和 usbipd-win。远程共享还需 OpenSSH 客户端。请先在 WSL 的默认用户目录安装工具。

~~~bash
git clone https://github.com/tongyilu/serial-tool.git ~/serial-tool
cd ~/serial-tool
sudo apt install python3-tk python3-serial
chmod +x *.sh serial_ai.py serial_forward.py
mkdir -p ~/.local/bin
ln -sfn ~/serial-tool/serial_ai.py ~/.local/bin/serial-ai
python3 -B test_multiport.py
~~~

在 Windows PowerShell 打开同一项目目录（也可单独克隆一份），运行以下命令。安装脚本会复制程序到当前用户目录并创建 Python 虚拟环境。

~~~powershell
.\setup-windows.ps1
& "$env:LOCALAPPDATA\SerialTool\python\Scripts\pythonw.exe" "$env:LOCALAPPDATA\SerialTool\serial_gui.py"
~~~

WSL 默认使用当前默认发行版、默认用户和主目录下的 serial-tool。可通过 SERIAL_WSL_DISTRO、SERIAL_WSL_USER、SERIAL_WSL_DIR 指定其他位置。SERIAL_SSH_TARGET 设置助手的初始 SSH 目标，SERIAL_SSH_HOSTS 设置旧版切换器主机列表，多个地址以逗号分隔。远程共享需要每次手动开启。

## 在同一个窗口调试

1. 按上方命令打开 **串口调试助手**。也可以在 Ubuntu 终端运行 `~/serial-tool/run.sh` 或 `~/serial-tool/switch.sh`。重复启动会显示已有的统一窗口。
2. 在左上角选择端口。Windows 使用 COM 口，WSL 使用 `/dev/ttyUSB*` 或 `/dev/ttyACM*`。助手会显示归属和 USB 编号。下拉框可以输入设备路径。Windows 和 WSL 同一时刻只允许一边持有同一 USB 串口。
3. 用当前系统调试时，选择波特率后点「打开串口」。要换系统时，先关闭端口，点右侧的「切换到 WSL」或「切换到 Windows」，根据 Windows 提示授权。助手按 USB 设备身份选中切换后的新端口。确认无误后再点「打开串口」。收发区、历史显示和串口参数保留，重新打开后会按设备模式自动设置 AI 共享和发送权限。

设备插拔后请点击「刷新」，编号可能变化。未匹配到可切换的 USB 设备时，助手仍能打开当前系统的有效串口。

## 设备模式与只读保护

| 设备 | 波特率 | 接收与发送 |
|---|---|---|
| 自动 | 2000000 / 115200 | 只监听。识别到连续有效的 DIAG 帧或符合条件的串口文本后锁定模式。没有可靠数据时保持只读 |
| CAT1 | 2000000 8N1 | 解析 DIAG 日志，键盘、发送框、AI 接口都禁止发送 |
| DVR | 默认 115200 8N1 | 本机和远程 AI 默认可读写，允许手动关闭 AI 发送 |

自动识别只监听设备输出。收到 `fh-linux#`、对应的 WM 心跳或 MMC 日志即可识别 DVR，间隔较长的短文本也会保留。静默时助手显示「等待输出 · 只读」和探测字节数。确认物理接线为 DVR 后，可以在发送区点「手动设为 DVR」，无需关闭串口，也不会自动发送命令。手动确认为 DVR 后也会自动开启 AI 发送。相同型号的 USB 转串口器可能接不同设备，不能单靠 COM 号或 VID/PID 判断。手动指定普通波特率会选择 DVR，2000000 始终按 CAT1 只读处理。

CAT1 按 0x7E 分帧和转义规则解析，恢复格式串和参数。方括号中的毫秒数为设备 tick。界面可显示最近约 4000 至 5000 行。状态栏统计帧异常与未匹配记录。只有 ID 的帧需要固件对应的字典，无法确认的参数不会被猜填。可把匹配版本的 `trace_server.yaml` 放在 Windows 程序目录，或用环境变量 `SERIAL_TRACE_DB` 指定。HEX 视图与 AI 读取接口保留原始字节。

## 同时共享多个串口

在第一个窗口选择串口并打开，再点「新窗口」，选择另一个串口并打开。每个窗口的标题都显示端口名，接收缓冲、读写权限、远程连接相互独立。关闭一个窗口不会断开其他端口。

例如在本次接线中，COM3 是 DVR，COM8 是 CAT1。请以实际接线为准。WSL 还可以用 `~/serial-tool/run.sh --new-window --port COM8 --profile cat1 --open`。同一台电脑上同一个物理串口只打开一次，其他客户端通过共享接口访问。

## 本机和远程共享

打开串口后，助手只自动开启「本机 AI 共享」。如需远程使用，确认目标（例如 `user@server`）后手动勾选「远程共享」。显示「SSH 已连接」后，远程客户端才可用。关闭串口再打开时，远程共享会恢复为关闭。

| 当前设备状态 | 本机共享 | 远程共享 | 允许 AI 发送 |
|---|---|---|---|
| 自动识别中或等待输出 | 开 | 关 | 关，禁用 |
| DVR（手动选择或自动识别） | 开 | 关 | 默认开，可手动关闭 |
| CAT1 | 开 | 关 | 强制关闭，禁用。命令行和共享服务同样拒绝写入 |

默认开启共享只代表允许访问，不会向串口主动发送命令。DVR 取消「允许 AI 发送」后，本次连接保持只读，远程重连不改变你的选择。关闭串口即断开两端共享；下次打开重新采用默认策略。如果需要首次打开 DVR 时先只读，可在 `--open` 后加 `--share-read`。可单独取消本机或远程共享。

共享期间请保持助手运行。普通调试无需启动旧版独占转发。

## 给 AI 或终端使用

先用 `serial-ai list` 查看当前共享端口。仅一个端口在线时兼容原来的命令，多个端口在线时必须指定 `--port`。COM 名称忽略大小写，Linux 端口使用完整路径，例如 `--port /dev/ttyUSB0`。持续读取会绑定当前会话，端口关闭后不会自动转到其他设备。

Windows 本机助手开启「本机 AI 共享」后，Windows 和本机 WSL 的指定账号都能通过各自客户端访问。远程服务器只能看到各窗口单独勾选了「远程共享」的端口。每台服务器使用独立客户端，需要更新到多端口版本。

在 WSL 或已连接的服务器 上运行

```sh
serial-ai list
serial-ai status --port COM3
serial-ai read --port COM8 --bytes 512 --hex
serial-ai follow --port COM8 --seconds 15 > cat1.bin
serial-ai send --port COM3 "echo SERIAL_OK" --eol cr --wait 2
serial-ai terminal --port COM3
```

在 Windows PowerShell 中运行

```powershell
$ai = "$env:LOCALAPPDATA\SerialTool\serial-ai.cmd"
& $ai list
& $ai status --port COM3
& $ai read --port COM8 --bytes 512 --hex
& $ai send --port COM3 "echo SERIAL_OK" --eol cr --wait 2
```

- `status` 查看端口、波特率、权限和累计接收字节。若未连接，检查对应助手和 SSH 状态。
- `read` 读取最近的数据，最多 65536 字节，加 `--hex` 可查看原始十六进制。`follow` 从当前时刻开始持续读取，不指定时间时用 Ctrl+C 退出。每个客户端独立读取，互不消耗。
- `send` 发送文本，默认 UTF-8 和 CRLF，可用 `--encoding gbk`，或 `--eol cr|lf|crlf|none` 改行尾。`send --hex "41 54 0D 0A"` 默认不追加行尾。每次最多 4096 字节。加 `--wait 2` 输出随后两秒的串口数据，`--rx-hex` 用十六进制显示。输出也可能含设备主动上报，TX 字节数仅证明已写入串口。
- WSL 与远程主机 可用 `serial-ai terminal --port COM3` 进入交互终端。**Ctrl+]** 退出，Ctrl+C 会送给开发板。通过 SSH 直接调用时需分配终端，例如 `ssh -t user@server serial-ai terminal --port COM3`。
- 多个客户端可以同时读取。写锁保证一次发送的数据不会被另一次写入穿插，逐键输入仍可能与 AI 的整条命令拼在一起。手动输入时建议先取消「允许 AI 发送」。共享状态只保留最近 1 MiB 原始接收数据，需要长期留存时用 `serial-ai follow --port COM3 > capture.log`。清空窗口不会清除共享缓冲，停止共享会清除。
- 每个账号可以同时开启多个共享端口。相同名称的端口不能重复注册到同一个远程账号。远程走 Windows OpenSSH 免密连接和 SSH 标准输入输出，不占用旧版 17003 端口。SSH 断开后，已启用的本机共享仍可用，重新勾选远程共享即可。请仅向可信账号授权。

## 安装位置与其他服务器

Windows 安装在 `%LOCALAPPDATA%\SerialTool`，使用应用目录内的 Python 及 pyserial。WSL 源码在 `~/serial-tool`。两端使用同一版 `serial_gui.py`、`serial_share.py`、`serial_ai.py`。WSL 端口由 serial_wsl.py 在后台操作。USB 切换依赖 Windows 上的 `%LOCALAPPDATA%\SerialTool\manual-switch.ps1`。

远程 Linux 服务器需要有 Python 3，配置好 Windows SSH 密钥登录，在该账号下将 `serial_ai.py` 安装为 `~/.local/bin/serial-ai` 并执行 `chmod 700 ~/.local/bin/serial-ai`。在助手的远程目标框填写账号和主机，特殊端口可使用 Windows SSH 配置中的别名。

## 其他启动方式

```bash
~/serial-tool/run.sh --port /dev/ttyUSB0 --baud 115200 --open
~/serial-tool/run.sh --new-window
~/serial-tool/run.sh --wsl-gui
~/serial-tool/switch.sh --legacy
```

- `--new-window` 允许为另一块设备单独开窗口。
- `--wsl-gui` 仅在需要原版 Linux 图形界面时使用。
- `--legacy` 保留原有的 17003 独占转发。使用前先关闭相同串口的共享助手。详见源码包内的《切换器使用说明》。
- 旧快捷键不变。Ctrl+O 开关串口，Ctrl+S 保存日志，Ctrl+L 清屏。文本发送默认 CRLF，HEX 默认原样发送。

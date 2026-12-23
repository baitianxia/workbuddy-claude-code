# WorkBuddy × Claude Code

在 WorkBuddy 主聊天框中与本机 Claude Code 会话交互。WorkBuddy 显示回答、选择卡和审批卡，Claude Code 处理会话和工具调用。Windows 版复用现有 CLI，无需安装 Ollama。

## 下载试用包

| 系统 | 安装包 | 说明 |
| --- | --- | --- |
| Windows 10 / 11 x64 | [Windows 46 试用包](packages/WorkBuddy-ClaudeCode-Windows-x64-46.zip) | [安装、诊断与卸载](windows/先读我.txt) |
| macOS | [macOS 41 试用包](packages/WorkBuddy-18468-终端测试版.zip) | [使用说明](macos/使用说明.md) |

点击上方对应的 ZIP，再选择 **Download raw file**。安装包不含模型权重、登录凭据或会话记录。[SHA256SUMS](packages/SHA256SUMS) 可用于核对下载文件。

## 在 Windows 上开始

1. 完整解压，用普通用户双击 `01-Setup.cmd`。安装器检查 Git for Windows 和 Claude Code，支持原生、WinGet 和 npm 全局安装。未自动识别时可选 1 指定已有的 `claude.exe`。
2. 首次配置时打开中文面板。看到「就绪」后，在 WorkBuddy 的模型设置里添加自定义模型，打开工具调用。
3. 从面板复制以下连接参数。密钥只粘贴到 API Key 栏。
4. 在 WorkBuddy 新建任务，选中 `claude-code-cards`。普通聊天可直接开始。要处理文件，在输入框左下角点「选择分组」→「选择本地文件夹」。
5. 发送「桥接状态」核对目录。发送「连接项目」，在授权卡上确认路径并选择「只读」或「逐次审批」。也可以在首次提问时按提示授权。

| 设置 | 填写内容 |
| --- | --- |
| 协议 | OpenAI 兼容 Chat Completions |
| 接口地址 | `http://127.0.0.1:18468/v1/chat/completions` |
| 仅要求 Base URL 时 | `http://127.0.0.1:18468/v1` |
| 模型 ID | `claude-code-cards` |
| Windows API Key | 控制面板的「连接密钥」 |

`claude-code-cards` 是 WorkBuddy 连接本机桥接的 ID。实际模型由 Claude Code 按当前用户设置决定。聊天、已授权的内容和工具结果可能发送到配置的服务商并产生费用。若依赖临时的终端环境变量，请从同一窗口启动桥接。

升级时请先从旧面板点击「退出」（44 及更早版本直接关闭窗口），无需先卸载。将新包完整解压到新目录，用原账号运行 `01-Setup.cmd`。已有本地测试版用户请新建 WorkBuddy 任务。新版隔离旧的本地测试数据。2.1.77 兼容模式按工作目录保存会话，保留工具审批和项目授权，关闭用户 hooks，不加载额外扩展或子代理。其他版本仍要求支持安全模式和权限握手。

图片与文字层 PDF 组件随包提供，支持标准 x64 CPython 3.12、3.13、3.14。安装时校验并解压到用户专用目录，无需访问 PyPI。更换 Python 次版本后请从完整解压包重跑安装。

### 工作目录

每个任务跟随 WorkBuddy 选中的本地文件夹。换目录时新建任务即可，桥接不用重启。面板不再选择或创建试用目录。支持当前 Windows 用户目录下的独立文件夹，包括文档目录和空文件夹。请避开共享盘、目录链接和受保护路径。

桥接核对 WorkBuddy 进程、任务和本次请求的文件清单。清单尚未生成或目录为空时，会在本机核对任务记录中的请求号和工作目录。核验失败时不会开放项目权限。已授权的任务如果目录发生变化，桥接会停止本次操作，防止沿用旧授权。

### 后台使用

- 双击 `05-Background.cmd` 直接在后台运行。无需保留 CMD 窗口，重启电脑后要重新启动。
- 点击通知区图标或双击 `02-Start.cmd` 打开面板。点击 × 只隐藏面板，服务和审批流程继续运行。
- 「停止」释放端口。「退出」同时关闭后台进程。诊断前先停止服务，再运行 `03-Check.cmd`。升级或用 `04-Rollback.cmd` 回退前请先退出。

### 卸载 Windows 桥接

从解压包或 `%LOCALAPPDATA%\WBClaude` 双击 `06-Uninstall.cmd`。先完成正在运行的任务。选择模式后按 Y 确认，桥接会退出。直接回车可取消。

- **1 普通卸载** 删除程序、历史版本和专用附件组件，保留连接密钥、CLI 路径设置和桥接会话。重装后可复用。若以后要清除保留数据，可从完整解压包再次运行卸载程序。
- **2 彻底卸载** 同时删除上述桥接数据。重装后需要重新复制连接密钥。

两种模式均保留个人项目、旧试用目录、WorkBuddy 及其模型配置、Claude Code 及其原生历史、Git 和 Python。旧版后台不支持自动退出时，请先在旧面板点「退出」。

## 在 macOS 上开始

准备好 Python 3、Claude Code、Ollama 以及本机 Qwen2.5 模型，解压 macOS 试用包。默认使用 14B。运行以下命令使用 7B。

```sh
./outputs/workbuddy-18468.command --7b --check
./outputs/workbuddy-18468.command --7b
```

在 WorkBuddy 中使用相同的接口地址和模型 ID。macOS 默认验收入口使用本机测试标识 `wb-local`。请勿把本机端口暴露给其他设备。需要显式绑定项目时，按启动器的 `--project` 提示使用独立的本机密钥。

## 交互与权限

- 发送「命令」浏览功能，发送「命令 /mo」查看匹配选项。Windows 发送「模型状态」查看 CLI 回执。macOS 试用版可用「切换模型」选择本地模型。
- 发送「任务进度」「工具详情」或「上下文详情」查看当前任务。发送「实时对话」加上问题试用插话。
- 默认先试「仅对话」或「只读」。仅对可信项目启用「逐次审批」。批准终端命令会允许整条命令及其子进程运行，可能访问项目外文件或联网。
- 本机模型通过文字提取、OCR 和简单图形识别处理附件，无法理解任意照片。两款 Qwen2.5 模型不支持 Claude 的原生 effort 参数。

## 验证范围

macOS 版在 WorkBuddy 主聊天框中用 7B 和 14B 测过。Windows 自动测试覆盖安装包、权限、已有程序识别、离线附件、后台运行、目录和审批隔离、安装中断重试及两种卸载。目录测试使用临时任务记录和模拟的客户端身份。在隔离账号内用真实 Claude Code 2.1.77 和 2.1.278 连接本机模拟接口验证对话与恢复。连接自检不请求推理。仍需在目标电脑上确认 WorkBuddy 主聊天框、签名识别和审批。

源码按平台放在 [windows](windows) 和 [macos](macos)。Windows 的安装清单逐字节校验文件，修改源码后在仓库根目录运行 `python -B tools/package_windows.py` 更新清单和试用包，用 `python -B -m unittest discover -s tests` 测试权限检查和安装流程。macOS 版可在 `macos` 目录运行 `python3 -B work/native41/check_all.py` 复查离线测试。

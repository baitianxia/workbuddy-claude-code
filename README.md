# WorkBuddy × Claude Code

在 WorkBuddy 主聊天框中与本机 Claude Code 会话交互。WorkBuddy 显示回答、选择卡和审批卡，Claude Code 处理会话和工具调用，Ollama 提供本机 Qwen2.5 7B 或 14B 模型。

## 下载试用包

| 系统 | 安装包 | 说明 |
| --- | --- | --- |
| Windows 10 / 11 x64 | [Windows 43 试用包](packages/WorkBuddy-ClaudeCode-Windows-x64-43.zip) | [安装、诊断与回退](windows/先读我.txt) |
| macOS | [macOS 41 试用包](packages/WorkBuddy-18468-终端测试版.zip) | [使用说明](macos/使用说明.md) |

点击上方对应的 ZIP，再选择 **Download raw file**。安装包不含模型权重、登录凭据或会话记录。[SHA256SUMS](packages/SHA256SUMS) 可用于核对下载文件。

## 在 Windows 上开始

1. 完整解压，用普通用户双击 `01-Setup.cmd`。按提示安装缺少的依赖。首次试用推荐 7B。
2. 保持中文控制面板开启。看到「就绪」后，在 WorkBuddy 的模型设置里添加自定义模型，打开工具调用。
3. 从面板复制以下连接参数。密钥只粘贴到 API Key 栏。
4. 在 WorkBuddy 新建任务，打开面板中的试用目录，选中 `claude-code-cards`，发送「桥接状态」。发送「连接项目」，选择「只读」，再发送「附件 wb-trial.txt#L1 只返回这一行」。核对审批卡后允许本次，回复中应包含 `WB-WIN-18468`。

| 设置 | 填写内容 |
| --- | --- |
| 协议 | OpenAI 兼容 Chat Completions |
| 接口地址 | `http://127.0.0.1:18468/v1/chat/completions` |
| 仅要求 Base URL 时 | `http://127.0.0.1:18468/v1` |
| 模型 ID | `claude-code-cards` |
| Windows API Key | 控制面板的「连接密钥」 |

第 42 版若在校验安装包时提示权限错误，请将第 43 版解压到新目录，再用原账号双击 `01-Setup.cmd`。无需卸载或修改权限。首次安装未完成也能从解压目录运行 `03-Check.cmd`，检查安装包和文件读写权限。

以后双击 `02-Start.cmd`。如需诊断，先停服务再运行 `03-Check.cmd`。升级后可用 `04-Rollback.cmd` 切回上一个已安装版本。

## 在 macOS 上开始

准备好 Python 3、Claude Code、Ollama 以及本机 Qwen2.5 模型，解压 macOS 试用包。默认使用 14B。运行以下命令使用 7B。

```sh
./outputs/workbuddy-18468.command --7b --check
./outputs/workbuddy-18468.command --7b
```

在 WorkBuddy 中使用相同的接口地址和模型 ID。macOS 默认验收入口使用本机测试标识 `wb-local`。请勿把本机端口暴露给其他设备。需要显式绑定项目时，按启动器的 `--project` 提示使用独立的本机密钥。

## 交互与权限

- 发送「命令」浏览功能，发送「命令 /mo」查看匹配选项。发送「切换模型」选择已安装的模型。
- 发送「任务进度」「工具详情」或「上下文详情」查看当前任务。发送「实时对话」加上问题试用插话。
- 默认先试「仅对话」或「只读」。仅对可信项目启用「逐次审批」。批准终端命令会允许整条命令及其子进程运行，可能访问项目外文件或联网。
- 本机模型通过文字提取、OCR 和简单图形识别处理附件，无法理解任意照片。两款 Qwen2.5 模型不支持 Claude 的原生 effort 参数。

## 验证范围

macOS 版在 WorkBuddy 主聊天框中用 7B 和 14B 测过。Windows 版在 Mac 上完成了跨平台回归和解压后模拟安装。真实双轮推理复用了 Mac 已运行的 Ollama。Windows 原生安装、进程和签名校验、界面与审批仍需在 Windows 电脑上实测。

源码按平台放在 [windows](windows) 和 [macos](macos)。Windows 的安装清单逐字节校验文件，修改源码后在仓库根目录运行 `python -B tools/package_windows.py` 更新清单和试用包，用 `python -B -m unittest discover -s tests` 测试权限检查和安装流程。macOS 版可在 `macos` 目录运行 `python3 -B work/native41/check_all.py` 复查离线测试。

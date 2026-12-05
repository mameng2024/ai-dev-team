# 做成 Mac App（双击打开）

不上架 Mac App Store：上架必须运行在沙盒里，而 AI Dev Team 要调用 git、OpenCode、swift，
还要改你的代码仓库，这些沙盒都不允许。App 用下面的脚本在你自己的 Mac 上生成。
本机生成的 App 不会被 Gatekeeper 拦下。

## 一条命令出 dmg

```bash
./packaging/desktop/build_dmg.sh
```

脚本按顺序做完全部步骤，不需要事先装任何东西（Python 3.12+ 除外）：

1. 找到可用的 Python 3.12+，在项目里建 `.venv`（已有就复用，坏了就重建）。
2. 安装运行时依赖和 PyInstaller。
3. 用 PyInstaller 打包，Python 和依赖都放进 App 里。
4. 生成 dmg（含「应用程序」快捷方式）。
5. 运行包内 App 的自检（`--smoke`），失败就直接报错退出。
6. 检查 app 和 dmg 确实生成，打印路径和大小。

产物：

```
dist/AI Dev Team.app
dist/AI-Dev-Team-<版本>-macos-<架构>.dmg
```

生成的 dmg 是自包含的：拷到别的 Mac 上，打开、拖进「应用程序」即可，那台机器
不需要 Python，也不用再跑脚本。

- 只能在同架构的 Mac 上用：Apple Silicon 编出的 dmg（`arm64`）在 Intel Mac 上打不开。
- 没有签名：在自己这台 Mac 上编出的直接能开。从别处下载或拷来的，第一次打开会被拦下，
  到「系统设置 → 隐私与安全性」底部点「仍要打开」（较新的 macOS 已不支持右键「打开」绕过）。
  也可以在终端运行 `xattr -dr com.apple.quarantine "/Applications/AI Dev Team.app"`。

选项：

- `--no-smoke`：跳过自检，快一点。
- `--fresh`：删掉 `.venv` 从零开始。
- `--open`：完成后打开 `dist` 文件夹。
- `PYTHON=/path/to/python3.12 ./packaging/desktop/build_dmg.sh`：指定解释器。

PyInstaller 不能交叉编译：要出 Intel 版就在 Intel Mac 上跑，Apple Silicon 版就在
Apple Silicon 上跑。CI（`.github/workflows/desktop.yml`）也是这么做的。

## 第一次

```bash
cd ~/Downloads/ai-dev-team            # 解压后的文件夹
./packaging/macos/build_app.sh --install
```

脚本会做这些事：
1. 找到 Python 3.12+。没有的话先运行 `brew install python@3.12`。
2. 在 `~/Library/Application Support/AI Dev Team/` 建立独立的运行环境。模型配置、数据库也放在这里。
3. 记下你终端里的 PATH，以及 opencode、git、swift 的位置。双击打开的 App 默认找不到它们。
4. 生成 `dist/AI Dev Team.app`。加了 `--install` 会顺便复制到「应用程序」文件夹。

然后在启动台或「应用程序」里双击 **AI Dev Team**，浏览器会打开统一页面：
- **项目与运行**：添加项目（可以点「选择…」用访达选文件夹），写需求，预览或保存规划，
  试运行或正式开发，处理合并队列。右侧是操作记录和实时日志，可以停止。
- **看板**：任务状态、事件、模型用量；「模型调用记录」里点一行看每次调用的完整输入和输出（点任务行只看该任务）。
- **模型设置**：每个 Agent 的模型、备用模型、API Key、测试按钮。

再次双击会回到同一个页面，不会重复启动。点右上角「退出」会关掉后台服务。

## 两种装法

| | `build_dmg.sh` | `build_app.sh` |
|---|---|---|
| 运行环境 | 打进 App 里 | 放在 `~/Library/Application Support/AI Dev Team/` |
| 别的 Mac 能否直接用 | 能，拖进「应用程序」即可 | 不能，那台 Mac 要先跑一次脚本 |
| 体积 | 大（约 170MB） | 小 |
| 适合 | 发给别人、备份一份能直接用的 | 自己开发、改代码后重装 |

## 更新

用 `build_dmg.sh` 出的版本：直接换上新的 App。
用 `build_app.sh --install` 出的版本：下载新版本后，在新文件夹里再运行一次
`./packaging/macos/build_app.sh --install`。模型设置、Key、项目和任务都会保留。

## 可选

- `build_app.sh --dmg`：生成 `dist/AI-Dev-Team-<版本>.dmg`（环境在外面那种）。
- `build_app.sh --sign "Developer ID Application: 你的名字 (TEAMID)"`：有 Apple 开发者账号时
  可以签名，之后再用 `xcrun notarytool` 公证，别人打开时就不会看到警告。
  `build_dmg.sh` 出的包同理：签名要在 `build.py` 之后、`hdiutil` 之前做。

## 出问题时

- 日志：`~/Library/Application Support/AI Dev Team/server.log`
- 页面提示找不到 OpenCode：装好 OpenCode 后再运行一次 build_app.sh。
- 想完全重来：退出 App，删除 `~/Library/Application Support/AI Dev Team/venv`，再运行 build_app.sh。
  API Key 和 worktree 都在 `~/.ai-dev-team`，不受影响。

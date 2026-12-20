# 通过源码部署 AstrBot

> [!WARNING]
> 你正在直接通过源码来部署本项目，该教程需要您具有一定的技术基础。
>
> 以下教程默认您的设备上已经安装 Python，并且版本 `>=3.12`

## 下载/克隆仓库

如果你的电脑上安装了 `git`，你可以通过以下命令来下载源码：

```bash
git clone https://github.com/AstrBotDevs/AstrBot
# 上面的代码默认会拉取最新的提交的源码，如果你需要拉取最新稳定发行版本的源码，可以使用以下命令：
# git clone --depth=1 --branch $(git ls-remote --tags --sort='-v:refname' https://github.com/AstrBotDevs/AstrBot.git | head -n1 | awk -F/ '{print $3}') https://github.com/AstrBotDevs/AstrBot.git
cd AstrBot
```

如果你没有安装 `git`，请先下载安装。

或者，直接从 GitHub 上下载源码解压：

![image](https://files.astrbot.app/docs/source/images/cli/image.png)

## 安装依赖并运行

::: details 【🥳推荐】使用 `uv` 管理依赖

> 如果没安装 `uv`，请参考 [Installing uv](https://docs.astral.sh/uv/getting-started/installation/) 安装。

2. 在终端执行(AstrBot 目录下)
```bash
uv sync
uv run main.py
```

如果您安装了一些插件，建议后续启动附上 `--no-sync` 参数，以避免插件依赖库被重复安装。我们正在努力解决这个问题，敬请期待。

```bash
uv run --no-sync main.py
```
:::

::: details Python 内置 venv 安装依赖

在 AstrBot 源码目录下，使用终端运行以下命令：

> 如果是 Windows，直接下载源码解压的，请打开解压的文件夹，在地址栏输入：
> ![image](https://files.astrbot.app/docs/source/images/cli/image-1.png)

```bash
python3 -m venv ./venv
```

> 也可能是 `python` 而不是 `python3`
 
以上步骤会创建一个虚拟环境并激活（以免打乱您设备本地的 Python 环境）。

接下来，通过以下命令安装依赖文件，这可能需要花费一些时间：

Mac/Linux/WSL 执行：

```bash
source venv/bin/activate
python -m pip install -r requirements.txt -i https://mirrors.tuna.tsinghua.edu.cn/pypi/web/simple
python main.py
```

Windows 执行:

```bash
venv\Scripts\activate
python -m pip install -r requirements.txt -i https://mirrors.tuna.tsinghua.edu.cn/pypi/web/simple
python main.py
```
:::


## 🎉 大功告成！

如果一切顺利，你会看到 AstrBot 打印出的日志。

如果没有报错，你会看到一条日志显示类似 `🌈 管理面板已启动，可访问` 并附带了几条链接。打开其中一个链接即可访问 AstrBot 管理面板。链接是 `http://localhost:6185`。

> [!TIP]
> 如果你正在服务器上部署 AstrBot，需要将 `localhost` 替换为你的服务器 IP 地址。
>
> 首次登录请使用启动日志中打印的随机初始密码（用户名通常为 `astrbot`）。登录后请立即修改密码。


接下来，你需要部署任何一个消息平台，才能够实现在消息平台上使用 AstrBot。

## PTC

程序化工具调用（PTC）使用 `mini-racer` 随附的 V8。源码安装请在项目根目录运行 `uv sync`，或在运行 AstrBot 的环境中运行 `python -m pip install -r requirements.txt`。安装阶段需要取得依赖。首次执行 `run_code` 时才启动 V8 子进程，无需再下载引擎。关闭 PTC 后普通文件读取不启动 V8。

[mini-racer 0.14.1 的预编译包](https://pypi.org/project/mini-racer/0.14.1/#files)覆盖 Windows、macOS 和 Linux 的 x86-64 与 ARM64。Linux 包要求 glibc 2.27+ 或 musl 1.2+。请按 Python 解释器的架构选择，其他 AstrBot 依赖和桌面安装包也须支持该平台。

### 验证首次读取

在对应版本的源码根目录执行以下命令。测试使用离线 Provider 和临时工作区，不需要模型密钥，不改动现有配置。应依次看到普通读取、`run_code`、普通读取三条 `PASS`。

```bash
uv run --offline --no-sync python -m scripts.smoke_ptc
```

验证已安装的 wheel 时，将 `scripts/smoke_ptc.py` 复制到源码目录之外，用安装 AstrBot 的 Python 执行它。检查输出的 AstrBot 路径，避免误测本地源码。

- 若看不到 `run_code`，检查是否使用本地 Agent Runner、选择 Full 或工具发现、开启 PTC，并确认本次请求至少有一个获准的 PTC 工具。
- 若出现 `mini-racer is unavailable`，用同一解释器运行 `python -c "import py_mini_racer; print(py_mini_racer.__file__)"`。缺包时重新同步项目依赖。若子进程意外退出，请检查平台架构、原生库和子进程启动权限。镜像或桌面版请更新对应发行包。在修复前，手动关闭 PTC 可恢复普通工具入口。

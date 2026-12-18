# ChatUI 工作台后端迁入内核

ChatUI 工作台的文件、文档、评审注释、终端、顺便问问（btw）与 Git 功能原由 SPCode 插件提供。项目加载、目录规范和 Git 工作树已由内核管理，工作台后端继续留在插件会让工作区状态、权限和界面依赖分散在两边维护。因此决定把这些后端全部迁入内核，由 Dashboard 直接调用核心接口，SPCode 插件删除对应路由与实现，采用同步升级的硬切换，不保留让位兼容层。

迁移后 SPCode 继续提供 LLM 工具（`code_check`、`code_format`、`code_crap`、`es_search`、`todo_manage`、`astrbot_file_compare`）、代码检查/格式化操作条与 `operation-progress`、codegraph、vivado 和统计。插件未启用时，ChatUI 隐藏代码检查与格式化按钮。

## 迁移范围

- 文件与文档：`file-browser`、`file-binary`、`file-search`、`file-name-search`、`file-write`、`file-rename`、`docs` CRUD、`file-remove`、`host-file-manage`、`host-file-write`。这些接口不要求工作区属于 Git 仓库，普通目录项目与独立会话工作区同样可用。`file-remove/restore` 旧核心回退端点随切换删除；删除撤销继续由核心 `POST /chat/file-changes/restore-removed` 按确切删除记录处理。
- 评审注释：将助手回复中 `::code-comment` 指令的解析与指引注入迁入内核，沿用现有的 `assistant_file_comments` 消息 part 管线。
- 终端页：`terminal/start`、`stream`、`input`、`interrupt`、`stop`、`status` 及持久终端会话。终端页使用独立的交互式 Shell 会话管理器，不与 Agent 的 Shell 会话工具共用实例。
- `btw`：迁入内核作为统一的会话内一次性模型请求端点，Dashboard 各处改调核心接口。
- Git：全部 Git 工作台接口，包括状态、diff、日志、提交、暂存、分支、合并、冲突处理、远程、拉取、推送、stash、标签、统计、导出、初始化和 `file-restore`、`file-discard-hunk`。
- 切换方式：Dashboard 改调核心路由，插件删除对应路由、请求校验与实现。旧插件与新版内核、或新版插件与旧版内核的混用不保证工作台功能可用。

## 权限边界

人工文件操作通过 ChatUI 文件面板直接发起，按账号归属和会话工作区边界授权，不受 Agent 文件访问模式（`/mode`）或 `computer_use_require_admin` 约束。host 文件接口仅管理员可用，保留修订冲突检测与系统回收站语义。

Git 接口按操作类型划分权限：本地 Git 操作允许会话拥有者在自己的工作区内执行，包括普通目录中的仓库初始化；远端 Git 操作仅管理员可执行。远端操作使用宿主机 Git 凭据并访问网络，收紧到管理员与终端页保持一致。

终端页仅管理员可用，与 Agent Shell 工具的 `computer_use_require_admin` 边界一致，普通账号不能借终端页绕过 Agent Shell 限制。

## Git 执行

Git 命令统一通过内核封装执行：优先使用发布包随附的 Git，其次系统 PATH，可通过内核全局配置覆盖 Git 路径（默认空）；子进程不继承 `GIT_*` 环境变量，禁用交互式提示，并按操作类型设置超时。插件原有的 `git_path` 配置废弃。

## 与既有决定的关系

本决定取代 [ADR 0004](0004-bundle-git-worktree-management.md) 中「提交、合并、远程同步等其他 Git 功能暂由 SPCode 提供」的边界，并扩展 [ADR 0007](0007-upgrade-astrbot-and-spcode-together.md) 的第二阶段迁移范围，加入文件工作区后端、评审注释、终端页、`btw` 与 Git。工作区迁移时的同步升级原则继续适用。

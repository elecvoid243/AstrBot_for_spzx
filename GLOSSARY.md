# AstrBot 内核工具语境

AstrBot 内核与 SPCode 插件之间工具迁移讨论中已确认的术语。

## Language

**AstrBot 内核**:
AstrBot 主仓库（`astrbot/` 包）提供的运行时与工具宿主。
_Avoid_: 核心

**内置工具**:
在 `astrbot.core.tools.registry` 用 `@builtin_tool` 注册的 `FunctionTool`；由内核在组装 LLM 请求时直接加入 `req.func_tool`，不受插件 `enabled_tools` 开关控制。
_Avoid_: 核心工具

**迁移**:
把一项工具能力的归属从 SPCode 插件移交给 AstrBot 内核：内核实现并装配为内置工具，插件删除自己的实现、配置与指引。
_Avoid_: 上移

**让位 shim**:
插件启动时探测内核是否已注册同名内置工具，若已注册就跳过自身同名工具注册的兼容层。
_Avoid_: 兼容层

**`astrbot_file_remove`**:
内核内置的文件/目录删除工具（回收站 + 黑名单）。`astrbot_file_remove_tool` 不是工具名，只是旧注释与前端历史列表里的遗留写法。
_Avoid_: astrbot_file_remove_tool

**`todo_manage`**:
按会话管理的 LLM todo 清单工具，单个工具通过 `action` 覆盖 query / create / add / update / delete / clear 六个动作。

# 把文件删除与 todo 管理工具迁入内核

SPCode 的 `astrbot_file_remove` 在 v2.29.3 已由内核提供内置实现，但插件仍保留旧核心回退的 `FileRemoveTool` 与让位 shim；`todo_manage` 则只有插件实现。两者都是会话内代理的核心能力，不应长期分属两侧维护。本决定把两者统一为内核内置工具：内核补上 `todo_manage`，插件删除 `todo_manage` / `todo_list` 的全部实现、配置与指引，并删除 `astrbot_file_remove` 的插件侧回退与让位 shim；按 [ADR 0008](0008-migrate-chatui-workbench-backend-into-core.md) 的同步升级硬切换处理，不保留兼容层。

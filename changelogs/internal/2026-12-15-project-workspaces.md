## Built-in project workspaces and Git worktrees (#216)

Upgrade AstrBot and SPCode together if SPCode is installed. AstrBot now restores project and worktree selections without opening ChatUI. Each run keeps its starting directory. The next run uses any new selection.

| Previous entry | Current action |
| --- | --- |
| SPCode project loader and status | Use the project menu above the composer to load, switch or leave a project. **Projects → +** creates a project without moving the current conversation. |
| Separate by session | Migrates to a managed shared project workspace. Old session files remain in place without merging, overwriting or deletion. Shared and custom projects retain their bindings. |
| SPCode Git sidebar | **Project menu → Session worktree** supports switching, creating, locking, unlocking and removal. The updated sidebar shares those operations. Commits, merges and remote synchronization remain in SPCode. |
| Branch below a reply | In Git projects, administrators can share the checkout or create a separate one. Copying project changes defaults on. Removing the entire worktree when deleting the conversation defaults off and keeps the Git branch. |
| SPCode project commands | On other platforms, administrators use the built-in `/project load`, `/project status` and `/project unload` for each message origin. |
| `/agentsmd init`, `update`, `load`, `unload` | Removed. Maintain `AGENTS.md` manually. Built-in file tools discover directory instructions on demand. |

See [Project workspaces](../../docs/en/use/webui.md#project-workspaces) and [项目工作区](../../docs/zh/use/webui.md#project-workspaces).

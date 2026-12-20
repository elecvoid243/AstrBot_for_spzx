# Agent Runner

The Agent Runner is a component in AstrBot used to execute Agents.

Starting from version v4.7.0, we have migrated three providers—Dify, Coze, and Alibaba Cloud Bailian Application—to the Agent Runner layer, reducing some conflicts with AstrBot's existing features. Rest assured, if you upgrade from an older version to v4.7.0, you don't need to take any action as AstrBot will automatically migrate for you. Later versions also added DeerFlow support as an Agent Runner provider.

AstrBot currently supports five Agent Runners:

- AstrBot Built-in Agent Runner
- Dify Agent Runner
- Coze Agent Runner
- Alibaba Cloud Bailian Application Agent Runner
- DeerFlow Agent Runner

By default, the AstrBot Built-in Agent Runner is the default runner.

## Why Abstract the Agent Runner

In earlier versions, platforms with "built-in Agent capabilities" like Dify, Coze, and Alibaba Cloud Bailian Application were integrated into AstrBot as regular Chat Providers. In practice, we found that they are fundamentally different from traditional Chat Providers that "only handle text completion". Forcing them into the same layer caused many design and usage conflicts. Therefore, starting from v4.7.0, we abstracted them into independent Agent Runners.

From an architectural perspective, you can understand it as:

- Chat Provider is responsible for "talking";
- Agent Runner is responsible for "thinking + doing".

The Agent Runner calls the Chat Provider's interface and, based on the Chat Provider's response, performs multi-turn "perceive → plan → execute action → observe result → re-plan" loops.

A Chat Provider is essentially a `single-turn completion interface`, taking prompt + conversation history + tool list as input and outputting model responses (text, tool call instructions, etc.).

An Agent Runner is typically a `loop` that receives user intent, context, and environment state, makes plans based on strategy/model (Plan), selects and invokes tools (Act), reads results from the environment (Observe), understands the results again, updates internal state, decides the next action, and repeats this process until the task is completed or times out.

![image](https://files.astrbot.app/docs/source/images/use/agent-runner/agent-arch.svg)

Platforms like Dify, Coze, Bailian Application, and DeerFlow have this loop built-in. If you treat them as regular Chat Providers, it will conflict with AstrBot's built-in Agent Runner functionality.

## Usage

AstrBot uses its built-in AI by default. Select a chat model under **Config → AI → Model**, and configure personas, knowledge bases, and tools as needed.

To connect an external application, select the execution mode and enter its connection settings directly in the current configuration profile:

1. Open **Config** in the WebUI sidebar, select the profile to edit, and open **AI**.
2. Click **More actions** (`…`) beside the AI heading, then **Change Execution Mode**.
3. Choose Dify, Coze, Alibaba Cloud Bailian, or DeerFlow, read and check the configuration reset acknowledgement, then click **Use This Mode**.
4. Make sure **Enable AI** is on. Enter the API key, application ID, API endpoint, and other settings shown for that mode. See the integration guides below for the fields.
5. Click **Save Configuration** at the bottom right to apply the changes.

> [!IMPORTANT]
> Switching modes replaces the current execution mode's settings with the new mode's defaults. Switching back requires configuring it again. To preserve the original settings, copy the profile through **Manage Configurations...** before switching.

The current WebUI does not require creating an Agent Runner under **Providers** or selecting a runner provider ID. Each profile stores its own execution mode and connection settings. Use separate profiles when different bots need different applications.

### Programmatic Tool Calling (PTC)

Open the target profile and go to **AI → Advanced → Execution** in the built-in runner. Select **Full schema** or **Tool discovery**, enable **Programmatic Tool Calling (PTC)** and save. PTC defaults to off for new and upgraded profiles. All sessions using the profile share this setting.

![PTC enabled in the execution settings](./ptc.png)

Skills-like loads parameters by top-level tool name and cannot identify calls inside a program. Selecting Skills-like disables the PTC switch. To select Skills-like while PTC is on, turn off PTC first.

**Previous entry → New entry**　Inline PTC card in the chat → select the tool activity summary → expand `run_code` in the reasoning sidebar. After the reply arrives, expand the completed work above it first. On narrow screens, the reasoning panel opens full screen.

The first line shows the tool name, status and elapsed time. The second line shows the description and operation counts. Select either line to expand the card. Switch between **Program output**, **Subcalls**, **JavaScript** and **Arguments**. Subcalls are numbered in submission order. Expand one to inspect its original name, arguments, status, result and images. Select a file next to the activity summary to locate its changes.

Failed and interrupted programs open on **Program output**. Earlier operations may already have taken effect. Before retrying, check their results, especially operations marked **Outcome uncertain**. Subcall details are not automatically sent to the model.

![The reasoning sidebar shows run_code status and program output beside the tool activity summary](./ptc-trace.png)

#### Process files in batches

With the local computer environment enabled, try asking the Agent “Search five log files for errors in batches. Show me only the count and the first, middle and last examples. Write the counts by module to a report and read it back to verify it.” You don't need to write JavaScript.

The model submits a description and JavaScript through `run_code`. The program can search with `tools.grep`, read with `tools.read_file` and narrow each batch if the search result reports `truncated`. The model receives ordinary output via `console.log` and `return`. AstrBot also reports directory instructions, confirmation requests and failures.

| Environment | Tools the program can call when available |
| --- | --- |
| Local and sandbox | `shell`, `grep`, `read_file`, plus either `apply_patch` or both `write_file` and `edit_file`, depending on file editing mode |
| Local only | `shell_session`, `python`, `remove_file` |
| Sandbox only | `ipython`, `upload_file`, `download_file` |

With PTC enabled, the model can only use these tools through a program. AstrBot hides `run_code` when the current Agent has no eligible tools. Other tools, including user plugins and MCP tools, keep their usual calling mode. Each subcall checks permissions and can use a matching session grant. An eligible subcall can also [request extra access](#file-access-approval-in-chatui).

ChatUI marks `run_code` as **Interrupted** when the Agent must review directory instructions before writing or a destructive operation needs your confirmation. Open **Program output** to see why. The blocked operation and later queued calls do not run. Earlier changes remain in effect.

#### Limits and recovery

- Each program can issue 128 subcalls, including invalid, failed and queued calls. The 129th stops the program. Reads and searches share four parallel slots. Other operations run exclusively in submission order.
- The overall timeout defaults to 120 seconds. The model can extend it to 600 seconds using `timeout_ms`. Each tool keeps its own timeout. Returning with queued or running subcalls fails the program. A background shell can keep running after returning a session ID. Check its status and exit code.
- JavaScript cannot directly access files, connect to the network or launch processes. The V8 heap limit is 128 MiB. Total worker memory can be higher. Binary buffers and WebAssembly are unavailable.
- Programs can store records in `state` for a later call in the same Agent run. The entire object must fit within 16 MiB of UTF-8 JSON. Only successful programs commit changes. Local variables expire after each call. Each Agent, including each subagent, has separate state that clears when its run ends.
- After reading images or generating them with Python, the program selects images for the model with `emit_image(ref)`. References come from the tool result's `images` array and can be saved in `state`. They work only within the same Agent run. File paths cannot substitute for references.

**Check actual changes after a failure.** If the sixth edit fails, the first five may already be on disk. Even after a V8 crash, the next call restores only the last committed state. AstrBot neither replays the program nor rolls back external actions automatically. Reopen the history to review diffs and undo eligible changes. Each subcall keeps up to 64 KiB of result text in history, retaining the start and end with a truncation notice. Diffs, undo data and image attachments are saved separately.

### File access approval in ChatUI

With local execution on Windows, you can approve an Agent operation that needs write access beyond the current file access mode. Sign in to ChatUI on the instance running the tool. You must own the session and still be a Dashboard administrator. Chat messages, API keys and remote replies cannot grant permission.

#### Review a request

**Previous entry → New entry**　Below the requesting message → above the input in the corresponding chat. **File access approval** stays above the input as you scroll through earlier messages. For long or multiple requests, scroll within the approval area to reach the buttons. After a decision, the request leaves this area. Find the decision and execution result under the original message.

1. Open the chat sidebar and look for a session with a pale amber highlight and a dot. A collapsed project shows the dot next to its name. A side chat request also marks its parent session. Open the relevant side chat to review the request above its own input.
2. Check the agent, current mode, target and reason in the pale yellow approval bar above the input. Built-in file tools ask automatically before writing. For Shell and Python, the Agent must specify the scope and reason.
3. Select **Details** to review the working directory, diff or complete command or code and arguments. Check the actual scope even if the reason mentions just one file. For a patch, check every path, including both ends of a move. The entire patch waits for approval of all required changes.
4. Choose **Allow once**, **Allow for this session**, or **Deny**. Requests eligible for reuse and not requesting full access show **Allow for this session**; hover to review what can be reused before granting access. Requests that only allow a single run show **Allow once** and **Deny**.

Both approval options preserve the existing mode and allowlist. After a denial, the Agent can continue other permitted work. Check the decision and execution result separately. For a started Shell command, check its output and exit code.

![The approval bar above the input shows a report edit request and the approval buttons in read-only mode](./file-approval.png)

Each request stays open for up to 30 minutes. Reopen the session after refreshing, leaving the page or reconnecting to handle pending requests. Only the first valid decision across all pages counts. You cannot approve an old request after expiry, task cancellation or an AstrBot restart.

#### Choose a scope

| Operation | What approval allows |
| --- | --- |
| Create, edit or apply an ordinary patch | A session grant covers the same operation on the same files that needed approval. Later edits to `report.md` may change its content. Deleting it, editing another file or overwriting an existing file instead of creating one requires a new check. |
| Delete, move, perform a destructive overwrite or roll back | Once only. Directory instructions, destructive action confirmation and tool restrictions still apply. |
| Add writable directories for Shell or Python | The process retains its existing access and can write and delete throughout the listed trees. Approving a parent also makes any workspace inside it writable. Reuse requires the same tool, working directory, complete command or code, environment, timeout, other arguments and writable trees. A referenced script can change even when the command stays the same. |
| Full access for Shell or Python | Once only. The process and its children can write outside the Windows ACL sandbox with AstrBot’s existing system permissions. This does not grant Windows administrator privileges. |

**No time limit** means a Shell command may keep running even with **Allow once**. You can inspect output, interrupt or terminate a background Shell started with extra permissions. It cannot accept further input. A failed command may already have written files. Check the results before retrying.

#### View and revoke session grants

In the main chat composer, click the current mode (for example, **Read-only mode**). Under **File access mode → Session grants**, find the entry and click **Revoke**. In a side chat, **Session grants** appears above the input only when grants exist. It manages only that side chat’s grants. Side chats follow the main session’s mode and allowlist but keep separate grants. Branched sessions do not inherit grants. The main agent and eligible subagents in the same session can share matching grants.

![Edit grant and Revoke button in the file access mode menu](./file-grants.png)

Revoking a grant or tightening permissions blocks new calls using that access and attempts to stop dependent process trees. If cleanup or termination is unconfirmed, check running processes and directory permissions. Existing writes remain. Switching projects or worktrees alone invalidates pending requests and session grants while running processes continue in the original directory. Changes to mode, allowlist, ownership or approval eligibility, archiving or deleting a session and restarting AstrBot also invalidate relevant grants. Switching back does not restore them.

#### Continue after a PTC request

Select **Details** to check the `run_code` subcall number and tool name. If the sixth edit requests access, the first five completed writes remain. The program ends before the wait, drops the seventh and later queued calls and discards uncommitted `state` changes. Approval rechecks and runs only the sixth operation once. Denial skips it. The tool’s own time limit starts when execution begins, independently of the wait and the program’s remaining time. The Agent receives the decision and actual result. Ask it to verify the files before scheduling remaining work. The program does not resume or replay automatically.

This flow leaves plugins, MCP, remote sandboxes and manual workbench file operations, Git and terminal permissions unchanged.

## Integration Guides

- [Dify](../providers/agent-runners/dify.md)
- [Coze](../providers/agent-runners/coze.md)
- [Alibaba Cloud Bailian Application](../providers/agent-runners/dashscope.md)
- [DeerFlow](../providers/agent-runners/deerflow.md)

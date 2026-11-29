# Agent Handoff and SubAgent

SubAgent Orchestration is an advanced agent organization method provided by AstrBot. It allows you to decompose complex tasks into multiple specialized SubAgents, reducing the Main Agent's prompt length and improving task execution success rates.

v4.14.0 introduced this feature, which is currently an **experimental feature** and not yet stable.

![](https://files.astrbot.app/docs/source/images/subagent/image.png)

## Motivation

In traditional architectures, all tools are directly mounted on the Main Agent. When there are many tools, several issues arise:
1. **Prompt Bloat**: The Main Agent must include descriptions for all tools in its System Prompt, consuming excessive context.
2. **Execution Errors**: With a large number of tools, the LLM may confuse tool purposes or generate incorrect parameters.
3. **Complexity**: The Main Agent is overburdened with both conversation and the organization/invocation of numerous tools.

With SubAgent Orchestration, the Main Agent can interact with users, use its own tools, and delegate tasks to specialized SubAgents.

## How It Works

1. **Main Agent Delegation**: When SubAgent mode is enabled, the Main Agent can delegate through `transfer_to_subagent` alongside its own tools. Enabling the option to deduplicate Main LLM tools hides tools that overlap with those of SubAgents.
2. **Task Handoff**: When the Main Agent determines a task needs execution, it passes the subagent name and task description to the delegation tool.
3. **SubAgent Execution**: The SubAgent receives the task, performs operations using its assigned tools, and returns the organized results to the Main Agent.
4. **Feedback**: The Main Agent receives the results and continues the conversation with the user.

![](https://files.astrbot.app/docs/source/images/subagent/1.png)

## Configuration

In the AstrBot WebUI, expand **More Features** in the left navigation bar and click **SubAgents** (`/subagent`).

You can also open **Config**, select a profile, and click **Subagent Orchestration** at the top of the page. The orchestration page opens with that profile selected. Click **Back to Configuration** to open the currently selected profile.

![Subagent Orchestration shortcut in the profile toolbar](/images/config-subagent-link-en.jpg)

### 1. Enable SubAgent Mode

Select a configuration profile at the top of the page and enable SubAgent Orchestration for it. Maintain the shared static catalogue under **Default profile** and use **Static subagents for this profile** to select available entries for each profile. Unavailable selections show a reason and can be removed. Dynamic creation, limits, timeouts, the default model, and tool policies are saved with the selected profile.

An upgrade copies the previous global policy into existing profiles once. Later changes to the default profile affect only conversations that use it. Switching a conversation's profile lets running subagents keep their starting model and timeout. Subsequent tool calls use current permissions.

![Subagent policy in the default profile](/images/subagent-profile-en.jpg)

Exporting a profile from the WebUI includes its subagent policy and the static definitions it selects. During import, AstrBot merges those definitions into the destination's shared catalogue. If a local definition with the same name or ID differs, AstrBot assigns the imported definition an available name or ID and updates the imported profile's references. Referenced personas and models must be available on the destination instance.

The former **Orchestration mode → DAG orchestration** option has been removed. Existing DAG settings no longer enable DAG; subagents use the default delegation mode.

### Context for each delegation

The previous **Context inheritance mode** setting has been removed. The main Agent chooses the context mode each time it calls `transfer_to_subagent`.

- **Normal (`normal`)** is the default. The subagent starts with its own role instructions and tools, the current task, and explicitly supplied attachments. A new delegation to the same subagent also starts fresh. Use this mode for independent review.
- **Fork (`fork`)** is for work that needs the main Agent's prior discussion or investigation. AstrBot checks the provider, model, tools, and available context space and falls back to normal when needed.

Open the configuration snapshot on the subagent card to see the effective mode. When a fallback occurs, the snapshot also shows the requested mode and the reason. Follow-ups to the same invocation continue with that run's context.

### 2. Create a SubAgent

Click the "Add SubAgent" button:

- **Agent Name**: Pass this name as the `name` argument when delegating to the subagent. Use lowercase and underscores.
- **Select Persona**: Choose a preset Persona, which defines the SubAgent's basic character, behavioral guidance, and the Tools collection it can use. You can create and manage Personas on the "Persona" page.
- **Description for Main LLM**: This description tells the Main Agent what this SubAgent is good at, ensuring accurate delegation.
- **Tools**: The SubAgent inherits its selected Persona’s tools. Edit the Persona’s tool selection on the **Persona** page.
- **Provider Override (Optional)**: You can specify different model providers for specific SubAgents. For example, the Main Agent could use GPT-4o, while a simple query SubAgent uses GPT-4o-mini to save costs.

After configuring the agents, click `Save` on the page.

### MCP tool policy for dynamic subagents

Under **Dynamic Subagent Settings**, use **Tool Strategy** to configure MCP servers in the blacklist or inherent list. Tools from a blacklisted server are not assigned to dynamic subagents. Tools from an inherent server are automatically assigned, even if the main Agent does not specify them. The tool and MCP blacklists take precedence over inherent lists.

Enabled MCP servers and running plugin-provided MCP servers appear among the choices. Disabling a server or temporarily disconnecting it does not remove its saved policy; the policy applies to its tools again when the server becomes available. Click `Save` after making changes.

## Best Practices

- **Single Responsibility**: Each SubAgent should handle one category of related tasks (e.g., search, file processing, smart home control).
- **Clear Descriptions**: Descriptions for the Main Agent should be concise and highlight the SubAgent's core capabilities.
- **Layered Management**: For extremely complex tasks, consider multi-level delegation if necessary.

## Known Issues

SubAgent orchestration is currently an **experimental feature** and not yet stable.

- Skills of personas cannot be isolated at this time.

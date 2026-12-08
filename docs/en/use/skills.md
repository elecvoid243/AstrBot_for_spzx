# Anthropic Skills

Anthropic's Agent Skills are a modular extension standard designed to turn Claude from a "general-purpose chatbot" into a "task executor" with domain-specific expertise. A Skill is a structured folder containing instructions, scripts, metadata, and reference resources. It is more than just a prompt—it functions like a specialized "operation manual" that is dynamically loaded only when the Agent needs to perform a specific task. A Tool is the model's concrete interface for interacting with the outside world (APIs/functions), while a Skill standardizes the combination of instructions, templates, and tools into a reusable task execution guide. Traditional Tools require all API definitions to be injected into the prompt at conversation start. If there are more than 50 tools, tens of thousands of tokens can be consumed before any conversation begins, making responses slower and costlier.

Support for Anthropic Skills was introduced in AstrBot starting from v4.13.0, allowing users to easily integrate and use various predefined skill modules to improve the Agent's performance on specific tasks.

## Key Features

- Progressive Disclosure: The model initially loads only skill names and short descriptions. Detailed `SKILL.md` instructions are loaded only when a task matches, saving context window space and reducing cost.
- Highly Reusable: Skills can be used across different Claude API projects, Claude Code, or Claude.ai.
- Executable Capability: Skills can include executable code scripts that, together with Anthropic's code execution environment, can directly generate or process files.

## Uploading Skills to AstrBot

Open the AstrBot admin panel, go to `Extensions → Skills` (`/extension/skills`), and click `Upload Skills`.

You can upload Skills with the following requirements:

1. The upload must be a `.zip` archive.
2. After extraction, it can contain one or more Skill folders. The Skill name comes from the `name` field in `SKILL.md`, or the folder name when that field is absent.
3. Each Skill folder must include a file named exactly `SKILL.md`. The filename is case-sensitive. Its contents should preferably follow the Anthropic Skills specification. You can refer to Anthropic's documentation: https://code.claude.com/docs/en/skills

Skill frontmatter can declare a `name` and an optional `namespace`:

```yaml
---
name: brainstorming
namespace: SuperPowers
description: Explore ideas before implementation.
---
```

This Skill is shown as `SuperPowers:brainstorming`. A namespace identifies the Skill's series; it is not inferred from the plugin or installation source. It can contain English letters, digits and hyphens. Display preserves case, while comparison and search ignore it. Without a declaration the Skill has no namespace. Batch upload can assign a namespace to Skills that do not declare one, leaving existing declarations intact.

The chat slash menu, persona Skill selection and Skills management all search namespaces, names and qualified names. Searching `/brainstorming` lists matches across namespaces; select a specific Skill if the bare name is ambiguous. When a regular slash command has the same name, both appear in search, and directly executing the bare command still gives the command priority.

![Example namespaces in the Skills management interface](./images/skill-namespaces.png)

When Skills have the same qualified name, their directory names distinguish them; if those also match, their sources are included. Personas and other saved selections use stable identifiers, so changing a namespace through AstrBot keeps the original selection. Unambiguous old references are migrated; ambiguous ones need a user selection. Invalid namespaces are shown as errors and are not loaded until corrected.

Skill frontmatter also supports two optional boolean fields:

- `disable-model-invocation: true` excludes the Skill from the automatic model context inventory. It can still appear in the ChatUI `/` Skill menu for manual selection.
- `user-invocable: false` hides the Skill from the ChatUI `/` Skill menu, while leaving it available for automatic model discovery.

Both fields default to allowing the respective behavior. They control discovery and display, not access to Skill files.


## Skill Store

In `Extensions → Skills`, click `Open Skill Store` to open your update server's store in a new browser tab. This link appears only when the store is reachable; installed skill management and uploads remain available when it is offline.

The URL follows the Core release API address in `Settings → Update Sources`: the sibling `skills` path replaces `releases`. For example, `http://127.0.0.1:11000/releases` resolves to `http://127.0.0.1:11000/skills`. Save a changed source and reopen Skills to probe the new address.

Entry mapping: the previous `Extensions → Skills → Skill Store` inline page → the `Open Skill Store` link on the Skills page. After downloading a skill ZIP, switch back to AstrBot's Skills page and upload it for installation.

![Skill Store link](./images/skill-store-link.png)

## Skill Sources and Priority

AstrBot can discover Skills from several places:

- **Local Skills**: uploaded from the WebUI or placed under `data/skills/<skill_name>/SKILL.md`; namespaced Skills can be stored under `data/skills/<namespace>/<skill_dir>/SKILL.md`. These appear in the WebUI Skills management page.
- **Plugin-provided Skills**: plugins can bundle Skills in their own `skills/` directory. They appear in the WebUI, but are managed by the plugin, so they cannot be deleted or edited from the Local Skills page.
- **Sandbox preset Skills**: when the sandbox runtime is used, AstrBot reads Skills discovered inside the sandbox and provides them to the Agent.
- **Workspace Skills**: Skills under the current session workspace, at `skills/<skill_name>/SKILL.md`. They are currently injected only in local runtime, where the path is usually `data/workspaces/{normalized_umo}/skills/<skill_name>/SKILL.md`.

Workspace Skills are **request-scoped**. In local runtime, when AstrBot builds a request, it checks the current session workspace for a `skills/` directory and appends valid Skills to that request's Skill inventory. They are not shown in the WebUI Skills management page yet, and they are not written to the global Skills configuration.

If a persona is configured to select specific Skills, that list filters only local, plugin-provided, and sandbox Skills. Workspace Skills are still discovered and injected as part of the current request. Workspace Skills are disabled only when the persona is explicitly configured to use no Skills.

Same-named Skills from different sources or namespaces can be distinguished; the source does not automatically become the namespace. When a Skill is edited or moved through AstrBot, saved selections retain their target. An externally copied or moved Skill is treated as newly discovered at its new location, and an old reference whose target is missing is reported as unavailable.

If a local Skill has been synced into the sandbox, AstrBot treats it as the same Skill. In sandbox runtime, the request will prefer the path that is readable inside the sandbox. Workspace Skills are not automatically synced into the sandbox yet.

## Using Skills in AstrBot

Skills serve as operation manuals for Agents and often include executable Python snippets and scripts. Therefore, an Agent requires an **execution environment**.

Currently, AstrBot provides two execution environments:

- Local — The Agent runs in your AstrBot runtime environment. **Use with caution: this allows the Agent to execute arbitrary code in your environment, which may pose security risks.**
- Sandbox — The Agent runs inside an isolated sandbox environment. **You must enable AstrBot sandbox mode first.** See: /use/astrbot-agent-sandbox. If sandbox mode is not enabled, Skills will not be passed to the Agent.

On the `Config` page, select the profile to edit, open `AI → Capabilities → Agent Computer Use`, choose the execution environment, and click `Save Configuration` at the bottom right.

> [!NOTE]
> Please note: if you select `Local` as the execution environment, AstrBot currently only allows **AstrBot administrators** to request that the Agent operate on your local environment. Regular users are prohibited from doing so. The Agent will be prevented from executing code locally via Shell, Python, or other tools and will receive a permission restriction message such as `Sorry, I cannot execute code on your local environment due to permission restrictions.`.

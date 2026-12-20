<template>
  <div class="extra-tool-search">
    <template v-if="parsed.kind === 'tools'">
      <div class="search-summary">
        <v-icon size="14" class="search-summary-icon">mdi-magnify</v-icon>
        <span>{{ tm("toolDiscovery.found", { count: parsed.tools.length }) }}</span>
        <span class="search-summary-hint">{{ tm("toolDiscovery.sortedByRelevance") }}</span>
      </div>
      <div class="tool-list">
        <div v-for="tool in parsed.tools" :key="tool.toolId" class="tool-item">
          <div class="tool-head">
            <span class="tool-icon">
              <v-icon size="15">{{ tool.kind === "plugin" ? "mdi-puzzle-outline" : "mdi-server-network" }}</v-icon>
            </span>
            <div class="tool-main">
              <div class="tool-name-line">
                <span class="tool-name">{{ tool.name }}</span>
                <span class="tool-source">{{ tool.sourceLabel }}</span>
              </div>
              <CopyableText
                v-if="tool.toolId"
                :value="tool.toolId"
                mode="code"
                class="tool-id"
                :title="tm('toolDiscovery.copyId')"
              />
            </div>
          </div>

          <p
            v-if="tool.description"
            class="tool-desc"
            :class="{ 'is-open': isOpen('desc:' + tool.toolId) }"
          >
            {{ tool.description }}
          </p>
          <button
            v-if="tool.description.length > DESCRIPTION_CLAMP_CHARS"
            type="button"
            class="tool-link"
            @click="toggle('desc:' + tool.toolId)"
          >
            {{
              tm(
                isOpen("desc:" + tool.toolId)
                  ? "toolDiscovery.collapseDescription"
                  : "toolDiscovery.expandDescription",
              )
            }}
          </button>

          <template v-if="tool.params.length">
            <div class="tool-params">
              <span
                v-for="param in tool.params.slice(0, MAX_SUMMARY_PARAMS)"
                :key="param.name"
                class="param-chip"
              >
                {{ param.name }}<em v-if="param.required">*</em>
              </span>
              <button
                type="button"
                class="param-chip param-more"
                @click="toggle('params:' + tool.toolId)"
              >
                {{
                  isOpen("params:" + tool.toolId)
                    ? tm("toolDiscovery.collapseParameters")
                    : tm("toolDiscovery.parametersCount", { count: tool.params.length })
                }}
              </button>
            </div>
            <div v-if="isOpen('params:' + tool.toolId)" class="param-table">
              <div v-for="param in tool.params" :key="param.name" class="param-row">
                <span class="param-name">{{ param.name }}<em v-if="param.required">*</em></span>
                <span class="param-type">{{ param.type }}</span>
                <span class="param-desc">{{ param.description }}</span>
              </div>
            </div>
          </template>

          <button
            type="button"
            class="tool-link raw-toggle"
            @click="toggle('raw:' + tool.toolId)"
          >
            {{
              tm(
                isOpen("raw:" + tool.toolId)
                  ? "toolDiscovery.hideRawJson"
                  : "toolDiscovery.rawJson",
              )
            }}
          </button>
          <pre v-if="isOpen('raw:' + tool.toolId)" class="raw-json">{{ JSON.stringify(tool.raw, null, 2) }}</pre>
        </div>
      </div>
    </template>

    <div v-else-if="parsed.kind === 'empty'" class="empty-state">
      <v-icon size="22" class="empty-icon">mdi-magnify-close</v-icon>
      <div class="empty-title">{{ tm("toolDiscovery.noMatches") }}</div>
      <div class="empty-hint">{{ tm("toolDiscovery.noMatchesHint") }}</div>
      <div v-if="parsed.detail" class="empty-detail">{{ parsed.detail }}</div>
    </div>

    <pre v-else class="raw-fallback">{{ result }}</pre>
  </div>
</template>

<script setup lang="ts">
import { computed, reactive } from "vue";
import CopyableText from "./__shared__/CopyableText.vue";
import { useModuleI18n } from "@/i18n/composables";
import {
  parseExtraToolId,
  type ExtraToolSourceKind,
} from "@/utils/extraTool";

const props = defineProps<{
  result: string;
}>();

const { tm } = useModuleI18n("features/chat");

const DESCRIPTION_CLAMP_CHARS = 160;
const MAX_SUMMARY_PARAMS = 3;

interface ParsedParam {
  name: string;
  type: string;
  required: boolean;
  description: string;
}

interface ParsedTool {
  toolId: string;
  name: string;
  description: string;
  params: ParsedParam[];
  kind: ExtraToolSourceKind;
  sourceLabel: string;
  raw: unknown;
}

type ParsedSearchResult =
  | { kind: "tools"; tools: ParsedTool[] }
  | { kind: "empty"; detail: string }
  | { kind: "raw" };

const openKeys = reactive(new Set<string>());

function isOpen(key: string): boolean {
  return openKeys.has(key);
}

function toggle(key: string): void {
  if (openKeys.has(key)) openKeys.delete(key);
  else openKeys.add(key);
}

function sourceLabel(kind: ExtraToolSourceKind, sourceName: string): string {
  if (kind === "mcp") {
    return tm("toolDiscovery.sourceMcp", { name: sourceName || "MCP" });
  }
  if (kind === "plugin") {
    return tm("toolDiscovery.sourcePlugin", { name: sourceName || "plugin" });
  }
  return tm("toolDiscovery.sourceUnknown");
}

function parseParameters(schema: unknown): ParsedParam[] {
  if (!schema || typeof schema !== "object") return [];
  const properties = (schema as { properties?: unknown }).properties;
  if (!properties || typeof properties !== "object") return [];
  const required = new Set(
    Array.isArray((schema as { required?: unknown }).required)
      ? ((schema as { required: unknown[] }).required.filter(
          (item): item is string => typeof item === "string",
        ))
      : [],
  );
  return Object.entries(properties as Record<string, unknown>).map(
    ([name, raw]) => {
      const prop =
        raw && typeof raw === "object" ? (raw as Record<string, unknown>) : {};
      let type = "";
      if (typeof prop.type === "string") type = prop.type;
      else if (Array.isArray(prop.type)) {
        type = prop.type.filter((item) => typeof item === "string").join(" | ");
      }
      return {
        name,
        type: type || "any",
        required: required.has(name),
        description:
          typeof prop.description === "string" ? prop.description.trim() : "",
      };
    },
  );
}

function normalizeTool(raw: unknown): ParsedTool {
  const record =
    raw && typeof raw === "object" ? (raw as Record<string, unknown>) : {};
  const toolId = typeof record.tool_id === "string" ? record.tool_id : "";
  const info = parseExtraToolId(toolId);
  const name =
    typeof record.name === "string" && record.name.trim()
      ? record.name.trim()
      : info?.name || toolId || "tool";
  const kind = info?.kind ?? "unknown";
  return {
    toolId,
    name,
    description:
      typeof record.description === "string" ? record.description.trim() : "",
    params: parseParameters(record.parameters),
    kind,
    sourceLabel: sourceLabel(kind, info?.sourceName ?? ""),
    raw,
  };
}

const parsed = computed<ParsedSearchResult>(() => {
  const text = (props.result ?? "").trim();
  if (!text) return { kind: "empty", detail: "" };
  try {
    const data = JSON.parse(text) as { tools?: unknown };
    if (!Array.isArray(data?.tools)) return { kind: "raw" };
    if (!data.tools.length) return { kind: "empty", detail: "" };
    const tools = data.tools
      .filter((item) => item && typeof item === "object")
      .map(normalizeTool);
    if (!tools.length) return { kind: "empty", detail: "" };
    return {
      kind: "tools",
      tools,
    };
  } catch {
    if (
      /no matching extra tools/i.test(text) ||
      /no available discovered tool/i.test(text) ||
      /^error:/i.test(text)
    ) {
      const generic = /no matching extra tools/i.test(text);
      return { kind: "empty", detail: generic ? "" : text };
    }
    return { kind: "raw" };
  }
});
</script>

<style scoped>
.extra-tool-search {
  font-size: 12px;
  line-height: 1.55;
}

.search-summary {
  display: flex;
  align-items: center;
  gap: 5px;
  margin-bottom: 5px;
  color: rgba(var(--v-theme-on-surface), 0.62);
}

.search-summary-icon {
  opacity: 0.7;
  flex-shrink: 0;
}

.search-summary-hint {
  margin-left: auto;
  font-size: 11px;
  color: rgba(var(--v-theme-on-surface), 0.42);
}

.tool-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.tool-item {
  padding: 7px 9px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.08);
  border-radius: 5px;
  background: rgba(var(--v-theme-on-surface), 0.02);
  overflow-wrap: anywhere;
}

.tool-head {
  display: flex;
  align-items: flex-start;
  gap: 7px;
}

.tool-icon {
  flex: none;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 22px;
  height: 22px;
  border-radius: 5px;
  background: rgba(var(--v-theme-on-surface), 0.05);
  color: rgba(var(--v-theme-on-surface), 0.62);
}

.tool-main {
  min-width: 0;
  flex: 1;
}

.tool-name-line {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.tool-name {
  font-size: 12.5px;
  font-weight: 600;
  color: rgba(var(--v-theme-on-surface), 0.86);
}

.tool-source {
  flex: none;
  font-size: 10.5px;
  font-weight: 600;
  padding: 1px 5px;
  border-radius: 4px;
  background: rgba(var(--v-theme-on-surface), 0.055);
  color: rgba(var(--v-theme-on-surface), 0.58);
}

.tool-id {
  margin-top: 1px;
  font-size: 11px;
  color: rgba(var(--v-theme-on-surface), 0.42);
  max-width: 100%;
}

.tool-desc {
  margin: 6px 0 0;
  font-size: 12px;
  line-height: 1.6;
  color: rgba(var(--v-theme-on-surface), 0.66);
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

.tool-desc.is-open {
  display: block;
}

.tool-link {
  display: inline-block;
  border: 0;
  background: none;
  padding: 0;
  margin-top: 2px;
  font: inherit;
  font-size: 11.5px;
  color: rgb(var(--v-theme-primary));
  cursor: pointer;
}

.tool-link:hover {
  text-decoration: underline;
}

.tool-params {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px;
  margin-top: 6px;
}

.param-chip {
  display: inline-flex;
  align-items: center;
  height: 20px;
  padding: 0 6px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.08);
  border-radius: 4px;
  background: rgba(var(--v-theme-on-surface), 0.025);
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 10.5px;
  color: rgba(var(--v-theme-on-surface), 0.68);
}

.param-chip em {
  font-style: normal;
  color: rgb(var(--v-theme-error));
  margin-left: 1px;
}

.param-more {
  cursor: pointer;
  font-family: inherit;
  font-size: 11px;
  color: rgba(var(--v-theme-on-surface), 0.55);
}

.param-more:hover {
  color: rgb(var(--v-theme-primary));
}

.param-table {
  margin-top: 5px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.08);
  border-radius: 4px;
  overflow: hidden;
}

.param-row {
  display: grid;
  grid-template-columns: minmax(72px, 110px) auto 1fr;
  gap: 6px;
  padding: 3px 8px;
  font-size: 12px;
  line-height: 1.6;
  align-items: baseline;
}

.param-row + .param-row {
  border-top: 1px solid rgba(var(--v-theme-on-surface), 0.06);
}

.param-name,
.param-type {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
}

.param-name {
  font-weight: 600;
  color: rgba(var(--v-theme-on-surface), 0.8);
}

.param-name em {
  font-style: normal;
  color: rgb(var(--v-theme-error));
}

.param-type {
  font-size: 11px;
  color: rgba(var(--v-theme-on-surface), 0.45);
}

.param-desc {
  font-size: 11.5px;
  color: rgba(var(--v-theme-on-surface), 0.58);
}

.raw-toggle {
  display: block;
  margin-top: 5px;
  color: rgba(var(--v-theme-on-surface), 0.45);
  font-size: 11px;
}

.raw-json {
  margin: 5px 0 0;
  padding: 7px 9px;
  border-radius: 5px;
  background: rgba(var(--v-theme-on-surface), 0.045);
  color: rgba(var(--v-theme-on-surface), 0.84);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  max-height: 18rem;
  overflow: auto;
  font: 12px/1.6 ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
}

.empty-state {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 3px;
  padding: 14px 10px;
  border: 1px dashed rgba(var(--v-theme-on-surface), 0.12);
  border-radius: 5px;
  text-align: center;
  color: rgba(var(--v-theme-on-surface), 0.6);
}

.empty-icon {
  opacity: 0.55;
}

.empty-title {
  font-size: 12px;
  font-weight: 600;
  color: rgba(var(--v-theme-on-surface), 0.76);
}

.empty-hint {
  font-size: 11.5px;
}

.empty-detail {
  margin-top: 2px;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11px;
  color: rgba(var(--v-theme-on-surface), 0.45);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.raw-fallback {
  margin: 0;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11.5px;
  line-height: 1.55;
  white-space: pre-wrap;
  word-break: break-all;
  max-height: 300px;
  overflow-y: auto;
  color: rgba(var(--v-theme-on-surface), 0.8);
}
</style>

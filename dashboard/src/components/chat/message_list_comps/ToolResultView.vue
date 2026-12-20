<template>
  <div class="tool-result-view">
    <!-- ── file_read_tool ──────────────────────────────────────── -->
    <template v-if="toolName === 'astrbot_file_read_tool'">
      <div class="result-header">
        <v-icon size="14" class="result-header-icon">mdi-file-document-outline</v-icon>
        <CopyableText :value="readFilePath" mode="code" class="result-header-text" />
        <span v-if="readFileRange" class="result-header-meta">{{ readFileRange }}</span>
      </div>
      <CopyableText

        :value="readFileContent"

        mode="block"

        :multiline="true"

        bare

        >

        <div

        v-if="shikiReady && detectedLanguage !== 'text'"

        class="result-code result-code-shiki"

        v-html="highlightedCode"

        ></div>

        <pre v-else class="result-code">{{ readFileContent }}</pre>

      </CopyableText>


        </template>

    <!-- ── file_write_tool ─────────────────────────────────────── -->
    <template v-else-if="toolName === 'astrbot_file_write_tool'">
      <div class="result-status" :class="resultOk ? 'success' : 'error'">
        <v-icon size="16">{{ resultOk ? 'mdi-check-circle' : 'mdi-alert-circle' }}</v-icon>
        <span>{{ resultOk ? writeFilePath : resultText }}</span>
      </div>
    </template>

    <!-- ── grep_tool ───────────────────────────────────────────── -->
    <template v-else-if="toolName === 'astrbot_grep_tool'">
      <div v-if="grepLines.length" class="result-header">
        <v-icon size="14" class="result-header-icon">mdi-magnify</v-icon>
        <span class="result-header-text">Found {{ grepLines.length }} match(es)</span>
      </div>
      <div v-if="grepLines.length" class="grep-results">
        <div
          v-for="(line, i) in grepLines"
          :key="i"
          class="grep-line"
        >
        <CopyableText v-if="line.file" :value="line.file" mode="code" class="grep-file" />

          <span v-if="line.lineno" class="grep-lineno">{{ line.lineno }}</span>
          <span class="grep-text">{{ line.text }}</span>
        </div>
      </div>
      <div v-if="grepTruncated" class="result-truncated">{{ grepTruncated }}</div>
    </template>

    <!-- ── execute_shell ───────────────────────────────────────── -->
    <template v-else-if="toolName === 'astrbot_execute_shell'">
      <div class="shell-result">
        <div class="shell-row">
                  <span class="shell-label">Stdout</span>
                  <CopyableText

                    :value="shellStdout"

                    mode="block"

                    :multiline="true"

                    bare

                    >

                    <pre class="shell-value" v-text="shellStdout"></pre>

                  </CopyableText>

                </div>
        <div v-if="shellStderr" class="shell-row shell-stderr">
                  <span class="shell-label">Stderr</span>
                  <CopyableText

                    v-if="shellStderr"

                    :value="shellStderr"

                    mode="block"

                    :multiline="true"

                    bare

                    >

                    <pre class="shell-value shell-stderr-text" v-text="shellStderr"></pre>

                  </CopyableText>

                </div>
        <div class="shell-row">
          <span class="shell-label">Exit code</span>
          <span class="shell-exit-code" :class="shellExitCodeVal === 0 ? 'success' : 'error'">{{ shellExitCodeVal }}</span>
        </div>
      </div>
      <div v-if="shellExtra" class="shell-extra-text">{{ shellExtra }}</div>
    </template>

    <!-- ── execute_python ──────────────────────────────────────── -->
    <template v-else-if="toolName === 'astrbot_execute_python' || toolName === 'astrbot_execute_ipython'">
    <CopyableText

      :value="resultText"

      mode="block"

      :multiline="true"

      bare

      >

      <pre class="result-terminal" v-text="resultText"></pre>

    </CopyableText>


        </template>

    <!-- ── spcode 插件的 9 个工具 ────────────────────────────────── -->
    <template v-else-if="isSpcodeTool">
      <SpcodeToolResultView
        :tool-name="toolName"
        :result="resultText"
        :args="toolArgs"
      />
    </template>

    <!-- ── 工具发现（extra_tools） ──────────────────────────────── -->
    <template v-else-if="toolName === 'search_extra_tools'">
      <ExtraToolSearchResult :result="resultText" />
    </template>
    <template v-else-if="toolName === 'call_extra_tool' && extraCallTarget">
      <ToolResultView
        :tool-name="extraCallTarget.name"
        :result="resultText"
        :tool-args="extraCallTarget.args"
      />
    </template>

    <!-- ── 交互式 Shell(inta_shell)5 个工具 ────────────────────── -->
    <template v-else-if="isIntaShellTool">
      <IntaShellToolResultView
        :tool-name="toolName"
        :result="resultText"
        :args="toolArgs"
      />
    </template>

    <!-- ── 托管 Shell 会话管理(shell_session)────────────────── -->
    <!-- 传 rawResult:该组件的解析器自行切分 [SYSTEM NOTICE] 后缀 -->
    <template v-else-if="isShellSessionTool">
      <ShellSessionToolResultView
        :tool-name="toolName"
        :result="rawResult"
        :args="toolArgs"
      />
    </template>

    <!-- ── fallback ────────────────────────────────────────────── -->
        <template v-else>
        <CopyableText

          :value="formattedResult"

          mode="block"

          :multiline="true"

          bare

          >

          <pre class="result-raw">{{ formattedResult }}</pre>

        </CopyableText>


    </template>

    <!-- ── shared system suffix ([SYSTEM NOTICE] + overflow notice; exclude shell which handles it separately) ── -->
    <CopyableText

      v-if="resultSuffix && toolName !== 'astrbot_execute_shell' && !isIntaShellTool && !isShellSessionTool"

      :value="resultSuffix"

      mode="block"

      :multiline="true"

      bare

      class="result-suffix"

      />

  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import {
  ensureShikiLanguages,
  escapeHtml,
  renderShikiCode,
} from "@/utils/shiki";
import { detectLanguage } from "@/utils/codeLanguage";
import { findSystemNoticeIndex } from "@/utils/systemNotice";
import { parseShellToolResult } from "@/utils/shellToolResult";
import SpcodeToolResultView from "./SpcodeToolResultView.vue";
import { SPCODE_TOOL_NAMES } from "./spcode_tools/icons";
import { INTA_SHELL_TOOL_NAMES } from "./inta_shell_tools/icons";
import IntaShellToolResultView from "./IntaShellToolResultView.vue";
import { SHELL_SESSION_TOOL_NAME } from "./shell_session_tools/icons";
import ShellSessionToolResultView from "./ShellSessionToolResultView.vue";
import CopyableText from "./__shared__/CopyableText.vue";
import ExtraToolSearchResult from "./ExtraToolSearchResult.vue";
import { parseExtraToolId } from "@/utils/extraTool";

const props = defineProps<{
  toolName: string;
  result: string;
  toolArgs?: Record<string, any>;
}>();

// ── Shiki syntax highlighting ─────────────────────────────────────
// 2026-08-11: EXT_TO_LANG / detectLanguage moved to @/utils/codeLanguage
// so FileChangeCard can share them.

const shikiHighlighter = ref<any>(null);
const shikiReady = ref(false);

// ── helpers ──────────────────────────────────────────────────────

const rawResult = computed(() => (props.result ?? "").trim());

// Strip system-injected suffixes ([SYSTEM NOTICE] + overflow notice) for all
// non-shell templates.  Shell uses rawResult directly via parseShellToolResult()
// (string-aware JSON extraction).  All other tools now use the smart
// findSystemNoticeIndex() which handles both [SYSTEM NOTICE] markers and the
// overflow notice pattern.
const resultText = computed(() => {
  const text = rawResult.value;
  const idx = findSystemNoticeIndex(text);
  if (idx < 0) return text;
  return text.slice(0, idx).trim();
});

const resultSuffix = computed(() => {
  const text = rawResult.value;
  const idx = findSystemNoticeIndex(text);
  if (idx < 0) return null;
  return text.slice(idx).trim();
});

const resultOk = computed(() => {
  const t = resultText.value.toLowerCase();
  return t.includes("success") || t.includes("successfully") || t.startsWith("file written") || t.startsWith("file uploaded") || t.startsWith("file downloaded");
});

const formattedResult = computed(() => {
  if (!resultText.value) return "";
  try {
    return JSON.stringify(JSON.parse(resultText.value), null, 2);
  } catch {
    return resultText.value;
  }
});

// ── spcode 插件工具分发 ─────────────────────────────────────────

const isSpcodeTool = computed(() => SPCODE_TOOL_NAMES.has(props.toolName));

// ── 工具发现（extra_tools）分发 ──────────────────────────────────
// call_extra_tool 的 result 是目标工具自己的输出；解析 tool_id 后把结果
// 交回现有分发链，复用 shell / spcode / vivado 等专用结果视图。
const extraCallTarget = computed(() => {
  if (props.toolName !== "call_extra_tool") return null;
  const info = parseExtraToolId(props.toolArgs?.tool_id);
  if (!info || info.name === "call_extra_tool") return null;
  const args = props.toolArgs?.arguments;
  return {
    name: info.name,
    args:
      args && typeof args === "object" && !Array.isArray(args)
        ? (args as Record<string, any>)
        : undefined,
  };
});

// ── inta_shell 交互式 Shell 工具分发 ────────────────────────────

const isIntaShellTool = computed(() => INTA_SHELL_TOOL_NAMES.has(props.toolName));

// ── shell_session 托管会话管理工具分发 ──────────────────────────

const isShellSessionTool = computed(
  () => props.toolName === SHELL_SESSION_TOOL_NAME,
);

// ── file_read_tool ──────────────────────────────────────────────

const readFilePath = computed(() => {
  // Prefer tool args when available
  if (props.toolArgs?.path) return String(props.toolArgs.path);
  // Try to parse from a formatted header like "path (lines 0-50, 82 lines total)"
  const m = resultText.value.match(/^(.+?)\s*\(/m);
  if (m) return m[1];
  // fallback: first line of raw content
  return resultText.value.split("\n")[0]?.slice(0, 120) || "";
});

const readFileRange = computed(() => {
  // Build from args when offset/limit are provided
  if (props.toolArgs) {
    const offset = props.toolArgs.offset;
    const limit = props.toolArgs.limit;
    if (offset !== undefined || limit !== undefined) {
      const parts: string[] = [];
      if (offset !== undefined && offset !== null) parts.push(`offset ${offset}`);
      if (limit !== undefined && limit !== null) parts.push(`limit ${limit}`);
      if (parts.length) return parts.join(", ");
    }
  }
  // Fallback: parse from a formatted header
  const m = resultText.value.match(/\((Lines?\s+[\d–\-]+)/i);
  return m ? m[1] : "";
});

const readFileContent = computed(() => {
  const lines = resultText.value.split("\n");
  // Detect if the first non-empty line looks like a path+range header
  // e.g. "F:/path/to/file (Lines 0-50, 82 lines total)"
  const firstLine = lines[0]?.trim() || "";
  const hasHeader =
    /^.+?\s*\((Lines?\s+[\d–\-]+)/i.test(firstLine);
  if (hasHeader) {
    // Strip the header line and any following blank separator
    let i = 1;
    while (i < lines.length && !lines[i].trim()) i++;
    return lines.slice(i).join("\n");
  }
  // No recognizable header — show full content as-is
  return resultText.value;
});

// ── Shiki highlighting (file_read_tool) ──────────────────────────

const detectedLanguage = computed(() =>
  detectLanguage(readFilePath.value),
);

const highlightedCode = computed(() => {
  if (!shikiReady.value || !shikiHighlighter.value) return "";
  const lang = detectedLanguage.value;
  const code = readFileContent.value;
  if (!code) return "";
  try {
    return renderShikiCode(
      shikiHighlighter.value,
      code,
      lang,
      // ToolResultView doesn't receive isDark directly; Shiki's
      // default dual-theme (light/dark) output works through CSS
      // media queries, so we pass "auto" here.
      "auto",
    );
  } catch (err) {
    console.error("Failed to highlight code with Shiki:", err);
    return `<pre><code>${escapeHtml(code)}</code></pre>`;
  }
});

onMounted(async () => {
  try {
    shikiHighlighter.value = await ensureShikiLanguages();
    shikiReady.value = true;
  } catch (err) {
    console.error("Failed to initialize Shiki:", err);
  }
});

// ── file_write_tool ─────────────────────────────────────────────

const writeFilePath = computed(() => {
  const m = resultText.value.match(/^File written successfully:\s*(.+)/i);
  if (m) return m[1];
  return resultText.value;
});

// ── grep_tool ──────────────────────────────────────────────────

const grepLines = computed(() => {
  const lines = resultText.value.split("\n");
  const parsed: Array<{ file?: string; lineno?: string; text: string }> = [];
  for (const line of lines) {
    if (!line.trim()) continue;
    if (line.startsWith("[Truncated")) continue;
    // Try "file:lineno:text" pattern
    const m = line.match(/^(.+?):(\d+):(.*)$/);
    if (m) {
      parsed.push({ file: m[1], lineno: m[2], text: m[3] });
    } else {
      // Try "file-path:text" or "file:text" (ripgrep with -n)
      const m2 = line.match(/^(.+?):(\d+)[:\-](.*)$/);
      if (m2) {
        parsed.push({ file: m2[1], lineno: m2[2], text: m2[3] });
      } else {
        parsed.push({ text: line });
      }
    }
  }
  return parsed;
});

const grepTruncated = computed(() => {
  const m = resultText.value.match(/\[Truncated.+\]/);
  return m ? m[0] : "";
});

// ── execute_shell ──────────────────────────────────────────────

const shellParsed = computed(() => parseShellToolResult(rawResult.value));

const shellStdout = computed(() => {
  const json = shellParsed.value.json;
  if (json && "stdout" in json) {
    return json.stdout as string;
  }
  // JSON truncated/malformed — show the raw text (notice suffix stripped).
  return resultText.value;
});

const shellStderr = computed(() => {
  return (shellParsed.value.json?.stderr as string) || "";
});

const shellExitCodeVal = computed(() => {
  const json = shellParsed.value.json;
  if (json && "exit_code" in json) {
    return json.exit_code;
  }
  return null;
});

const shellExtra = computed(() => {
  return shellParsed.value?.extra || null;
});

</script>

<style scoped>
.tool-result-view {
  font-size: 12px;
  line-height: 1.5;
}

/* ── Header ─────────────────────────────────────────────────── */

.result-header {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-bottom: 6px;
  padding: 4px 8px;
  border-radius: 4px;
  background: rgba(var(--v-theme-on-surface), 0.04);
  font-size: 11.5px;
}

.result-header-icon {
  color: rgba(var(--v-theme-on-surface), 0.5);
  flex-shrink: 0;
}

.result-header-text {
  font-weight: 600;
  color: rgba(var(--v-theme-on-surface), 0.75);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  min-width: 0;
}

.result-header-meta {
  color: rgba(var(--v-theme-on-surface), 0.45);
  flex-shrink: 0;
  margin-left: auto;
}

/* ── Code block ──────────────────────────────────────────────── */

.result-code {
  margin: 0;
  padding: 8px 10px;
  border-radius: 4px;
  background: rgba(var(--v-theme-on-surface), 0.04);
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11.5px;
  line-height: 1.55;
  white-space: pre-wrap;
  word-break: break-all;
  max-height: 300px;
  overflow-y: auto;
}

/* Shiki 高亮容器 — 继承 code block 布局，清除 Shiki 默认样式 */
.result-code-shiki {
  padding: 0;
  border-radius: 6px;
  overflow: hidden;
}

.result-code-shiki :deep(pre.shiki) {
  margin: 0;
  padding: 10px 12px;
  border-radius: 6px;
  overflow: auto;
  max-height: 300px;
  font-size: 11.5px;
  line-height: 1.55;
  tab-size: 4;
}

.result-code-shiki :deep(pre.shiki code) {
  display: block;
  padding: 0;
  background: transparent;
  font-family: inherit;
  font-size: inherit;
  line-height: inherit;
}

/* ── Shell result ─────────────────────────────────────────── */

.shell-result {
  border: 1px solid rgba(var(--v-theme-on-surface), 0.1);
  border-radius: 4px;
  overflow: hidden;
}

.shell-row {
  display: flex;
  align-items: flex-start;
  padding: 3px 8px;
  font-size: 11px;
  line-height: 1.55;
}

.shell-row + .shell-row {
  border-top: 1px solid rgba(var(--v-theme-on-surface), 0.06);
}

.shell-label {
  flex-shrink: 0;
  width: 64px;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11px;
  font-weight: 600;
  color: rgba(var(--v-theme-on-surface), 0.5);
  padding-right: 8px;
}

.shell-value {
  flex: 1;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11px;
  color: rgba(var(--v-theme-on-surface), 0.8);
  white-space: pre-wrap;
  word-break: break-all;
  margin: 0;
  padding: 0;
  max-height: 200px;
  overflow-y: auto;
}

.shell-stderr {
  background: rgba(207, 34, 46, 0.04);
}

.shell-stderr-text {
  color: #cf222e;
}

.shell-exit-code {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11px;
  font-weight: 600;
}

.shell-exit-code.success {
  color: #2da44e;
}

.shell-exit-code.error {
  color: #cf222e;
}

/* ── Terminal block (deprecated, shell now uses .shell-result) ── */
.result-terminal-deprecated {}

/* ── Shell extra text (e.g. [SYSTEM NOTICE]) ────────────── */

.shell-extra-text {
  margin-top: 6px;
  padding: 4px 8px;
  border-radius: 4px;
  background: rgba(var(--v-theme-on-surface), 0.03);
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11px;
  line-height: 1.55;
  color: rgba(var(--v-theme-on-surface), 0.55);
  white-space: pre-wrap;
  word-break: break-word;
}

/* Shared [SYSTEM NOTICE] suffix for non-shell tools */
.result-suffix {
  margin-top: 6px;
  padding: 4px 8px;
  border-radius: 4px;
  background: rgba(var(--v-theme-on-surface), 0.03);
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11px;
  line-height: 1.55;
  color: rgba(var(--v-theme-on-surface), 0.55);
  white-space: pre-wrap;
  word-break: break-word;
}

/* ── Status badge ────────────────────────────────────────────── */

.result-status {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 6px 10px;
  border-radius: 4px;
  font-size: 12px;
}

.result-status.success {
  background: rgba(70, 200, 70, 0.08);
  color: #2da44e;
}

.result-status.error {
  background: rgba(255, 100, 100, 0.08);
  color: #cf222e;
}

/* ── Exit code ───────────────────────────────────────────────── */

.result-exit-code {
  margin-top: 4px;
  padding: 2px 8px;
  border-radius: 3px;
  font-size: 11px;
  font-weight: 600;
  display: inline-block;
}

.result-exit-code.success {
  background: rgba(70, 200, 70, 0.1);
  color: #2da44e;
}

.result-exit-code.error {
  background: rgba(255, 100, 100, 0.1);
  color: #cf222e;
}

/* ── Grep results ────────────────────────────────────────────── */

.grep-results {
  max-height: 300px;
  overflow-y: auto;
}

.grep-line {
  display: flex;
  gap: 0;
  padding: 1px 0;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11.5px;
  line-height: 1.55;
}

.grep-file {
  color: rgba(var(--v-theme-on-surface), 0.45);
  flex-shrink: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  max-width: 140px;
  white-space: nowrap;
  padding-right: 4px;
}

.grep-lineno {
  color: rgba(var(--v-theme-on-surface), 0.35);
  flex-shrink: 0;
  min-width: 32px;
  text-align: right;
  padding-right: 6px;
}

.grep-text {
  color: rgba(var(--v-theme-on-surface), 0.8);
  white-space: pre-wrap;
  word-break: break-all;
  min-width: 0;
}

.result-truncated {
  padding: 4px 0;
  font-size: 11px;
  color: rgba(var(--v-theme-on-surface), 0.45);
  font-style: italic;
}

/* ── Raw fallback ────────────────────────────────────────────── */

.result-raw {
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

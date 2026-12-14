<script setup lang="ts">
import {
  computed,
  ref,
  shallowRef,
  shallowReactive,
  onMounted,
  onBeforeUnmount,
  nextTick,
  watch,
} from "vue";
import { useModuleI18n } from "@/i18n/composables";
import {
  bounds,
  pathFor,
  paint,
  pin,
  type ImageEdits,
  type Mark,
  type Point,
  type Shape,
} from "@/utils/imageAnnotations";
const props = defineProps<{
  src: string;
  edits?: ImageEdits;
  readonly?: boolean;
}>();
const emit = defineEmits<{ close: []; change: [value: ImageEdits] }>();
const { tm } = useModuleI18n("features/chat");
const label = (key: string) => tm("annotation." + key);
const tools = {
  select: "mdi-cursor-default-outline",
  pen: "mdi-draw",
  text: "mdi-format-text",
  rectangle: "mdi-rectangle-outline",
  ellipse: "mdi-ellipse-outline",
  arrow: "mdi-arrow-top-right",
  line: "mdi-minus",
  eraser: "mdi-eraser",
};
type Tool = Shape | "select" | "eraser" | "view";
const tool = ref<Tool>("view");
const drawing = computed(() => !["view", "comment"].includes(tool.value));
const color = ref("#f04444"),
  weight = ref(4);
const canvas = ref<HTMLCanvasElement>(),
  stage = ref<HTMLDivElement>(),
  bar = ref<HTMLDivElement>();
const image = new Image();
const w = ref(0),
  h = ref(0),
  scale = ref(1),
  x = ref(0),
  y = ref(0);
const error = ref(false),
  space = ref(false);
const marks = shallowRef<Mark[]>(props.edits?.marks || []);
const undo = shallowReactive<Mark[][]>([]);
const redo = shallowReactive<Mark[][]>([]);
const selected = ref(-1);
const popup = ref<{ index: number; mark: Mark; text: string }>();
const popupEl = ref<HTMLFormElement>();
const viewport = ref({ width: 0, height: 0 });
const popupStyle = computed(() => {
  const p = popup.value!;
  const px = x.value + p.mark.b.x * scale.value,
    py = y.value + p.mark.b.y * scale.value;
  const { width, height } = viewport.value;
  const pw = popupEl.value?.offsetWidth || 300,
    ph = popupEl.value?.offsetHeight || 160;
  return {
    left:
      Math.max(
        8,
        Math.min(width - pw - 8, px + pw + 20 < width ? px + 16 : px - pw - 16),
      ) + "px",
    top:
      Math.max(
        8,
        Math.min(
          height - ph - 8,
          py + ph + 24 < height ? py + 20 : py - ph - 20,
        ),
      ) + "px",
  };
});
function fit(original = false) {
  if (!stage.value || !w.value) return;
  const { clientWidth: width, clientHeight: height } = stage.value;
  viewport.value = { width, height };
  const available = Math.max(60, height - (bar.value?.offsetHeight || 0) - 96);
  scale.value = original
    ? 1
    : Math.min((width - 24) / w.value, available / h.value);
  x.value = (width - w.value * scale.value) / 2;
  y.value = 56 + (available - h.value * scale.value) / 2;
}
function zoom(from: Point, to: Point, factor: number) {
  const next = Math.max(
    Math.min(1, 60 / Math.max(w.value, h.value)),
    Math.min(32, scale.value * factor),
  );
  x.value = to.x - ((from.x - x.value) * next) / scale.value;
  y.value = to.y - ((from.y - y.value) * next) / scale.value;
  scale.value = next;
}
const screen = (e: MouseEvent) => ({ x: e.clientX, y: e.clientY });
const distance = (p: Point, q: Point) => Math.hypot(p.x - q.x, p.y - q.y);
const center = (p: Point, q: Point) => ({
  x: (p.x + q.x) / 2,
  y: (p.y + q.y) / 2,
});
const clamp = (n: number, max: number) => Math.max(0, Math.min(n, max));
const local = (p: Point) => ({
  x: clamp((p.x - x.value) / scale.value, w.value),
  y: clamp((p.y - y.value) / scale.value, h.value),
});
function render(list = marks.value) {
  if (!canvas.value || !w.value) return;
  const ctx = canvas.value.getContext("2d")!;
  paint(ctx, image, list);
  const mark = list[selected.value];
  if (!mark) return;
  const { left, top, right, bottom } = bounds(mark);
  const r = 6 / scale.value;
  ctx.strokeStyle = "#268aff";
  ctx.lineWidth = r / 3;
  ctx.strokeRect(left, top, right - left, bottom - top);
  if (left !== right || top !== bottom) {
    ctx.fillStyle = "white";
    ctx.fillRect(right - r, bottom - r, 2 * r, 2 * r);
    ctx.strokeRect(right - r, bottom - r, 2 * r, 2 * r);
  }
}
function commit(list: Mark[], history = true) {
  if (history) {
    undo.push(marks.value);
    if (undo.length > 80) undo.shift();
    redo.length = 0;
  }
  marks.value = list;
  const thumb = document.createElement("canvas");
  const ratio = Math.min(1, 240 / Math.max(w.value, h.value));
  thumb.width = Math.ceil(w.value * ratio);
  thumb.height = Math.ceil(h.value * ratio);
  const ctx = thumb.getContext("2d")!;
  ctx.scale(ratio, ratio);
  paint(ctx, image, list);
  emit("change", {
    marks: list,
    thumbnail: list.length ? thumb.toDataURL() : "",
  });
  render();
}
function step(back: boolean) {
  const previous = (back ? undo : redo).pop();
  if (!previous) return;
  (back ? redo : undo).push(marks.value);
  selected.value = -1;
  commit(previous, false);
}
function remove(i: number) {
  popup.value = undefined;
  selected.value = -1;
  commit(marks.value.filter((_, index) => index !== i));
}
function applyStyle() {
  const item = marks.value[selected.value];
  if (item && item.kind !== "comment") {
    const list = marks.value.slice();
    list[selected.value] = { ...item, color: color.value, width: weight.value };
    commit(list);
  }
}
function open(mark: Mark, index: number) {
  selected.value = -1;
  popup.value = { index, mark, text: mark.text || "" };
  render(index < 0 ? [...marks.value, mark] : marks.value);
  nextTick(() => popupEl.value?.querySelector("textarea")?.focus());
}
function save() {
  const p = popup.value!;
  if (!p.text.trim()) return;
  const mark = { ...p.mark, text: p.text.trim() };
  if (mark.kind === "text") {
    const lines = mark.text.split("\n");
    const size = Math.min(
      p.index < 0
        ? Math.max(18, weight.value * 6)
        : Math.abs(mark.b.y - mark.a.y) /
            (p.mark.text?.split("\n").length || 1),
      h.value / lines.length,
    );
    const ctx = canvas.value!.getContext("2d")!;
    ctx.font = size * 0.82 + "px sans-serif";
    const width = lines.reduce(
      (max, line) =>
        Math.min(w.value, Math.max(max, ctx.measureText(line).width + 2)),
      1,
    );
    const height = size * lines.length;
    mark.a = {
      x: Math.min(mark.a.x, w.value - width),
      y: Math.min(mark.a.y, h.value - height),
    };
    mark.b = { x: mark.a.x + width, y: mark.a.y + height };
  }
  const list = marks.value.slice();
  list[p.index < 0 ? list.length : p.index] = mark;
  popup.value = undefined;
  commit(list);
}
const pointers = new Map<number, Point>();
let drag:
  | {
      start: Point;
      last: Point;
      index: number;
      mode: "pan" | "move" | "resize" | "new" | "erase";
      mark?: Mark;
      preview: Mark[];
      moved: boolean;
    }
  | undefined;
function hit(p: Point) {
  const ctx = canvas.value!.getContext("2d")!;
  for (let i = marks.value.length - 1; i >= 0; i--) {
    const mark = marks.value[i];
    if (mark.kind === "comment") {
      const badge = pin(mark, w.value, h.value);
      if (distance(p, badge) <= badge.radius + 5 / scale.value) return i;
    }
  }
  for (let i = marks.value.length - 1; i >= 0; i--) {
    const mark = marks.value[i];
    ctx.lineWidth = mark.width + 12 / scale.value;
    const path = pathFor(mark);
    if (
      ctx.isPointInStroke(path, p.x, p.y) ||
      (mark.kind === "text" && ctx.isPointInPath(path, p.x, p.y))
    )
      return i;
  }
  return -1;
}
function down(e: PointerEvent) {
  if (!w.value || e.button > 1) return;
  if (e.button === 1) e.preventDefault();
  const pos = screen(e),
    p = local(pos);
  (e.target as Element).setPointerCapture(e.pointerId);
  pointers.set(e.pointerId, pos);
  if (pointers.size > 1) {
    drag = undefined;
    render();
    return;
  }
  if (popup.value) {
    popup.value = undefined;
    render();
    return;
  }
  drag = {
    mode: "pan",
    start: p,
    last: pos,
    index: -1,
    preview: marks.value.slice(),
    moved: false,
  };
  if (space.value || e.button === 1) return;
  if (e.target !== canvas.value) {
    drag = undefined;
    emit("close");
    return;
  }
  if (props.readonly) return;
  const active = marks.value[selected.value];
  if (active && tool.value === "select") {
    const { right, bottom, left, top } = bounds(active);
    if (
      (left !== right || top !== bottom) &&
      distance(p, { x: right, y: bottom }) * scale.value < 15
    ) {
      drag.mode = "resize";
      drag.index = selected.value;
      drag.mark = active;
      return;
    }
  }
  const i = hit(p),
    item = marks.value[i];
  selected.value = -1;
  if (tool.value === "eraser") {
    drag.mode = "erase";
    if (item && item.kind !== "comment") drag.preview.splice(i, 1);
    render(drag.preview);
    return;
  }
  if (
    item &&
    (tool.value === "select" ||
      item.kind === "comment" ||
      (tool.value === "text" && item.kind === "text"))
  ) {
    drag.mode = "move";
    drag.index = i;
    drag.mark = item;
    if (tool.value === "select") {
      selected.value = i;
      if (item.kind !== "comment") {
        color.value = item.color;
        weight.value = item.width;
      }
    }
    render();
    return;
  }
  if (tool.value === "view" || tool.value === "select") {
    render();
    return;
  }
  drag.mode = "new";
  drag.mark = {
    kind: tool.value,
    a: p,
    b: p,
    color: tool.value === "comment" ? "#2563eb" : color.value,
    width:
      tool.value === "comment"
        ? Math.max(2, Math.min(w.value, h.value) / 240)
        : weight.value,
  };
  if (tool.value === "pen") drag.mark.points = [];
}
function move(e: PointerEvent) {
  const prev = pointers.get(e.pointerId);
  if (!prev) return;
  const pos = screen(e);
  pointers.set(e.pointerId, pos);
  if (pointers.size === 2) {
    const other = [...pointers.entries()].find(
      ([id]) => id !== e.pointerId,
    )![1];
    zoom(
      center(prev, other),
      center(pos, other),
      distance(pos, other) / Math.max(1, distance(prev, other)),
    );
    return;
  }
  const d = drag;
  if (!d) return;
  if (d.mode === "pan") {
    zoom(prev, pos, 1);
    return;
  }
  const p = local(pos);
  if (!d.moved && distance(pos, d.last) < 4) return;
  d.moved = true;
  if (d.mode === "erase") {
    const item = marks.value[hit(p)];
    if (item?.kind !== "comment")
      d.preview = d.preview.filter((m) => m !== item);
  } else if (d.mode === "new") {
    const mark = d.mark!;
    if (mark.kind === "text") return;
    mark.b = p;
    mark.points?.push(p);
    d.preview[marks.value.length] = mark;
  } else {
    const mark = d.mark!;
    const { left, right, top, bottom } = bounds(mark);
    const dx = Math.max(-left, Math.min(w.value - right, p.x - d.start.x)),
      dy = Math.max(-top, Math.min(h.value - bottom, p.y - d.start.y));
    const transform = (q: Point) =>
      d.mode === "move"
        ? { x: q.x + dx, y: q.y + dy }
        : {
            x:
              left +
              ((q.x - left) * Math.max(1, p.x - left)) /
                Math.max(0.001, right - left),
            y:
              top +
              ((q.y - top) * Math.max(1, p.y - top)) /
                Math.max(0.001, bottom - top),
          };
    d.preview[d.index] = {
      ...mark,
      a: transform(mark.a),
      b: transform(mark.b),
      points: mark.points?.map(transform),
    };
  }
  render(d.preview);
}
function up(e: PointerEvent) {
  pointers.delete(e.pointerId);
  const d = drag;
  drag = undefined;
  if (!d) return;
  if (e.type === "pointercancel") {
    render();
    return;
  }
  if (d.mode === "pan") return;
  if (d.mode === "erase") {
    if (d.preview.length !== marks.value.length) commit(d.preview);
    return;
  }
  const mark = d.mark!;
  if (
    (d.mode === "new" || !d.moved) &&
    (mark.kind === "comment" || mark.kind === "text")
  ) {
    open(mark, d.index);
    return;
  }
  if (d.moved) commit(d.preview);
}
function key(e: KeyboardEvent) {
  if (e.type === "keydown" && e.key === "Escape") {
    e.preventDefault();
    e.stopImmediatePropagation();
    if (popup.value) {
      popup.value = undefined;
      render();
    } else emit("close");
    return;
  }
  if (e.target instanceof HTMLTextAreaElement || props.readonly) return;
  if (e.code === "Space") {
    space.value = e.type === "keydown";
    e.preventDefault();
  }
  if (e.type !== "keydown" || drag || popup.value) return;
  const k = e.key.toLowerCase();
  if ((e.ctrlKey || e.metaKey) && ["z", "y"].includes(k)) {
    e.preventDefault();
    step(k === "z" && !e.shiftKey);
  }
  if (selected.value >= 0 && ["delete", "backspace"].includes(k)) {
    e.preventDefault();
    remove(selected.value);
  }
}
watch(tool, () => {
  selected.value = -1;
  render();
});
const resize = () => fit();
onMounted(async () => {
  stage.value?.focus();
  window.addEventListener("keydown", key, true);
  window.addEventListener("keyup", key, true);
  window.addEventListener("resize", resize);
  image.src = props.src;
  try {
    await image.decode();
    if (!canvas.value) return;
    canvas.value.width = w.value = image.naturalWidth;
    canvas.value.height = h.value = image.naturalHeight;
    fit();
    render();
  } catch {
    error.value = true;
  }
});
onBeforeUnmount(() => {
  window.removeEventListener("keydown", key, true);
  window.removeEventListener("keyup", key, true);
  window.removeEventListener("resize", resize);
});
</script>
<template>
  <Teleport to="body">
    <div
      ref="stage"
      class="annotation-stage"
      role="dialog"
      tabindex="-1"
      aria-modal="true"
      :aria-label="label('annotate')"
      @pointerdown="down"
      @pointermove="move"
      @pointerup="up"
      @pointercancel="up"
      @wheel.prevent="
        zoom(screen($event), screen($event), Math.exp(-$event.deltaY * 0.0015))
      "
      @keydown.stop
    >
      <canvas
        ref="canvas"
        :style="{
          left: x + 'px',
          top: y + 'px',
          width: w * scale + 'px',
          height: h * scale + 'px',
          cursor: space
            ? 'grab'
            : drawing || tool === 'comment'
            ? 'crosshair'
            : 'default',
        }"
        @dblclick="fit(Math.abs(scale - 1) > 0.001)"
      />
      <div v-if="error" class="error">{{ label("error") }}</div>
      <div class="top" @pointerdown.stop>
        <button
          v-if="!readonly && marks.length"
          @click="
            selected = -1;
            popup = undefined;
            commit([]);
          "
        >
          <v-icon>mdi-restore</v-icon>{{ label("reset") }}
        </button>
        <button :aria-label="label('close')" @click="emit('close')">
          <v-icon>mdi-close</v-icon>
        </button>
      </div>
      <div
        v-if="!readonly"
        ref="bar"
        class="tools"
        @pointerdown.stop
        @wheel.stop
      >
        <template v-if="!drawing">
          <button @click="tool = 'pen'">
            <v-icon>mdi-pencil-outline</v-icon>{{ label("annotate") }}
          </button>
          <button
            :class="{ active: tool === 'comment' }"
            @click="tool = tool === 'comment' ? 'view' : 'comment'"
          >
            <v-icon>mdi-comment-plus-outline</v-icon>{{ label("comment") }}
          </button>
        </template>
        <template v-else>
          <button
            v-for="(icon, id) in tools"
            :key="id"
            :class="{ active: tool === id }"
            :title="label(id)"
            :aria-label="label(id)"
            @click="tool = id"
          >
            <v-icon>{{ icon }}</v-icon>
          </button>
          <span class="divider" />
          <button
            v-for="c in [
              '#f04444',
              '#ffbd16',
              '#25bd76',
              '#268aff',
              '#ffffff',
              '#171717',
            ]"
            :key="c"
            class="swatch"
            :style="{ background: c }"
            :class="{ chosen: color === c }"
            :aria-label="label('color') + c"
            @click="
              color = c;
              applyStyle();
            "
          />
          <input
            v-model="color"
            type="color"
            :title="label('color')"
            @change="applyStyle"
          />
          <input
            v-model.number="weight"
            type="range"
            min="1"
            max="32"
            :title="label('weight')"
            @change="applyStyle"
          />
          <button
            :title="label('undo')"
            :disabled="!undo.length"
            @click="step(true)"
          >
            <v-icon>mdi-undo</v-icon>
          </button>
          <button
            :title="label('redo')"
            :disabled="!redo.length"
            @click="step(false)"
          >
            <v-icon>mdi-redo</v-icon>
          </button>
          <button
            v-if="selected >= 0"
            :title="label('delete')"
            @click="remove(selected)"
          >
            <v-icon>mdi-delete-outline</v-icon>
          </button>
          <button class="primary" @click="tool = 'view'">
            {{ label("done") }}
          </button>
        </template>
      </div>
      <form
        v-if="popup"
        ref="popupEl"
        :style="popupStyle"
        @submit.prevent="save"
        @pointerdown.stop
        @wheel.stop
      >
        <textarea
          v-model="popup.text"
          rows="3"
          :placeholder="label(popup.mark.kind)"
          @keydown.ctrl.enter.prevent="save"
        />
        <footer>
          <button
            v-if="popup.index >= 0"
            type="button"
            :title="label('delete')"
            @click="remove(popup.index)"
          >
            <v-icon>mdi-delete-outline</v-icon>
          </button>
          <button
            type="button"
            @click="
              popup = undefined;
              render();
            "
          >
            {{ tm("input.cancel") }}
          </button>
          <button class="primary" :disabled="!popup.text.trim()">
            {{ popup.index >= 0 ? tm("input.save") : label("add") }}
          </button>
        </footer>
      </form>
    </div>
  </Teleport>
</template>
<style scoped>
.annotation-stage {
  position: fixed;
  inset: 0;
  z-index: 10000;
  overflow: hidden;
  background: rgba(10, 12, 17, 0.89);
  outline: none;
  touch-action: none;
  user-select: none;
  color: white;
  font:
    14px system-ui,
    sans-serif;
}
canvas,
.tools,
.top,
form,
.error {
  position: absolute;
}
canvas {
  box-shadow: 0 5px 40px #0004;
}
.error {
  top: 45%;
  width: 100%;
  text-align: center;
}
.tools,
.top,
footer {
  display: flex;
  align-items: center;
  gap: 4px;
}
.tools,
form,
.top button {
  background: #26272af7;
  border: 1px solid #ffffff26;
  box-shadow: 0 6px 28px #0005;
}
.top {
  top: 12px;
  right: 14px;
}
.tools {
  bottom: max(16px, env(safe-area-inset-bottom));
  left: 50%;
  transform: translateX(-50%);
  padding: 6px;
  border-radius: 23px;
  width: max-content;
  max-width: 96%;
  flex-wrap: wrap;
  justify-content: center;
}
button {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 7px;
  border-radius: 18px;
  min-width: 34px;
  height: 34px;
  padding: 0 9px;
  color: inherit;
  white-space: nowrap;
}
button:hover,
.active {
  background: #ffffff24;
}
button:disabled {
  opacity: 0.38;
}
button.primary {
  background: #fff;
  color: #202124;
  padding: 0 14px;
}
button .v-icon {
  pointer-events: none;
  font-size: 19px;
}
.divider {
  width: 1px;
  height: 22px;
  background: #ffffff36;
  margin: 0 4px;
}
.swatch {
  min-width: 18px;
  height: 18px;
  padding: 0;
  border: 1px solid #ffffff40;
}
.chosen {
  outline: 2px solid white;
  outline-offset: 1px;
}
input[type="color"] {
  width: 26px;
  height: 28px;
  cursor: pointer;
}
input[type="range"] {
  width: 74px;
  accent-color: white;
}
form {
  width: min(300px, calc(100% - 16px));
  padding: 12px;
  border-radius: 16px;
  max-height: calc(100% - 16px);
  overflow: auto;
}
textarea {
  width: 100%;
  resize: none;
  color: white;
  outline: none;
  user-select: text;
  font-size: 16px;
}
footer {
  justify-content: flex-end;
}
@media (max-width: 600px) {
  button {
    padding: 0 6px;
  }
  .tools {
    gap: 5px;
  }
}
</style>

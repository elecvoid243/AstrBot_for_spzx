export type Point = { x: number; y: number };
export type Shape =
  | "pen"
  | "text"
  | "rectangle"
  | "ellipse"
  | "arrow"
  | "line"
  | "comment";
export interface Mark {
  kind: Shape;
  a: Point;
  b: Point;
  color: string;
  width: number;
  points?: Point[];
  text?: string;
}
export interface ImageEdits {
  marks: Mark[];
  thumbnail: string;
}
export function bounds({ a, b, points }: Mark) {
  let left = Math.min(a.x, b.x),
    right = Math.max(a.x, b.x),
    top = Math.min(a.y, b.y),
    bottom = Math.max(a.y, b.y);
  for (const p of points || []) {
    left = Math.min(left, p.x);
    right = Math.max(right, p.x);
    top = Math.min(top, p.y);
    bottom = Math.max(bottom, p.y);
  }
  return { left, top, right, bottom };
}

// All coordinates are source pixels. Preview transforms never enter the draft.
export function pathFor(mark: Mark) {
  const { kind, a, b, width } = mark;
  const path = new Path2D();
  if (kind === "ellipse") {
    path.ellipse(
      (a.x + b.x) / 2,
      (a.y + b.y) / 2,
      Math.abs(b.x - a.x) / 2,
      Math.abs(b.y - a.y) / 2,
      0,
      0,
      Math.PI * 2,
    );
  } else if (kind === "pen" || kind === "line" || kind === "arrow") {
    path.moveTo(a.x, a.y);
    for (const point of mark.points || []) path.lineTo(point.x, point.y);
    path.lineTo(b.x, b.y);
    if (kind === "arrow") {
      const angle = Math.atan2(b.y - a.y, b.x - a.x);
      const size = Math.min(Math.hypot(b.x - a.x, b.y - a.y) * 0.45, width * 5);
      for (const side of [-0.5, 0.5]) {
        path.moveTo(b.x, b.y);
        path.lineTo(
          b.x - size * Math.cos(angle + side),
          b.y - size * Math.sin(angle + side),
        );
      }
    }
  } else path.rect(a.x, a.y, b.x - a.x, b.y - a.y);
  return path;
}

export function pin(mark: Mark, w: number, h: number) {
  const { left, top } = bounds(mark);
  const radius = Math.min(Math.max(10, Math.min(w, h) / 42), w / 4, h / 4);
  return {
    x: Math.max(radius, Math.min(w - radius, left)),
    y: Math.max(radius, Math.min(h - radius, top)),
    radius,
  };
}

export function paint(
  ctx: CanvasRenderingContext2D,
  image: HTMLImageElement,
  marks: Mark[],
) {
  const w = image.naturalWidth,
    h = image.naturalHeight;
  ctx.clearRect(0, 0, w, h);
  ctx.drawImage(image, 0, 0);
  ctx.lineCap = ctx.lineJoin = "round";
  let number = 0;
  for (const mark of [
    ...marks.filter((m) => m.kind !== "comment"),
    ...marks.filter((m) => m.kind === "comment"),
  ]) {
    const { a, b, color, width, kind } = mark;
    ctx.save();
    ctx.strokeStyle = ctx.fillStyle = color;
    ctx.lineWidth = width;
    if (kind === "text") {
      const lines = mark.text?.split("\n") || [];
      const height = (b.y - a.y) / lines.length;
      ctx.font = height * 0.82 + "px sans-serif";
      ctx.textBaseline = "top";
      lines.forEach((line, i) =>
        ctx.fillText(line, a.x, a.y + i * height, b.x - a.x),
      );
    } else if (kind === "comment") {
      if (a.x !== b.x || a.y !== b.y) ctx.stroke(pathFor(mark));
      const { x, y, radius } = pin(mark, w, h);
      ctx.beginPath();
      ctx.arc(x, y, radius * 0.94, 0, Math.PI * 2);
      ctx.fill();
      ctx.strokeStyle = ctx.fillStyle = "white";
      ctx.lineWidth = radius * 0.12;
      ctx.stroke();
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.font = "bold " + radius * 1.15 + "px sans-serif";
      ctx.fillText(String(++number), x, y + radius * 0.06, radius * 1.6);
    } else ctx.stroke(pathFor(mark));
    ctx.restore();
  }
}

export async function compositeImage(url: string, name: string, marks: Mark[]) {
  const image = new Image();
  image.src = url;
  await image.decode();
  const canvas = document.createElement("canvas");
  canvas.width = image.naturalWidth;
  canvas.height = image.naturalHeight;
  paint(canvas.getContext("2d")!, image, marks);
  const blob = await new Promise<Blob>((resolve, reject) =>
    canvas.toBlob(
      (b) => (b ? resolve(b) : reject(new Error("Image encoding failed"))),
      "image/png",
    ),
  );
  return new File([blob], name.replace(/\.[^.]*$/, "") + ".png", {
    type: blob.type,
  });
}

// One JSON line preserves arbitrary newlines and delimiters in comment bodies.
const header = "[Image comments by image and marker number]";
export type ImageGroup = { image: number; comments: string[] };
export function formatImageComments(groups: ImageGroup[]) {
  return groups.length
    ? [
        header,
        ...groups.map(({ image, comments }) =>
          JSON.stringify({
            image,
            comments: comments.map((text, i) => ({ marker: i + 1, text })),
          }),
        ),
      ].join("\n")
    : "";
}
export function parseImageComments(text: string) {
  const fallback = { body: text, groups: [] as ImageGroup[] };
  const offset = text.lastIndexOf(header + "\n");
  if (offset < 0 || (offset > 0 && !text.slice(0, offset).endsWith("\n\n")))
    return fallback;
  try {
    const groups: ImageGroup[] = [];
    for (const line of text
      .slice(offset + header.length + 1)
      .trimEnd()
      .split("\n")) {
      const { image, comments } = JSON.parse(line);
      if (
        !Number.isSafeInteger(image) ||
        image <= (groups.at(-1)?.image || 0) ||
        !Array.isArray(comments) ||
        !comments.length ||
        comments.some(
          (c, i) => c.marker !== i + 1 || typeof c.text !== "string",
        )
      )
        return fallback;
      groups.push({ image, comments: comments.map((c) => c.text) });
    }
    return { body: text.slice(0, offset).trimEnd(), groups };
  } catch {
    return fallback;
  }
}

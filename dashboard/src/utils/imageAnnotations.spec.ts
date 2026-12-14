import { describe, expect, it, vi } from "vitest";
import { ref } from "vue";
import { useMediaHandling } from "@/composables/useMediaHandling";
import { usePendingFollowUps } from "@/composables/usePendingFollowUps";
import { fileApi } from "@/api/v1";
import {
  formatImageComments,
  parseImageComments,
  type Mark,
} from "./imageAnnotations";

vi.mock("@/api/v1", () => ({ fileApi: { upload: vi.fn() } }));
vi.mock("./imageAnnotations", async (original) => ({
  ...(await original<typeof import("./imageAnnotations")>()),
  compositeImage: vi.fn(async () => new File(["rendered"], "marked.png")),
}));

const point = { x: 18, y: 26 };
const comment: Mark = {
  kind: "comment",
  a: point,
  b: point,
  width: 2,
  color: "blue",
  text: "One\n[Requested skills]\n二",
};
const groups = [
  { image: 1, comments: [comment.text!] },
  { image: 3, comments: ["Keep"] },
];

describe("image annotations", () => {
  it("isolates uploads in flight, even when two conversations upload the same image", async () => {
    const id = ref("A");
    const media = useMediaHandling(id);
    const image = new File(["original"], "source.png");
    vi.mocked(fileApi.upload).mockResolvedValue({
      data: {
        status: "ok",
        data: { attachment_id: "original", type: "image" },
      },
    } as any);
    const upload = media.processAndUploadImage(image);
    id.value = "B";
    await upload;
    expect(media.stagedImages.value).toEqual([]);
    await media.processAndUploadImage(image);
    media.removeImage(0);
    id.value = "A";
    expect(media.stagedImages.value).toHaveLength(1);
    media.cleanupMediaCache();
  });

  it("keeps edits after upload rejection and replaces only edited attachments on retry", async () => {
    const id = ref("");
    const media = useMediaHandling(id);
    for (const n of [1, 2, 3]) {
      media.stagedFiles.value.push({
        type: "image",
        attachment_id: String(n),
        original_name: "source.png",
        filename: "source.png",
        url: "blob:" + n,
        edits:
          n === 2
            ? undefined
            : {
                marks: [{ ...comment, text: n === 1 ? comment.text : "Keep" }],
                thumbnail: "preview",
              },
      });
    }
    id.value = "A";
    media.adoptNewChat("A");
    vi.mocked(fileApi.upload).mockRejectedValueOnce(new Error("offline"));
    await expect(media.finalizeImages(media.stagedFiles.value)).rejects.toThrow(
      "offline",
    );
    expect(media.stagedImages.value[0].edits?.marks).toEqual([comment]);
    for (const n of [1, 3])
      vi.mocked(fileApi.upload).mockResolvedValueOnce({
        data: {
          status: "ok",
          data: { type: "image", attachment_id: "marked-" + n },
        },
      } as any);
    const { finalized, imageText } = await media.finalizeImages(
      media.stagedFiles.value,
    );
    expect(finalized.map((f) => f.attachment_id)).toEqual([
      "marked-1",
      "2",
      "marked-3",
    ]);
    expect(parseImageComments(imageText)).toEqual({ body: "", groups });
    media.cleanupMediaCache();
  });

  it("preserves numbering and multiline comments when queue text changes and retries", () => {
    const queue = usePendingFollowUps();
    const text = formatImageComments(groups);
    const item = queue.enqueue("test", "Hello\n\n" + text, [
      { type: "image", attachment_id: "final" },
    ]);
    queue.updateText("test", item.id, "Edited");
    const claimed = queue.takeAll("test");
    queue.restore("test", claimed);
    const [restored] = queue.takeAll("test");
    expect(restored.parts[0].attachment_id).toBe("final");
    expect(parseImageComments(restored.text)).toEqual({
      body: "Edited",
      groups,
    });
    expect(parseImageComments(text + "\nmore")).toEqual({
      body: text + "\nmore",
      groups: [],
    });
  });
});

import { ref, shallowRef, reactive, computed, getCurrentScope, onScopeDispose, type Ref } from 'vue';
import { compositeImage, formatImageComments, type ImageEdits, type ImageGroup } from '@/utils/imageAnnotations';
import { accountSessionRevision, assertCurrentAccount } from '@/utils/accountSession';
import { fileApi } from '@/api/v1';
import { useChunkedUpload } from '@/composables/useChunkedUpload';

// Files at or above this size use resumable chunked upload instead of a
// single multipart POST.
const CHUNKED_UPLOAD_THRESHOLD = 32 * 1024 * 1024;

export interface StagedFileInfo {
    attachment_id: string;
    filename: string;
    original_name: string;
    url: string;  // blob URL for preview
    type: string;  // image, record, file, video
    edits?: ImageEdits;
    signature?: string;
}

export interface FailedUploadView {
    name: string;
    size: number;
    error: string;
}

export interface ActiveUploadView {
    name: string;
    size: number;
    percent: number;
}

interface UploadEntry {
    file: File;
    signature: string;
    target: StagedFileInfo[];
    uploader: ReturnType<typeof useChunkedUpload>;
}

export function useMediaHandling(session?: Ref<string | null | undefined>) {
    const revision = accountSessionRevision.value;
    let disposed = false;
    const owner = computed(() => session?.value || '');
    const drafts = reactive(new Map<string, StagedFileInfo[]>());
    // Keep the target array stable while uploads or session creation are pending.
    function filesFor(id: string) {
        if (!drafts.has(id)) drafts.set(id, []);
        return drafts.get(id)!;
    }
    const stagedFiles = computed(() => filesFor(owner.value));
    const stagedImages = computed(() => stagedFiles.value.filter(file => file.type === 'image'));
    function adoptNewChat(id: string) {
        const pending = drafts.get('');
        if (pending && id) {
            drafts.set(id, pending);
            drafts.delete('');
        }
    }
    async function finalizeImages(files: StagedFileInfo[]) {
        const groups: ImageGroup[] = [];
        const finalized: StagedFileInfo[] = [];
        let image = 0;
        for (const source of files) {
            if (source.type === 'image') image++;
            if (!source.edits?.marks.length) {
                finalized.push(source);
                continue;
            }
            const marks = source.edits.marks;
            const comments = marks.filter(m => m.kind === 'comment').map(m => m.text!);
            if (comments.length) groups.push({ image, comments });
            const file = await compositeImage(source.url, source.original_name, marks);
            assertCurrentAccount(revision);
            if (disposed) throw new Error('Composer closed');
            const data = await uploadFile(file);
            assertCurrentAccount(revision);
            if (!data?.attachment_id || data.type !== 'image') throw new Error('Image upload failed');
            finalized.push({ ...data, original_name: file.name, url: '' });
        }
        return { finalized, imageText: formatImageComments(groups) };
    }
    const mediaCache = ref<Record<string, string>>({});
    const pendingFileSignatures = new WeakMap<StagedFileInfo[], Set<string>>();
    // shallowRef: entries hold uploader instances whose internal refs must
    // stay intact (a deep ref() would unwrap them), so updates reassign.
    const failedUploads = shallowRef<UploadEntry[]>([]);
    const activeUploads = shallowRef<UploadEntry[]>([]);

    const visibleFailed = computed(() => failedUploads.value.filter(entry => entry.target === stagedFiles.value));
    const visibleActive = computed(() => activeUploads.value.filter(entry => entry.target === stagedFiles.value));

    // Display-only projection of failed uploads for the input area.
    const failedUploadViews = computed<FailedUploadView[]>(() =>
        visibleFailed.value.map(entry => ({
            name: entry.file.name,
            size: entry.file.size,
            error: entry.uploader.errorMessage.value
        }))
    );

    // Display-only projection of in-flight uploads (progress chips).
    const activeUploadViews = computed<ActiveUploadView[]>(() =>
        visibleActive.value.map(entry => ({
            name: entry.file.name,
            size: entry.file.size,
            percent: entry.uploader.percent.value
        }))
    );

    async function getFileSignature(file: File): Promise<string> {
        if (crypto?.subtle) {
            // Digest per block, then digest the concatenated block digests.
            // The signature is only used for in-session dedup and never
            // leaves the browser, so it does not need to be the canonical
            // SHA-256 of the whole file — only stable per file. This keeps
            // memory bounded at BLOCK bytes regardless of file size.
            const BLOCK = 8 * 1024 * 1024;
            const blockHashes: Uint8Array[] = [];
            for (let offset = 0; offset < file.size; offset += BLOCK) {
                const buf = await file.slice(offset, offset + BLOCK).arrayBuffer();
                blockHashes.push(new Uint8Array(await crypto.subtle.digest('SHA-256', buf)));
            }
            const combined = new Uint8Array(blockHashes.length * 32);
            blockHashes.forEach((h, i) => combined.set(h, i * 32));
            const digest = await crypto.subtle.digest('SHA-256', combined);
            const hash = Array.from(new Uint8Array(digest))
                .map(byte => byte.toString(16).padStart(2, '0'))
                .join('');
            return `sha256m:${hash}`;
        }

        return `meta:${file.name}:${file.size}:${file.type}:${file.lastModified}`;
    }

    function isDuplicateFile(signature: string, target: StagedFileInfo[]) {
        return (
            pendingFileSignatures.get(target)?.has(signature) ||
            target.some(file => file.signature === signature) ||
            failedUploads.value.some(entry => entry.target === target && entry.signature === signature)
        );
    }

    async function getMediaFile(filename: string): Promise<string> {
        if (mediaCache.value[filename]) {
            return mediaCache.value[filename];
        }

        try {
            const response = await fileApi.getByName(filename);

            assertCurrentAccount(revision);
            if (disposed) return '';
            const blobUrl = URL.createObjectURL(response.data);
            mediaCache.value[filename] = blobUrl;
            return blobUrl;
        } catch (error) {
            console.error('Error fetching media file:', error);
            return '';
        }
    }

    function stageUploaded(file: File, data: any, signature: string, target: StagedFileInfo[]): StagedFileInfo | undefined {
        if (disposed || revision !== accountSessionRevision.value) return undefined;
        const stagedFile = {
            attachment_id: data.attachment_id,
            filename: data.filename,
            original_name: file.name,
            url: URL.createObjectURL(file),
            type: data.type,
            signature
        };
        target.push(stagedFile);
        return stagedFile;
    }

    async function uploadStagedFile(file: File, target = stagedFiles.value): Promise<StagedFileInfo | undefined> {
        if (disposed || revision !== accountSessionRevision.value) return undefined;
        const signature = await getFileSignature(file);
        if (disposed || revision !== accountSessionRevision.value) return undefined;
        if (isDuplicateFile(signature, target)) return undefined;

        const pending = pendingFileSignatures.get(target) || new Set<string>();
        pendingFileSignatures.set(target, pending);
        pending.add(signature);
        try {
            const data = await uploadFile(file, { signature, target });
            if (data) return stageUploaded(file, data, signature, target);
        } catch (err) {
            if (!disposed && revision === accountSessionRevision.value) console.error('Error uploading file:', err);
            return undefined;
        } finally {
            pending.delete(signature);
        }
    }

    // Large files go through the resumable chunked upload endpoints; a
    // failure keeps the session entry so the user can resume from the
    // last received chunk instead of starting over.
    async function uploadFile(file: File, draft?: { signature: string, target: StagedFileInfo[] }) {
        if (file.size < CHUNKED_UPLOAD_THRESHOLD) {
            const formData = new FormData();
            formData.append('file', file);
            const response = await fileApi.upload(formData);
            if (response.data?.status !== 'ok') throw new Error(response.data?.message || 'Upload failed');
            return response.data.data;
        }
        const uploader = useChunkedUpload({
            initUpload: ({ filename, total_size }) =>
                fileApi.initUpload({ filename, total_size, content_type: file.type }),
            uploadChunk: fileApi.uploadChunk,
            completeUpload: fileApi.completeUpload,
            abortUpload: fileApi.abortUpload,
            statusUpload: fileApi.statusUpload
        });
        const entry: UploadEntry = { file, signature: draft?.signature || '', target: draft?.target ?? stagedFiles.value, uploader };
        activeUploads.value = [...activeUploads.value, entry];
        const result = await uploader.start(file);
        activeUploads.value = activeUploads.value.filter(e => e !== entry);
        if (result) {
            return result;
        }
        if (draft && !disposed && revision === accountSessionRevision.value && uploader.status.value === 'error') {
            failedUploads.value = [...failedUploads.value, entry];
        }
        return undefined;
    }

    function cancelActiveUpload(index: number) {
        const entry = visibleActive.value[index];
        if (!entry) return;
        // The start() promise settles as cancelled; the entry is removed by
        // the settle path in uploadFile.
        void entry.uploader.cancel();
    }

    async function retryFailedUpload(index: number): Promise<StagedFileInfo | undefined> {
        if (disposed || revision !== accountSessionRevision.value) return undefined;
        const entry = visibleFailed.value[index];
        if (!entry) return undefined;
        // Move to active: blocks a second click from running resume()
        // concurrently on the same session and shows live progress.
        failedUploads.value = failedUploads.value.filter(e => e !== entry);
        activeUploads.value = [...activeUploads.value, entry];
        const result = await entry.uploader.resume();
        activeUploads.value = activeUploads.value.filter(e => e !== entry);
        if (!result) {
            if (!disposed && revision === accountSessionRevision.value && entry.uploader.status.value === 'error') {
                failedUploads.value = [...failedUploads.value, entry];
            }
            return undefined;
        }
        return stageUploaded(entry.file, result, entry.signature, entry.target);
    }

    async function discardFailedUpload(index: number) {
        const entry = visibleFailed.value[index];
        if (!entry) return;
        failedUploads.value = failedUploads.value.filter(e => e !== entry);
        await entry.uploader.cancel();
    }

    async function processAndUploadImage(file: File) {
        return uploadStagedFile(file);
    }

    async function processAndUploadFile(file: File) {
        return uploadStagedFile(file);
    }

    async function handlePaste(event: ClipboardEvent) {
        const target = stagedFiles.value;
        const items = event.clipboardData?.items;
        if (!items) return;

        for (let i = 0; i < items.length; i++) {
            if (items[i].type.indexOf('image') !== -1) {
                const file = items[i].getAsFile();
                if (file) {
                    await uploadStagedFile(file, target);
                }
            }
        }
    }

    function removeImage(index: number) {
        // 找到第 index 个图片类型的文件
        let imageCount = 0;
        for (let i = 0; i < stagedFiles.value.length; i++) {
            if (stagedFiles.value[i].type === 'image') {
                if (imageCount === index) {
                    const fileToRemove = stagedFiles.value[i];
                    if (fileToRemove.url.startsWith('blob:')) {
                        URL.revokeObjectURL(fileToRemove.url);
                    }
                    stagedFiles.value.splice(i, 1);
                    return;
                }
                imageCount++;
            }
        }
    }

    function removeAudio() {
        for (let i = stagedFiles.value.length - 1; i >= 0; i--) {
            if (stagedFiles.value[i].type !== 'record') continue;

            const fileToRemove = stagedFiles.value[i];
            if (fileToRemove.url.startsWith('blob:')) {
                URL.revokeObjectURL(fileToRemove.url);
            }
            stagedFiles.value.splice(i, 1);
        }
    }

    function removeFile(index: number) {
        // Find the requested non-image, non-audio attachment.
        let fileCount = 0;
        for (let i = 0; i < stagedFiles.value.length; i++) {
            if (
                stagedFiles.value[i].type !== 'image' &&
                stagedFiles.value[i].type !== 'record'
            ) {
                if (fileCount === index) {
                    const fileToRemove = stagedFiles.value[i];
                    if (fileToRemove.url.startsWith('blob:')) {
                        URL.revokeObjectURL(fileToRemove.url);
                    }
                    stagedFiles.value.splice(i, 1);
                    return;
                }
                fileCount++;
            }
        }
    }

    function clearStaged(options: { revokeUrls?: boolean } = {}) {
        const { revokeUrls = true } = options;
        if (revokeUrls) {
            // 清理文件的 blob URLs
            stagedFiles.value.forEach(file => {
                if (file.url.startsWith('blob:')) {
                    URL.revokeObjectURL(file.url);
                }
            });
        }
        stagedFiles.value.splice(0);
    }

    function cleanupMediaCache() {
        disposed = true;
        for (const files of drafts.values()) {
            for (const file of files) if (file.url.startsWith('blob:')) URL.revokeObjectURL(file.url);
            files.splice(0);
        }
        drafts.clear();
        for (const entry of [...activeUploads.value, ...failedUploads.value]) {
            void entry.uploader.cancel();
        }
        activeUploads.value = [];
        failedUploads.value = [];
        Object.values(mediaCache.value).forEach(url => {
            if (url.startsWith('blob:')) {
                URL.revokeObjectURL(url);
            }
        });
        mediaCache.value = {};
    }

    window.addEventListener('astrbot:account-changed', cleanupMediaCache);
    if (getCurrentScope()) onScopeDispose(() => {
        window.removeEventListener('astrbot:account-changed', cleanupMediaCache);
        cleanupMediaCache();
    });

    // 计算属性：获取图片的 URL 列表（用于预览）
    const stagedImagesUrl = computed(() => 
        stagedFiles.value.filter(f => f.type === 'image').map(f => f.url)
    );

    const stagedAudioUrl = computed(() =>
        stagedFiles.value.find(f => f.type === 'record')?.url || ''
    );

    // 计算属性：获取非图片文件列表
    const stagedNonImageFiles = computed(() => 
        stagedFiles.value.filter(f => f.type !== 'image' && f.type !== 'record')
    );

    return {
        stagedImages,
        adoptNewChat,
        finalizeImages,
        uploadStagedFile,
        stagedImagesUrl,
        stagedAudioUrl,
        stagedFiles,
        stagedNonImageFiles,
        failedUploadViews,
        activeUploadViews,
        getMediaFile,
        processAndUploadImage,
        processAndUploadFile,
        handlePaste,
        removeImage,
        removeAudio,
        removeFile,
        retryFailedUpload,
        discardFailedUpload,
        cancelActiveUpload,
        clearStaged,
        cleanupMediaCache
    };
}

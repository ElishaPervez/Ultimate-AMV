import { convertFileSrc } from "@tauri-apps/api/core";

/**
 * Head pictures cut from the stills a scan saved, made only when needed:
 * a gallery tile asks for its thumbnail when it scrolls into view, never
 * before. Recently used stills and thumbnails stay in memory (a few dozen
 * stills, a few hundred small thumbnails); nothing is written to disk.
 */

const THUMB_SIZE = 160;
const MAX_STILLS = 16;
const MAX_THUMBS = 500;

class Lru<V> {
  private items = new Map<string, V>();
  constructor(private limit: number, private drop?: (value: V) => void) {}

  get(key: string): V | undefined {
    const value = this.items.get(key);
    if (value !== undefined) {
      this.items.delete(key);
      this.items.set(key, value);
    }
    return value;
  }

  set(key: string, value: V) {
    this.items.delete(key);
    this.items.set(key, value);
    while (this.items.size > this.limit) {
      const [oldest, old] = this.items.entries().next().value as [string, V];
      this.items.delete(oldest);
      this.drop?.(old);
    }
  }

  delete(key: string) {
    this.items.delete(key);
  }
}

const closeLater = (pending: Promise<ImageBitmap>) => {
  void pending.then((bitmap) => bitmap.close()).catch(() => undefined);
};

const stills = new Lru<Promise<ImageBitmap>>(MAX_STILLS, closeLater);
const thumbs = new Lru<Promise<ImageBitmap>>(MAX_THUMBS, closeLater);

async function decodeStill(still: string): Promise<ImageBitmap> {
  const response = await fetch(convertFileSrc(still));
  if (!response.ok) throw new Error("The scene's still could not be read.");
  return createImageBitmap(await response.blob());
}

function stillBitmap(still: string): Promise<ImageBitmap> {
  let pending = stills.get(still);
  if (!pending) {
    pending = decodeStill(still);
    stills.set(still, pending);
    pending.catch(() => stills.delete(still));
  }
  return pending;
}

function cropRect(cropBox: number[], bitmap: ImageBitmap) {
  const [x0, y0, x1, y1] = cropBox.map((value) => Math.round(value));
  const left = Math.max(0, Math.min(x0, bitmap.width - 1));
  const top = Math.max(0, Math.min(y0, bitmap.height - 1));
  return {
    left,
    top,
    width: Math.max(1, Math.min(x1, bitmap.width) - left),
    height: Math.max(1, Math.min(y1, bitmap.height) - top),
  };
}

/** The head's thumbnail (its padded cut-out, at most THUMB_SIZE on its long side). */
export function headThumb(still: string, cropBox: number[]): Promise<ImageBitmap> {
  const key = `${still}|${cropBox.join(",")}`;
  let pending = thumbs.get(key);
  if (!pending) {
    pending = stillBitmap(still).then((bitmap) => {
      const rect = cropRect(cropBox, bitmap);
      const scale = Math.min(1, THUMB_SIZE / Math.max(rect.width, rect.height));
      return createImageBitmap(bitmap, rect.left, rect.top, rect.width, rect.height, {
        resizeWidth: Math.max(1, Math.round(rect.width * scale)),
        resizeHeight: Math.max(1, Math.round(rect.height * scale)),
        resizeQuality: "medium",
      });
    });
    thumbs.set(key, pending);
    pending.catch(() => thumbs.delete(key));
  }
  return pending;
}

/** The head's padded cut-out at full size as PNG bytes: what "Add to card"
 * saves as a picture (the same crop the search compares). */
export async function headPng(still: string, cropBox: number[]): Promise<Uint8Array> {
  const bitmap = await stillBitmap(still);
  const rect = cropRect(cropBox, bitmap);
  const canvas = document.createElement("canvas");
  canvas.width = rect.width;
  canvas.height = rect.height;
  canvas.getContext("2d")?.drawImage(bitmap, rect.left, rect.top, rect.width, rect.height, 0, 0, rect.width, rect.height);
  const png = await new Promise<Blob | null>((resolve) => canvas.toBlob(resolve, "image/png"));
  if (!png) throw new Error("The head could not be cut out of the still.");
  return new Uint8Array(await png.arrayBuffer());
}

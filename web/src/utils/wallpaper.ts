/**
 * Wallpaper helpers — turn an uploaded image file into a storage-friendly
 * data URL.
 *
 * Why: a raw photo dropped into the background picker can be 3–8MB of base64,
 * which would blow the localStorage quota the moment we try to persist it.
 * We downscale to a sane longest edge and re-encode as JPEG, keeping the
 * backdrop crisp on a 1080p+ window while staying a few hundred KB at most.
 */

const MAX_EDGE = 1920;
const QUALITY = 0.85;

export function fileToWallpaper(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    if (!file.type.startsWith('image/')) {
      reject(new Error('not an image'));
      return;
    }
    const reader = new FileReader();
    reader.onerror = () => reject(new Error('read failed'));
    reader.onload = () => {
      const img = new Image();
      img.onerror = () => reject(new Error('decode failed'));
      img.onload = () => {
        const scale = Math.min(1, MAX_EDGE / Math.max(img.width, img.height));
        const width = Math.max(1, Math.round(img.width * scale));
        const height = Math.max(1, Math.round(img.height * scale));
        const canvas = document.createElement('canvas');
        canvas.width = width;
        canvas.height = height;
        const ctx = canvas.getContext('2d');
        if (!ctx) {
          reject(new Error('no canvas context'));
          return;
        }
        ctx.drawImage(img, 0, 0, width, height);
        try {
          resolve(canvas.toDataURL('image/jpeg', QUALITY));
        } catch {
          reject(new Error('encode failed'));
        }
      };
      img.src = reader.result as string;
    };
    reader.readAsDataURL(file);
  });
}

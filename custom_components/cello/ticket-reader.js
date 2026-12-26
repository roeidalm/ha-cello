// Images are decoded on this device. The browser never navigates to a scanned URL.
const formats = {
  qr: ["qr_code"],
  barcode: ["code_128", "code_39", "code_93", "ean_13", "ean_8", "itf", "upc_e", "aztec", "pdf417"],
};
const invalid = "לא זוהה קוד מתאים. צלמו כרטיס אחד מקרוב או הזינו את הקוד ידנית.";
const ambiguous = "זוהו כמה קודים שונים. צלמו רק את הקוד של הכרטיס המבוקש.";

function oneCode(codes) {
  const values = [...new Set(codes)];
  if (values.length > 1) throw Error(ambiguous);
  const [text] = values;
  if (typeof text !== "string" || !/^[!-~]{4,512}$/.test(text)) throw Error(invalid);
  return text;
}

async function nativeCodes(canvas, kind) {
  if (!globalThis.BarcodeDetector) return [];
  try {
    const supported = await BarcodeDetector.getSupportedFormats();
    const available = formats[kind].filter((format) => supported.includes(format));
    if (!available.length) return [];
    const detector = new BarcodeDetector({ formats: available });
    const results = await detector.detect(canvas);
    return results.filter((r) => available.includes(r.format)).map((r) => r.rawValue);
  } catch {
    // Safari and embedded browsers can expose the interface without an available decoder.
    return [];
  }
}

function scan(z, ctx, rect, kind, result) {
  const { data, width, height } = ctx.getImageData(...rect);
  const gray = new Uint8ClampedArray(width * height);
  for (let i = 0, j = 0; i < gray.length; ++i, j += 4) {
    gray[i] = (data[j] + 2 * data[j + 1] + data[j + 2]) >> 2;
  }
  const source = new z.RGBLuminanceSource(gray, width, height);
  const bitmap = new z.BinaryBitmap(new z.HybridBinarizer(source));
  const readers = kind === "qr" ? [z.QRCodeReader] : [
    z.Code128Reader, z.EAN13Reader, z.EAN8Reader, z.UPCEReader, z.Code93Reader,
    z.Code39Reader, z.ITFReader,
  ];
  for (const Reader of readers) {
    try {
      result.add(new Reader().decode(bitmap).getText());
    } catch {
      // Expected when this format does not match the current crop.
    }
  }
}

async function localCodes(canvas, kind) {
  const z = await import("./zxing.js?v=0.23.0");
  const codes = new Set();
  for (const rotate of kind === "barcode" ? [false, true] : [false]) {
    const input = rotate ? document.createElement("canvas") : canvas;
    if (rotate) {
      input.width = canvas.height;
      input.height = canvas.width;
    }
    try {
      const ctx = input.getContext("2d", { willReadFrequently: true });
      const { width: w, height: h } = input;
      if (rotate) {
        ctx.translate(w, 0);
        ctx.rotate(Math.PI / 2);
        ctx.drawImage(canvas, 0, 0);
      }
      scan(z, ctx, [0, 0, w, h], kind, codes);
      // A ticket photograph can contain adjacent codes. Never choose between distinct results.
      const halfWidth = Math.ceil(w * 0.54);
      const halfHeight = Math.ceil(h * 0.54);
      for (const rect of [
        [0, 0, w, halfHeight], [0, h - halfHeight, w, halfHeight],
        [0, 0, halfWidth, h], [w - halfWidth, 0, halfWidth, h],
      ]) {
        if (codes.size > 1) break;
        scan(z, ctx, rect, kind, codes);
      }
    } finally {
      if (rotate) input.width = input.height = 0;
    }
    if (codes.size) break;
  }
  return [...codes];
}

export async function decodeTicket(file, kind) {
  if (!Object.hasOwn(formats, kind) || !file || file.size < 1 || file.size > 16 * 1024 * 1024 ||
      !/^image\/(jpeg|png|webp|heic|heif|avif)$/i.test(file.type)) {
    throw Error("בחרו תמונת כרטיס תקינה בגודל עד 16 MB.");
  }
  const image = new Image();
  const canvas = document.createElement("canvas");
  const objectUrl = URL.createObjectURL(file);
  try {
    image.src = objectUrl;
    await image.decode();
    const w = image.naturalWidth, h = image.naturalHeight;
    if (!w || !h || w * h > 52000000) throw Error(invalid);
    const scale = Math.min(1, 1800 / Math.max(w, h));
    canvas.width = Math.round(w * scale);
    canvas.height = Math.round(h * scale);
    const ctx = canvas.getContext("2d", { willReadFrequently: true });
    ctx.fillStyle = "white";
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.drawImage(image, 0, 0, canvas.width, canvas.height);
    const codes = await nativeCodes(canvas, kind);
    return oneCode(codes.length ? codes : await localCodes(canvas, kind));
  } catch (error) {
    throw Error(error?.message === ambiguous ? ambiguous : invalid);
  } finally {
    URL.revokeObjectURL(objectUrl);
    image.removeAttribute("src");
    canvas.width = canvas.height = 0;
  }
}

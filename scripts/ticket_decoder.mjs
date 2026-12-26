// Optional offline decoder build and browser tests. Run in a fresh development directory:
// npm install --ignore-scripts --no-audit --save-exact esbuild@0.28.2 @zxing/library@0.23.0 ts-custom-error@3.3.1 playwright-core@1.66.1 bwip-js@4.11.4
// node /path/to/scripts/ticket_decoder.mjs          (add --write to regenerate assets)
import assert from "node:assert/strict";
import { readFileSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { resolve } from "node:path";

const dependency = createRequire(resolve("package.json"));
const { build } = dependency("esbuild");
const { chromium } = dependency("playwright-core");
const bwip = dependency("bwip-js");
const asset = name => new URL("../custom_components/cello/" + name, import.meta.url);
const read = path => readFileSync(path, "utf8");
for (const [name, version] of Object.entries({
  "@zxing/library": "0.23.0", "ts-custom-error": "3.3.1", esbuild: "0.28.2",
})) assert.equal(JSON.parse(read("node_modules/" + name + "/package.json")).version, version);

const symbols = [
  "BinaryBitmap", "RGBLuminanceSource", "common/HybridBinarizer", "qrcode/QRCodeReader",
  "oned/Code128Reader", "oned/Code39Reader", "oned/Code93Reader", "oned/ITFReader",
  "oned/EAN13Reader", "oned/EAN8Reader", "oned/UPCEReader",
];
const source = symbols.map(s => "export { default as " + s.split("/").pop() +
  " } from '@zxing/library/esnext/core/" + s + ".js';").join("\n");
const bundle = await build({
  stdin: {contents: source, resolveDir: process.cwd()}, bundle: true, format: "esm",
  platform: "browser", target: "es2021", minify: true, legalComments: "none",
  metafile: true, write: false, outfile: "zxing.js",
  banner: {js: "/*! ZXing JS 0.23.0 (Apache-2.0) and ts-custom-error 3.3.1 (MIT). Minified reader subset. See ticket-licenses.txt. */"},
});
const notices = new Set();
for (const file of Object.keys(bundle.metafile.inputs)) {
  if (!file.startsWith("node_modules/")) continue;
  for (const m of read(file).matchAll(/^\s*\*?\s*(Copyright [^\n]+)$/gmi)) notices.add(m[1].trim());
}
const license = [
  "ZXing JS 0.23.0 · https://github.com/zxing-js/library",
  "Selected readers bundled and minified for local ticket decoding.",
  ...[...notices].sort(), read("node_modules/@zxing/library/LICENSE"),
  "ts-custom-error 3.3.1", read("node_modules/ts-custom-error/LICENSE"),
].join("\n").replace(/[ \t]+$/gm, "").trimEnd() + "\n";
for (const [name, text] of [["ticket-licenses.txt", license], ["zxing.js", bundle.outputFiles[0].text]]) {
  if (process.argv.includes("--write")) writeFileSync(asset(name), text);
  assert.ok(read(asset(name)) === text, "Packaged asset differs from build: " + name);
}

const browser = await chromium.launch({ channel: "chrome", headless: true });
try {
  const page = await browser.newPage({viewport: {width: 390, height: 844}});
  const outside = [];
  await page.route("**/*", route => {
    const url = new URL(route.request().url());
    if (url.origin === "https://mock.invalid") {
      if (url.pathname === "/") return route.fulfill({contentType: "text/html", body: "<!doctype html>"});
      const name = url.pathname.slice(1);
      if (["ticket-reader.js", "zxing.js"].includes(name))
        return route.fulfill({contentType: "application/javascript", body: read(asset(name))});
    }
    outside.push(url.href);
    return route.abort();
  });
  await page.goto("https://mock.invalid/");
  await page.evaluate(async () => {
    Object.defineProperty(window, "BarcodeDetector", {value: undefined, configurable: true});
    window.readFile = (await import("./ticket-reader.js")).decodeTicket;
  });
  const cases = [
    ["qrcode", "00170546"], ["qrcode", "https://ticket.invalid/scan?v=AE%20Y&pass=00012"],
    ["code128", "0000710890"], ["code128", "AB-00082"], ["code39", "HELLO"],
    ["code93", "HE23BOOK"], ["ean13", "0012345678905"], ["ean8", "12345670"],
    ["interleaved2of5", "00012345"], ["code128", "001128", "R"], ["qrcode", "QR-12345678", "R"],
    ["qrcode", "0000001", "N", "wrong"], ["code128", "0000001", "N", "wrong"],
    ["code93", "HE23BOOK", "N", "missing-checks"],
    ["qrcode", "001234", "N", "pair"], ["code128", "001234", "N", "pair"],
  ];
  for (const [bcid, text, rotate = "N", invalid] of cases) {
    const kind = (bcid === "qrcode") !== (invalid === "wrong") ? "qr" : "barcode";
    const inputs = invalid === "pair" ? [text, "009876"] : [text];
    const images = await Promise.all(inputs.map(async value => (await bwip.toBuffer({
      bcid, text: value, rotate, scale: 4, padding: 18, backgroundcolor: "FFFFFF",
      includecheck: bcid === "code93" && invalid !== "missing-checks",
      ...(bcid === "qrcode" ? {} : {height: 18}),
    })).toString("base64")));
    const decoded = await page.evaluate(async ([images, kind]) => {
      const canvas = document.createElement("canvas");
      for (const [index, base64] of images.entries()) {
        const img = new Image();
        img.src = "data:image/png;base64," + base64;
        await img.decode();
        if (!index) {
          canvas.width = images.length * img.width;
          canvas.height = img.height;
        }
        canvas.getContext("2d").drawImage(img, index * img.width, 0);
      }
      const file = await new Promise(resolve => canvas.toBlob(resolve));
      try { return await window.readFile(file, kind); }
      catch (error) {
        if (!/^לא זוהה|^זוהו כמה/.test(error.message)) throw error;
        return null;
      }
    }, [images, kind]);
    assert.equal(decoded, invalid ? null : text, bcid + " " + rotate + " " + (invalid || ""));
  }
  assert.deepEqual(outside, []);
  console.log("Bundle and licenses match. Browser image cases passed:", cases.length);
} finally {
  await browser.close();
}

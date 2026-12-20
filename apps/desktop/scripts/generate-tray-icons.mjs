/**
 * Tray icon generator — composites the unified octopus mark
 * (assets/ovo-mark.png) with a colored bottom-right status dot for every
 * DeviceAgent lifecycle state. PURE Node (zlib + hand-rolled PNG codec);
 * no canvas, no Electron, no image libraries.
 *
 *   node scripts/generate-tray-icons.mjs
 */

import { deflateSync, inflateSync } from "node:zlib";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const repoRoot = resolve(here, "..", "..", "..");
const sourceMark = join(repoRoot, "assets", "ovo-mark.png");
const outDir = join(repoRoot, "apps", "desktop", "assets");

const DOT_COLORS = {
  online: [16, 185, 129], // emerald-500
  reconnecting: [245, 158, 11], // amber-500
  needs_pairing: [139, 92, 246], // violet-500
  idle: [148, 163, 184], // slate-400
};

// -- minimal PNG decode (8-bit RGBA, non-interlaced) -------------------------

function decodePng(buffer) {
  if (buffer.readUInt32BE(0) !== 0x89504e47) throw new Error("not a PNG");
  let offset = 8;
  let width = 0;
  let height = 0;
  let colorType = 0;
  const idat = [];
  while (offset < buffer.length) {
    const length = buffer.readUInt32BE(offset);
    const type = buffer.toString("ascii", offset + 4, offset + 8);
    const data = buffer.subarray(offset + 8, offset + 8 + length);
    if (type === "IHDR") {
      width = data.readUInt32BE(0);
      height = data.readUInt32BE(4);
      colorType = data[9];
    } else if (type === "IDAT") {
      idat.push(data);
    } else if (type === "IEND") {
      break;
    }
    offset += 12 + length;
  }
  if (colorType !== 6) throw new Error(`expected RGBA (colorType 6), got ${colorType}`);
  const raw = inflateSync(Buffer.concat(idat));
  const bytesPerPixel = 4;
  const stride = width * bytesPerPixel;
  const out = Buffer.alloc(height * stride);
  let prev = Buffer.alloc(stride);
  for (let y = 0; y < height; y += 1) {
    const filter = raw[y * (stride + 1)];
    const line = Buffer.from(raw.subarray(y * (stride + 1) + 1, y * (stride + 1) + 1 + stride));
    const current = Buffer.alloc(stride);
    for (let x = 0; x < stride; x += 1) {
      const left = x >= bytesPerPixel ? current[x - bytesPerPixel] : 0;
      const up = prev[x];
      const upperLeft = x >= bytesPerPixel ? prev[x - bytesPerPixel] : 0;
      let value = line[x];
      if (filter === 1) value = (value + left) & 0xff;
      else if (filter === 2) value = (value + up) & 0xff;
      else if (filter === 3) value = (value + ((left + up) >> 1)) & 0xff;
      else if (filter === 4) {
        const p = left + up - upperLeft;
        const pa = Math.abs(p - left);
        const pb = Math.abs(p - up);
        const pc = Math.abs(p - upperLeft);
        const predictor = pa <= pb && pa <= pc ? left : pb <= pc ? up : upperLeft;
        value = (value + predictor) & 0xff;
      }
      current[x] = value;
    }
    current.copy(out, y * stride);
    prev = current;
  }
  return { width, height, pixels: out };
}

// -- minimal PNG encode (8-bit RGBA) ------------------------------------------

const crcTable = (() => {
  const table = new Int32Array(256);
  for (let n = 0; n < 256; n += 1) {
    let c = n;
    for (let k = 0; k < 8; k += 1) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    table[n] = c;
  }
  return table;
})();

function crc32(buffer) {
  let c = 0xffffffff;
  for (let i = 0; i < buffer.length; i += 1) {
    c = crcTable[(c ^ buffer[i]) & 0xff] ^ (c >>> 8);
  }
  return (c ^ 0xffffffff) >>> 0;
}

function chunk(type, data) {
  const length = Buffer.alloc(4);
  length.writeUInt32BE(data.length);
  const typeAndData = Buffer.concat([Buffer.from(type, "ascii"), data]);
  const crc = Buffer.alloc(4);
  crc.writeUInt32BE(crc32(typeAndData));
  return Buffer.concat([length, typeAndData, crc]);
}

function encodePng(width, height, pixels) {
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(width, 0);
  ihdr.writeUInt32BE(height, 4);
  ihdr[8] = 8; // bit depth
  ihdr[9] = 6; // color type RGBA
  const stride = width * 4;
  const raw = Buffer.alloc(height * (stride + 1));
  for (let y = 0; y < height; y += 1) {
    raw[y * (stride + 1)] = 0; // filter: none
    pixels.copy(raw, y * (stride + 1) + 1, y * stride, y * stride + stride);
  }
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    chunk("IHDR", ihdr),
    chunk("IDAT", deflateSync(raw, { level: 9 })),
    chunk("IEND", Buffer.alloc(0)),
  ]);
}

// -- compositing ---------------------------------------------------------------

function compositeWithDot(mark, color) {
  const { width, height, pixels } = decodePng(mark);
  const out = Buffer.from(pixels);
  // Dot geometry: 22% of the icon width, centered at the bottom-right corner
  // with a small margin; white ring for contrast on any background.
  const dotRadius = Math.round(width * 0.13);
  const margin = Math.round(width * 0.04);
  const cx = width - dotRadius - margin;
  const cy = height - dotRadius - margin;
  const ringRadius = dotRadius + Math.max(2, Math.round(width * 0.015));
  for (let y = 0; y < height; y += 1) {
    for (let x = 0; x < width; x += 1) {
      const distance = Math.hypot(x - cx, y - cy);
      const index = (y * width + x) * 4;
      if (distance <= dotRadius) {
        out[index] = color[0];
        out[index + 1] = color[1];
        out[index + 2] = color[2];
        out[index + 3] = 255;
      } else if (distance <= ringRadius) {
        out[index] = 255;
        out[index + 1] = 255;
        out[index + 2] = 255;
        out[index + 3] = 255;
      }
    }
  }
  return encodePng(width, height, out);
}

// -- main -----------------------------------------------------------------------

const mark = readFileSync(sourceMark);
mkdirSync(outDir, { recursive: true });
for (const [state, color] of Object.entries(DOT_COLORS)) {
  const png = compositeWithDot(mark, color);
  const target = join(outDir, `tray-${state}.png`);
  writeFileSync(target, png);
  console.log(`wrote ${target} (${png.length} bytes)`);
}
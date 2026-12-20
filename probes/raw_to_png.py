"""Convert the captured raw DRM framebuffer (legacy GETFB metadata) to PNG.

Real-device evidence from drmscreen on a MIX4 recovery device (msm_drm/DPU):
  legacy GETFB(fb_id=59) OK: w=1080 h=2400 pitch=4352 bpp=32 depth=24 handle=1
  -> 10444800 bytes (= 4352 * 2400), i.e. pitch has 32 bytes of row padding.

Per-pixel memory layout: 4 bytes = R,G,B,X (RGBX8888 little-endian),
verified against the real screen with a device photo on a MIX4 recovery device:
blue/red icons must NOT come out as orange/blue, so the channels are stored
R first, not B first. Row padding is stripped; channels are kept as RGB for PNG.
"""

import os

import numpy as np
from PIL import Image

_HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(_HERE, "frame.raw")
DST = os.path.join(_HERE, "frame.png")

WIDTH, HEIGHT, PITCH, BPP = 1080, 2400, 4352, 32
ROW_BYTES = WIDTH * (BPP // 8)

with open(SRC, "rb") as f:
    data = f.read()

assert len(data) == PITCH * HEIGHT, f"size {len(data)} != {PITCH * HEIGHT}"

# strip the 32-byte row padding: every PITCH bytes, keep the first ROW_BYTES
buf = np.frombuffer(data, dtype=np.uint8)
buf = buf.reshape(HEIGHT, PITCH)[:, :ROW_BYTES]          # (H, W*4)
rgbx = buf.reshape(HEIGHT, WIDTH, 4)                      # R,G,B,X
rgb = rgbx[:, :, [0, 1, 2]].copy()                        # RGBX8888 -> RGB (kept as-is)

im = Image.fromarray(rgb, "RGB")
im.save(DST, "PNG")

im.resize((WIDTH // 4, HEIGHT // 4), Image.BILINEAR).save(
    DST.replace(".png", "_small.png"), "PNG")

# Content check: a real frame must NOT be blank / all-black / all-white.
sample = rgb[: 1000].reshape(-1, 3)                      # first 1000 rows
uniq = len(np.unique(sample, axis=0))
nonblack = int((sample != 0).any(axis=1).sum())
nonwhite = int((sample != 255).any(axis=1).sum())
print(f"png={DST}")
print(f"mode={im.mode} size={im.size} unique_colors(first1000rows)={uniq}")
print(
    "nonblack/total=%d/%d  nonwhite/total=%d/%d"
    % (nonblack, len(sample), nonwhite, len(sample))
)
print(f"corner_tl={tuple(int(x) for x in rgb[0,0])} "
      f"center={tuple(int(x) for x in rgb[1200,540])} "
      f"bottom={tuple(int(x) for x in rgb[2399,540])}")
real = uniq > 50 and nonblack > len(sample) * 0.01 and nonwhite > len(sample) * 0.01
print("VERDICT_CONTENT: %s" % ("REAL_FRAME" if real else "BLANK_OR_UNIFORM"))

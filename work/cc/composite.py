"""Final Claude Code + Jolly clip.

Background and Jolly come from the Omni edit (upscaled to 1080p). Every pixel
inside the Claude Code window is pasted back from Anthropic's original
demo.gif frames, so the window is untouched. The loop point crossfades only the
background; the window restarts on a hard cut, just like the original GIF.
"""
import subprocess, sys
import numpy as np

OMNI = sys.argv[1]
OUT_RAW = sys.argv[2]
W, H, FPS, N, D = 1920, 1080, 24, 240, 12
GX, GY, GW, GH = 523, 93, 1397, 893          # gif placement at 1080p
SX = GW / 1552.0
SY = GH / 992.0
# window rect in gif coordinates (measured): x 44..1504, y 50..951, radius ~11
wx0, wx1 = GX + 44 * SX, GX + 1504 * SX
wy0, wy1 = GY + 50 * SY, GY + 951 * SY
rad = 11 * SX


def stream(cmd, w, h):
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE)
    size = w * h * 3
    while True:
        b = p.stdout.read(size)
        if len(b) < size:
            break
        yield np.frombuffer(b, np.uint8).reshape(h, w, 3)


omni = stream(["ffmpeg", "-loglevel", "error", "-i", OMNI, "-vf", f"scale={W}:{H}:flags=lanczos",
               "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], W, H)
gif = stream(["ffmpeg", "-loglevel", "error", "-i", "demo.gif", "-vf",
              f"fps={FPS},trim=0:10,setpts=PTS-STARTPTS,scale={GW}:{GH}:flags=lanczos",
              "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], GW, GH)

# anti-aliased rounded-rect mask (supersampled 4x)
ss = 4
yy, xx = np.mgrid[0:H * ss, 0:W * ss].astype(np.float32) / ss + 0.5 / ss
cx = np.clip(xx, wx0 + rad, wx1 - rad)
cy = np.clip(yy, wy0 + rad, wy1 - rad)
inside = ((xx - cx) ** 2 + (yy - cy) ** 2 <= rad ** 2) & (xx >= wx0) & (xx <= wx1) & (yy >= wy0) & (yy <= wy1)
mask = inside.reshape(H, ss, W, ss).mean((1, 3)).astype(np.float32)[..., None]
np.save("window_mask.npy", mask[..., 0])

def comp(bg, g):
    layer = bg.copy()
    layer[GY:GY + GH, GX:GX + GW] = g
    frame = bg * (1 - mask) + layer * mask
    return np.clip(frame + 0.5, 0, 255).astype(np.uint8).tobytes()


head_o, head_g, tail_o = [], [], []
body = open(OUT_RAW + ".body", "wb")
for i, (o, g) in enumerate(zip(omni, gif)):
    if i >= N:
        break
    if i < D:
        head_o.append(o.copy()); head_g.append(g.copy())
    elif i < N - D:
        body.write(comp(o.astype(np.float32), g))
    else:
        tail_o.append(o.copy())
body.close()
assert len(head_o) == D and len(tail_o) == D, (len(head_o), len(tail_o))
with open(OUT_RAW, "wb") as out:
    for j in range(D):
        t = (j + 1) / (D + 1)
        t = t * t * (3 - 2 * t)
        bg = tail_o[j].astype(np.float32) * (1 - t) + head_o[j].astype(np.float32) * t
        out.write(comp(bg, head_g[j]))
    with open(OUT_RAW + ".body", "rb") as b:
        while True:
            chunk = b.read(1 << 24)
            if not chunk:
                break
            out.write(chunk)
print("wrote", N - D, "frames")

#!/usr/bin/env python3
"""
filmfake.py (Filmfake) - film emulation for video (grain, halation, weave, dust).

Pipeline per frame (all float32, 16-bit in / 16-bit out, quality over speed):
  decode (ffmpeg, Lanczos scale to final size)  ->  linearise
  -> per-dye-layer softening (red softest, blue sharpest, like a real neg stack)
  -> red/orange halation from highlights (3 glow radii, in mm on the film gate)
  -> grain-driven image warp (edges "crawl" with the grain, so grain is IN the image)
  -> film contrast curve
  -> per-dye-layer clumpy grain applied multiplicatively (density domain), amplitude
     follows the *local* colour of each layer, so grain picks up the scene's colour
  -> shoulder + lift
  -> organic gate weave (smoothed random drift + small jitter, grain moves with the image)
  -> encode (ffmpeg)

Grain is generated at the OUTPUT resolution and sized in film units (microns on the
gate), so Super 16 is physically coarser than Super 35 at any output size.

Needs: ffmpeg + ffprobe on PATH, python 3, numpy, opencv-python.
"""
import argparse
import json
import math
import os
import subprocess
import sys
import time
from fractions import Fraction

import numpy as np
import cv2

cv2.setNumThreads(os.cpu_count() or 4)

# ----------------------------------------------------------------------------
# Presets. gate_h = exposed film height in mm, clump_um = visible grain clump
# size on the negative, blur_um = softness of the lens/emulsion system.
# ----------------------------------------------------------------------------
PRESETS = {
    "s35": dict(
        label="Super 35 (4-perf)", gate_h=18.7, clump_um=8.4, grain=0.20,
        blur_um=8.8, mono_mix=0.65, warp=0.27, halation=0.315, hal_thr=0.90,
        contrast=1.08, lift=0.004, floor_lo=0.55, floor_hi=0.25,
        post_blur_um=5.94, sharpen=0.7425, sharpen_um=14.0,
        gpost_blur_um=9.0),          # soften the grain only, so crystals read as soft particles, not pixels
    "3perf": dict(
        label="Super 35 (3-perf)", gate_h=13.9, clump_um=8.4, grain=0.23,
        blur_um=9.9, mono_mix=0.60, warp=0.25, halation=0.306, hal_thr=0.90,
        contrast=1.12, lift=0.006, floor_lo=0.60, floor_hi=0.25,
        post_blur_um=6.93, sharpen=0.825, sharpen_um=14.0),
    "s16": dict(
        label="Super 16", gate_h=7.41, clump_um=8.42, grain=0.21,
        blur_um=6.5, mono_mix=0.50, warp=0.12, halation=0.36, hal_thr=0.88,
        contrast=1.12, lift=0.010, floor_lo=0.70, floor_hi=0.30,
        post_blur_um=1.5, sharpen=0.55, sharpen_um=10.0,
        gpost_blur_um=0.49, gsharpen=1.90, gsharpen_um=16.3,   # shapes the grain only
        coarse=0.57, patchy=0.08, skew=0.05),
}

TOE = 0.008                       # soft toe so shadows still carry grain
CH_BLUR = (1.25, 1.00, 0.80)      # R (bottom layer, softest) .. B (top, sharpest)
HAL_MM = (0.02, 0.0625, 0.1875)    # halation glow sigmas on the film, in mm (half the original size: the 0.5 setting is the default)
HAL_W = (0.60, 0.28, 0.12)
HAL_TINT = (1.00, 0.16, 0.03)     # red/orange
# Gate weave: seeded noise, smoothed so it drifts like a real transport.
# (period in seconds, weight): slow drift, medium wander, fast pin-registration jitter.
WEAVE_OCT = ((2.0, 0.55), (0.55, 0.30), (0.16, 0.15))
WEAVE_Y_MM = 0.020     # vertical weave, ~std on the film gate, in mm (at --weave 1)
WEAVE_X_MM = 0.012     # horizontal is smaller than vertical on a real gate
WEAVE_ROT_DEG = 0.015  # tiny rotation
# Silver-halide grain model: crystal size classes (size multiple of the base clump radius,
# share of the grain). Big crystals are rarer but more sensitive, so they dominate the
# shadows; small ones carry the highlights. Every class is a thresholded random field, so
# grain only exists where the exposure is mid-way through that class's response.
HALIDE = ((0.30, 0.24), (0.50, 0.26), (0.80, 0.22), (1.30, 0.17), (2.10, 0.11))
EXP_LO, EXP_HI = math.log2(TOE), 1.0     # exposure range (stops) mapped to 0..1
EDGE_SOFT = 0.30                          # softness of crystal/cloud edges
PATCHY = 0.20                             # large-scale mottle in grain density
HAL_GAIN = 12.0                   # clipped video hides how hot real highlights were



# ----------------------------------------------------------------------------
# Optional GPU backend (NVIDIA CUDA via CuPy). Everything falls back to the CPU path
# (numpy + OpenCV) if CuPy or a CUDA device is missing, or if --no-gpu is given.
# Random numbers are always drawn on the CPU from the same seeds, then moved over, so
# the GPU and CPU paths produce the same grain.
# ----------------------------------------------------------------------------
GPU = False
cp = None
cndi = None
GRAIN_ON_GPU = False      # set by --grain-gen gpu: draw the random numbers on the card too


def use_gpu_pack():
    """Make an installed GPU pack (cupy + CUDA 12 libraries in a 'gpu' folder) importable. Returns the folder or None."""
    here = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
    cands = [os.path.join(here, "gpu"),
             os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "Filmfake", "gpu"),
             os.path.join(os.path.expanduser("~"), ".filmfake", "gpu")]
    for d in cands:
        if os.path.isdir(os.path.join(d, "cupy")):
            if d not in sys.path:
                sys.path.insert(0, d)
            # the NVIDIA runtime DLLs sit in gpu/nvidia/<name>/bin (and cupy/.libs); Windows must be told where
            dlls = [os.path.join(d, "cupy", ".libs")]
            nv = os.path.join(d, "nvidia")
            if os.path.isdir(nv):
                dlls += [os.path.join(nv, n, "bin") for n in sorted(os.listdir(nv))]
            for p in dlls:
                if os.path.isdir(p):
                    os.environ["PATH"] = p + os.pathsep + os.environ.get("PATH", "")
                    if sys.platform == "win32":
                        try:
                            getattr(os, "add_dll_directory")(p)
                        except OSError:
                            pass
            return d
    return None


def gpu_init(enable=True):
    global GPU, cp, cndi
    GPU = False
    if not enable:
        return False
    try:
        import warnings
        # CuPy warns when CUDA comes from pip packages rather than a full toolkit install.
        # It still works, so keep the console quiet.
        warnings.filterwarnings("ignore", message=".*CUDA path could not be detected.*")
        use_gpu_pack()
        import cupy as _cp
        import cupyx.scipy.ndimage as _nd
        _cp.cuda.runtime.getDeviceCount()
        _cp.zeros(4, _cp.float32).sum().item()        # force context creation / driver check
        cp, cndi, GPU = _cp, _nd, True
    except Exception as e:                                   # noqa: BLE001
        print(f"GPU not available ({type(e).__name__}: {str(e)[:120]}); using CPU.", file=sys.stderr)
    return GPU


def _xp():
    return cp if GPU else np


# ARRI LogC3 (EI 800) <-> scene-linear, from ARRI's published constants
_LC = dict(cut=0.010591, a=5.555556, b=0.052272, c=0.247190, d=0.385537, e=5.367655, f=0.092809)


def load_cube(path):
    """Read a 3D .cube LUT. Returns (table[b][g][r][3] float32, domain_min, domain_max)."""
    n, dmin, dmax, rows = 0, [0.0] * 3, [1.0] * 3, []
    with open(path, "r", errors="ignore") as fh:
        for line in fh:
            t = line.split("#")[0].strip()
            if not t:
                continue
            w = t.split()
            if w[0] == "LUT_3D_SIZE":
                n = int(w[1])
            elif w[0] == "LUT_1D_SIZE":
                raise SystemExit("1D .cube LUTs are not supported; use a 3D LUT (LUT_3D_SIZE).")
            elif w[0] == "DOMAIN_MIN":
                dmin = [float(v) for v in w[1:4]]
            elif w[0] == "DOMAIN_MAX":
                dmax = [float(v) for v in w[1:4]]
            elif w[0][0] in "-+.0123456789" and len(w) >= 3:
                rows.append([float(v) for v in w[:3]])
    if n < 2 or len(rows) != n ** 3:
        raise SystemExit(f"Could not read {path} as a 3D .cube LUT.")
    return np.asarray(rows, np.float32).reshape(n, n, n, 3), np.float32(dmin), np.float32(dmax)


def apply_lut(planes, lut):
    """Trilinear 3D LUT on three planes (numpy or cupy). Returns three planes."""
    xp = cp if _is_gpu(planes[0]) else np
    tab, dmin, dmax = lut
    n = tab.shape[0]
    tab = to_gpu(tab) if xp is not np else tab
    idx, i0, fr = [], [], []
    for c in range(3):
        v = xp.clip((planes[c] - dmin[c]) / (dmax[c] - dmin[c]), 0.0, 1.0) * (n - 1)
        a = xp.minimum(xp.floor(v).astype(np.int32), n - 2)
        i0.append(a)
        fr.append((v - a).astype(np.float32))
    out = xp.zeros(planes[0].shape + (3,), np.float32)
    for dr in (0, 1):
        for dg in (0, 1):
            for db in (0, 1):
                w = ((fr[0] if dr else 1 - fr[0]) * (fr[1] if dg else 1 - fr[1]) * (fr[2] if db else 1 - fr[2]))
                out += tab[i0[2] + db, i0[1] + dg, i0[0] + dr] * w[..., None]
    return [out[..., c] for c in range(3)]


def logc_decode(t):
    xp = cp if _is_gpu(t) else np
    k = _LC
    hi = (xp.power(np.float32(10.0), (t - k["d"]) / k["c"]) - k["b"]) / k["a"]
    lo = (t - k["f"]) / k["e"]
    return xp.where(t > k["e"] * k["cut"] + k["f"], hi, lo).astype(np.float32)


def logc_encode(x):
    xp = cp if _is_gpu(x) else np
    k = _LC
    x = xp.maximum(x, 0.0)
    hi = k["c"] * xp.log10(xp.maximum(k["a"] * x + k["b"], 1e-6)) + k["d"]
    lo = k["e"] * x + k["f"]
    return xp.where(x > k["cut"], hi, lo).astype(np.float32)


def make_rng(*seed):
    """Random generator for one frame. CPU (default): numpy, identical on CPU and GPU runs.
    GPU (--grain-gen gpu): cuRAND on the card, so no big arrays cross the PCIe bus."""
    if GPU and GRAIN_ON_GPU:
        s = int(np.random.SeedSequence([int(v) for v in seed]).generate_state(1)[0])
        return cp.random.default_rng(s)
    return np.random.default_rng([int(v) for v in seed])


def to_gpu(a):
    return cp.asarray(a) if GPU else a


def to_cpu(a):
    return cp.asnumpy(a) if GPU and not isinstance(a, np.ndarray) else a


def _is_gpu(a):
    return GPU and not isinstance(a, np.ndarray)

# ----------------------------------------------------------------------------
# Image helpers
# ----------------------------------------------------------------------------
def gblur(img, sigma):
    if sigma < 0.15:
        return img
    if _is_gpu(img):
        return cndi.gaussian_filter(img, sigma, mode="reflect", truncate=4.0)
    return cv2.GaussianBlur(img, (0, 0), sigmaX=sigma, sigmaY=sigma,
                            borderType=cv2.BORDER_REFLECT)


def resize(img, w, h, mode="area"):
    """cv2.resize equivalent that also works on GPU arrays (area / linear / cubic)."""
    if not _is_gpu(img):
        itp = {"area": cv2.INTER_AREA, "linear": cv2.INTER_LINEAR, "cubic": cv2.INTER_CUBIC}[mode]
        return cv2.resize(img, (w, h), interpolation=itp)
    ih, iw = img.shape[:2]
    if mode == "area" and ih % h == 0 and iw % w == 0:        # exact integer downsample: block mean
        fy, fx = ih // h, iw // w
        return img.reshape(h, fy, w, fx, *img.shape[2:]).mean(axis=(1, 3))
    order = 3 if mode == "cubic" else 1
    zoom = (h / ih, w / iw) + (1,) * (img.ndim - 2)
    if mode == "area":
        img = cndi.gaussian_filter(img, (0.5 * ih / h, 0.5 * iw / w) + (0,) * (img.ndim - 2), mode="reflect")
        order = 1
    return cndi.zoom(img, zoom, order=order, mode="reflect", grid_mode=True)


def big_blur(img, sigma):
    """Gaussian blur that downsamples first when the radius is large."""
    if sigma <= 12:
        return gblur(img, sigma)
    f = 2 ** int(math.floor(math.log2(sigma / 6.0)))
    h, w = img.shape[:2]
    small = resize(img, max(1, w // f), max(1, h // f), "area")
    small = gblur(small, sigma / f)
    return resize(small, w, h, "cubic")


def _catmull(p0, p1, p2, p3, f):
    return 0.5 * ((2 * p1) + (-p0 + p2) * f + (2 * p0 - 5 * p1 + 4 * p2 - p3) * f * f
                  + (-p0 + 3 * p1 - 3 * p2 + p3) * f ** 3)


def smooth_noise(seed, stream, t, period):
    """Band-limited random value at time t (seconds): seeded white noise on a lattice,
    joined with a Catmull-Rom spline so it is smooth and repeatable."""
    x = t / period
    k = int(math.floor(x))
    f = x - k
    pts = [np.random.default_rng([seed, 4242, stream, k + i + 1000]).standard_normal()
           for i in (-1, 0, 1, 2)]
    return _catmull(*pts, f)


def weave_offsets(seed, t):
    """(dx, dy, rot) as roughly unit-std values at time t."""
    res = []
    for axis in range(3):
        v = 0.0
        for o, (per, wt) in enumerate(WEAVE_OCT):
            v += wt * smooth_noise(seed, axis * 10 + o, t, per)
        res.append(v)
    return res


def unit(a):
    a -= a.mean()
    a /= (a.std() + 1e-8)
    return a


def grain_field(rng, h, w, size_px):
    """Unit-variance clumpy grain: fine crystals + clumps + coarse mottle."""
    out = np.zeros((h, w), np.float32)
    for mult, weight in ((0.55, 0.50), (1.00, 0.38), (2.20, 0.12)):
        n = rng.standard_normal((h, w), dtype=np.float32)
        n = unit(gblur(n, size_px * mult * 0.5))
        out += weight * n
    out = unit(out)
    out += 0.12 * (out * out - 1.0)          # slight skew: dense clumps, like silver halide
    return unit(out)


def soft_field(rng, h, w, size_px):
    n = rng.standard_normal((h, w), dtype=np.float32)
    return unit(gblur(n, max(size_px * 0.5, 0.2)))


def probit(p):
    """Approximate inverse normal CDF (logistic form, plenty for grain thresholds)."""
    xp = cp if _is_gpu(p) else np
    p = xp.clip(p, 1e-3, 1.0 - 1e-3)
    return xp.log(p / (1.0 - p)) * np.float32(1.0 / 1.702)


def smoothstep(x):
    x = (cp if _is_gpu(x) else np).clip(x, 0.0, 1.0)
    return x * x * (3.0 - 2.0 * x)


def amp_curve(y, floor_lo, floor_hi, peak=0.38, wlo=0.40, whi=0.32):
    """Grain visibility vs. density: strong in mids/shadows, tapering in highlights."""
    xp = cp if _is_gpu(y) else np
    d = xp.where(y < peak, (y - peak) / wlo, (y - peak) / whi)
    fl = xp.where(y < peak, floor_lo, floor_hi)
    return (fl + (1.0 - fl) * xp.exp(-d * d)).astype(np.float32)


# ----------------------------------------------------------------------------
# The emulation
# ----------------------------------------------------------------------------
# ----------------------------------------------------------------------------
# Dust and hair: procedural, deterministic per frame (so parallel workers agree).
# Dirt on the negative prints WHITE, dirt on the print itself prints BLACK; hairs in the
# gate hang around for a fraction of a second to a couple of seconds and tremble.
# ----------------------------------------------------------------------------
DUST = {
    # expected counts PER FRAME (everything lives for exactly one frame)
    # light: sparse, small and short only (a few hairs a minute); no large blobs.
    "light":  dict(specks=0.06, big=0.0,   hair=0.0025, size=0.85, hair_len=0.5, hair_w=0.75),
    # medium: what "light" used to be, plus the occasional large speck / full-length hair
    "medium": dict(specks=0.12, big=0.004, hair=0.003,  size=1.0,  hair_len=1.0, hair_w=1.0),
    "heavy":  dict(specks=1.20, big=0.035, hair=0.018,  size=1.0,  hair_len=1.0, hair_w=1.0),
}


def _blob(rng, r):
    """Irregular speck mask (float 0..1) with radius ~r px, drawn 4x then area-averaged."""
    ss = 4
    size = int(math.ceil(r * 2.6 + 4))
    tile = np.zeros((size * ss, size * ss), np.uint8)
    k = int(rng.integers(5, 9))
    ang = np.sort(rng.uniform(0, 2 * np.pi, k))
    rad = r * rng.uniform(0.55, 1.25, k)
    asp = rng.uniform(0.6, 1.6)
    c = size * ss / 2.0
    pts = np.stack([c + rad * np.cos(ang) * asp * ss, c + rad * np.sin(ang) / asp * ss], 1)
    cv2.fillPoly(tile, [pts.astype(np.int32)], 255, lineType=cv2.LINE_AA)
    m = cv2.resize(tile, (size, size), interpolation=cv2.INTER_AREA).astype(np.float32) / 255.0
    return gblur(m, 0.5)


def _stroke(pts, w):
    """Anti-aliased tapered polyline mask; w is a per-point width array. Returns (mask, x0, y0)."""
    ss = 4
    wmax = float(np.max(w))
    x0, y0 = int(np.floor(pts[:, 0].min() - wmax - 2)), int(np.floor(pts[:, 1].min() - wmax - 2))
    x1, y1 = int(np.ceil(pts[:, 0].max() + wmax + 2)), int(np.ceil(pts[:, 1].max() + wmax + 2))
    tile = np.zeros(((y1 - y0) * ss, (x1 - x0) * ss), np.uint8)
    p = np.round((pts - [x0, y0]) * ss).astype(np.int32)
    for i in range(len(p) - 1):
        cv2.line(tile, tuple(int(v) for v in p[i]), tuple(int(v) for v in p[i + 1]), 255,
                 thickness=max(1, int(round(w[i] * ss))), lineType=cv2.LINE_AA)
    m = cv2.resize(tile, (x1 - x0, y1 - y0), interpolation=cv2.INTER_AREA).astype(np.float32) / 255.0
    return gblur(m, 0.45), x0, y0


def _paste(img, mask, x0, y0, value, alpha):
    H, W = img.shape[:2]
    mh, mw = mask.shape
    xa, ya, xb, yb = max(x0, 0), max(y0, 0), min(x0 + mw, W), min(y0 + mh, H)
    if xa >= xb or ya >= yb:
        return
    a = (mask[ya - y0:yb - y0, xa - x0:xb - x0] * alpha)[..., None]
    reg = img[ya:yb, xa:xb]
    reg += (np.asarray(value, np.float32) - reg) * a


class Dust:
    """Every speck and hair lives for exactly ONE frame, seeded by the frame number."""

    def __init__(self, level, amount, W, H, seed, tint=(1.0, 1.0, 1.0)):
        self.cfg, self.amount, self.W, self.H, self.seed = DUST[level], amount, W, H, seed
        self.sc = H / 1080.0

    def apply(self, img, idx, t):
        sc, H, W = self.sc, self.H, self.W
        rng = np.random.default_rng([self.seed, 777, idx])
        # dust specks (an occasional frame gets a short burst, like a dirty splice)
        burst = 4 if rng.random() < 0.03 else 1
        n = rng.poisson(self.cfg["specks"] * self.amount * burst)
        nb = rng.poisson(self.cfg["big"] * self.amount)
        for i in range(n + nb):
            big = i >= n
            r = float(np.clip(rng.lognormal(math.log(4.0 if big else 1.1), 0.5 if big else 0.55),
                              0.5, 14.0 if big else 6.0)) * sc * self.cfg["size"]
            m = _blob(rng, max(r, 0.5))
            white = rng.random() < 0.55
            _paste(img, m, int(rng.uniform(0, W)) - m.shape[1] // 2, int(rng.uniform(0, H)) - m.shape[0] // 2,
                   1.0 if white else 0.02, rng.uniform(0.6, 1.0) if white else rng.uniform(0.5, 0.95))
        # hairs: a fresh roll every frame, so a hair never carries over to the next one
        hr = np.random.default_rng([self.seed, 555, idx])
        for _ in range(hr.poisson(self.cfg["hair"] * self.amount)):
            lk = self.cfg["hair_len"]
            L = float(np.clip(hr.lognormal(math.log(110), 0.6), 30, 480)) * sc * lk
            w0 = hr.uniform(0.9, 2.2) * sc * self.cfg["hair_w"]
            th, kap = hr.uniform(0, 2 * np.pi), hr.normal(0, 0.03)
            white, op = hr.random() < 0.3, hr.uniform(0.55, 0.9)
            x, y = hr.uniform(0.03, 0.97) * W, hr.uniform(0.03, 0.97) * H
            curl = hr.random() < 0.4
            step = 4.0 * sc
            m_ = max(3, int(L / step))
            pts = []
            for i_ in range(m_):
                pts.append((x + hr.normal(0, 0.25 * sc), y + hr.normal(0, 0.25 * sc)))
                kap += hr.normal(0, 0.05)
                kap *= 0.93
                if curl and i_ > 0.75 * m_:
                    kap += 0.06 * (1 if th >= 0 else -1)
                th += kap * (step / sc) * 0.6
                x += math.cos(th) * step
                y += math.sin(th) * step
            pts = np.array(pts, np.float64)
            tp = np.sin(np.pi * np.linspace(0.05, 0.95, len(pts)))
            wv = w0 * (0.5 + 0.5 * tp) * (1 + 0.15 * hr.normal(0, 1, len(pts)))
            mask, x0, y0 = _stroke(pts, np.clip(wv, 0.5 * sc, None))
            _paste(img, mask, x0, y0, 1.0 if white else 0.03, op)
        return img


class Film:
    def __init__(self, p, W, H, args):
        self.p, self.W, self.H, self.gamma = p, W, H, args.gamma
        pxmm = H / p["gate_h"]
        dv = max(-3.0, min(3.0, float(getattr(args, "develop", 0.0)))) / 3.0     # -1 (pull) .. +1 (push)
        self.size_px = p["clump_um"] / 1000.0 * pxmm * args.grain_size * (1.0 + DEVELOP_GRAIN_SIZE * dv)
        self.blur_px = p["blur_um"] / 1000.0 * pxmm * args.blur
        self.hal_radii = [r * pxmm * args.halation_size for r in HAL_MM]
        self.grain_amt = p["grain"] * args.grain * (1.0 + DEVELOP_GRAIN * dv)
        self.hal_amt = p["halation"] * args.halation * (1.0 + DEVELOP_HALATION * dv)
        self.fog = DEVELOP_FOG * dv
        # colour timing (printer lights) + tint: per-colour gains applied to the finished image in linear light.
        # Points are given toward red / green / blue (negative = toward cyan / magenta / yellow). The gains are
        # normalised to average 1 so timing changes colour only; overall brightness stays with the exposure control.
        tm = [float(getattr(args, "timing_" + k, 0.0)) for k in "rgb"]
        tn = max(-100.0, min(100.0, float(getattr(args, "tint", 0.0)))) / 100.0
        stops = [tm[i] * TIMING_POINT_STOPS + TINT_STOPS[i] * tn for i in range(3)]
        mean = 0.2126 * stops[0] + 0.7152 * stops[1] + 0.0722 * stops[2]       # keep luminance steady
        self.timing = None if all(abs(x) < 1e-9 for x in stops) else [2.0 ** (x - mean) for x in stops]
        self.warp_amt = p["warp"] * args.warp
        self.contrast = (1.0 + (p["contrast"] - 1.0) * args.contrast) * (1.0 + DEVELOP_CONTRAST * dv)
        self.weave = args.weave
        self.seed = args.seed
        self.pxmm = pxmm
        self.model = args.grain_model
        self.post_blur_px = p["post_blur_um"] / 1000.0 * pxmm * args.post_blur
        self.sharpen = p["sharpen"] * args.sharpen
        self.sharpen_px = p["sharpen_um"] / 1000.0 * pxmm * args.sharpen_size
        self.patchy = p.get("patchy", PATCHY) if args.patchy is None else args.patchy
        self.gshape = "gpost_blur_um" in p
        self.g_post_px = p.get("gpost_blur_um", 0.0) / 1000.0 * pxmm * args.post_blur
        self.g_sharp = p.get("gsharpen", 0.0) * args.sharpen
        self.g_sharp_px = p.get("gsharpen_um", 0.0) / 1000.0 * pxmm * args.sharpen_size
        self.edge = p.get("edge", EDGE_SOFT) if args.edge is None else args.edge
        self.skew = p.get("skew", 0.0)
        self.coarse = p.get("coarse", 0.0) if args.coarse is None else args.coarse
        sig_min = 0.5 * self.size_px * HALIDE[0][0]
        self.ss = args.supersample or (1 if sig_min >= 0.6 else 2)
        self.hal_norm = None
        self.logc_in = args.footage_kind == "logc"
        self.logc_out = args.out_kind == "logc"
        ev = max(-3.0, min(3.0, float(args.exposure)))
        self.exposure = 2.0 ** ev                         # exposure correction in stops, before the film stage
        self.hl_roll = self.logc_in or ev > 0.01          # highlights beyond 1.0 need a soft roll-off, not a clip
        self.roll_knee = 0.45 if self.logc_in else REC709_ROLL_KNEE
        self.lut = None
        if args.lut and self.logc_in and not self.logc_out:
            lt, lo, hi = load_cube(args.lut)
            self.lut = (lt, lo, hi)
        # Rec709-style output: the film's shoulder (highlight roll-off) comes BEFORE the grain, as on real
        # film where grain lives in the density itself; otherwise the roll-off would squash the grain flat.
        # (With a LUT the LUT has its own shoulder; for LogC output nothing is compressed.)
        self.pre_roll = self.hl_roll and not self.logc_out and self.lut is None
        # halation fires on the footage's own highlights: flat / low-contrast clips are
        # judged against their measured white, not against 1.0
        if self.logc_in:
            self.hal_thr = args.halation_thr or (p["hal_thr"] - LOGC_HAL_THR_DROP)
            self.hal_width = 1.0 - self.hal_thr
        else:
            self.hal_thr = args.halation_thr or REC709_HAL_THR
            self.hal_width = REC709_HAL_WIDTH
        self.hal_inv_scale = 1.0 / max(getattr(args, "hal_scale", 1.0), 0.05)
        # exposure compensation for halation (all 1.0 when exposure is untouched = unchanged look)
        self.hal_inv_scale *= 2.0 ** (-(HAL_EXP_DETECT if ev > 0 else 1.0) * ev)   # darkening keeps the original highlights glowing
        self.hal_amt *= 2.0 ** ((HAL_EXP_AMOUNT if ev > 0 else 1.3) * ev)   # darkening: glow keeps its proportion to the image
        self.dust = Dust(args.dust, args.dust_amount, W, H, args.dust_seed or (args.seed + 1000)) if args.dust != "off" else None
        self.gx, self.gy = np.meshgrid(np.arange(W, dtype=np.float32),
                                       np.arange(H, dtype=np.float32))
        if GPU:
            self.gx, self.gy = to_gpu(self.gx), to_gpu(self.gy)
        self.cache = None

    def _noise(self, rng):
        h, w, m = self.H, self.W, self.p["mono_mix"]
        if self.model == "halide":
            wx = to_gpu(soft_field(rng, h, w, self.size_px)) if self.warp_amt > 0 else None
            wy = to_gpu(soft_field(rng, h, w, self.size_px)) if self.warp_amt > 0 else None
            return None, wx, wy
        mono = grain_field(rng, h, w, self.size_px)
        layers = []
        for _ in range(3):
            n = grain_field(rng, h, w, self.size_px)
            layers.append(math.sqrt(1 - m) * n + math.sqrt(m) * mono)
        wx = soft_field(rng, h, w, self.size_px) if self.warp_amt > 0 else None
        wy = soft_field(rng, h, w, self.size_px) if self.warp_amt > 0 else None
        return layers, wx, wy

    def _halide_raw(self, rng, e_planes, hh, ww):
        """Raw signal-dependent grain (zero-mean, arbitrary scale) for 3 layers at hh x ww."""
        ss, m = self.ss, self.p["mono_mix"]
        xp = _xp() if (e_planes and _is_gpu(e_planes[0])) else np
        sig0 = 0.5 * self.size_px * ss
        acc = [xp.zeros((hh, ww), np.float32) for _ in range(3)]
        nk = len(HALIDE)

        def noise(sig):
            n = rng.standard_normal((hh, ww), dtype=np.float32)          # CPU RNG by default
            n = to_gpu(n) if xp is not np else n
            return unit(gblur(n, sig))

        for k, (sm, wt) in enumerate(HALIDE):
            sig = max(sig0 * sm, 0.3)
            wt = wt * (1.0 + self.coarse * (k - 2) / 2.0)   # shift share toward big crystals
            lo = 0.30 - 0.60 * k / (nk - 1)       # coarse crystals start responding earlier
            hi = 1.05 - 0.15 * k / (nk - 1)
            mono = noise(sig)
            for c in range(3):
                n = noise(sig)
                n = math.sqrt(1 - m) * n + math.sqrt(m) * mono
                ek = gblur(e_planes[c], sig * 0.7)
                pk = xp.clip((ek - lo) / (hi - lo), 0.0, 1.0)
                d = smoothstep((probit(pk) - n) / self.edge + 0.5)
                acc[c] += wt * (d - pk)
        if self.patchy > 0:
            cell = max(16, int(14 * sig0))
            gh, gw = max(2, hh // cell + 2), max(2, ww // cell + 2)
            pf = to_cpu(rng.standard_normal((gh, gw), dtype=np.float32))
            pf = cv2.resize(pf, (ww, hh), interpolation=cv2.INTER_CUBIC)     # tiny; keep on CPU
            pf = 1.0 + self.patchy * unit(pf)
            pf = to_gpu(pf) if xp is not np else pf
            for c in range(3):
                acc[c] *= pf
        return acc

    @staticmethod
    def _rolloff(x, knee=0.45):
        """Linear below the knee; above it highlights compress smoothly toward 1.0 instead of clipping."""
        xp = cp if _is_gpu(x) else np
        x = xp.maximum(x, 0.0)
        d = xp.maximum(x - knee, 0.0)
        return xp.where(x > knee, knee + d / (1.0 + d / (1.0 - knee)), x).astype(np.float32)

    def _shape(self, r):
        """Softness / sharpening applied to the GRAIN only (not the picture)."""
        if self.g_post_px > 0.05:
            r = gblur(r, self.g_post_px)
        if self.g_sharp > 0:
            r = r + self.g_sharp * (r - gblur(r, self.g_sharp_px))
        return r

    def _halide_norm(self):
        """Scale so grain std (in stops, at output resolution, mid-grey) is exactly 1."""
        ss = self.ss
        th, tw = 320, 320
        e_mid = np.full((th * ss, tw * ss), 0.58, np.float32)
        rng = np.random.default_rng([self.seed, 31337])
        raw = self._halide_raw(rng, [e_mid] * 3, th * ss, tw * ss)[0]      # numpy arrays in -> CPU path
        if ss > 1:
            raw = cv2.resize(raw, (tw, th), interpolation=cv2.INTER_AREA)
        if self.gshape:
            raw = self._shape(raw)
        return float(raw[24:-24, 24:-24].std()) + 1e-8

    def _halide_stops(self, P, group):
        ss = self.ss
        xp = _xp() if _is_gpu(P[0]) else np
        if self.hal_norm is None:
            self.hal_norm = self._halide_norm()
        # How much light each crystal layer saw. LogC highlights go well above 1.0 (windows are
        # often 2-3, i.e. 4+ stops over grey); real negative keeps its grain there, so for the
        # grain response those values are rolled off to the same range clipped video used.
        Pe = [self._rolloff(pl, self.roll_knee) for pl in P] if (self.hl_roll and not self.pre_roll) else P
        e = [xp.clip((xp.log2(xp.maximum(pl, 0.0) + TOE) - EXP_LO) / (EXP_HI - EXP_LO), 0.0, 1.0)
             for pl in Pe]
        hh, ww = self.H * ss, self.W * ss
        if ss > 1:
            e = [resize(pl, ww, hh, "linear") for pl in e]
        rng = make_rng(self.seed, group, 7)
        raw = self._halide_raw(rng, e, hh, ww)
        out = []
        for c in range(3):
            r = raw[c]
            if ss > 1:
                r = resize(r, self.W, self.H, "area")
            if self.gshape:
                r = self._shape(r)
            u = r * (1.0 / self.hal_norm)
            if self.skew:
                u = u + self.skew * (u * u - 1.0) * xp.minimum(1.0, xp.abs(u))   # tilt toward bright/dark clumps
            out.append(u * self.grain_amt)
        return out

    def process(self, frame16, rng, new_noise=True, t=0.0, group=0, idx=0):
        p, g = self.p, self.gamma
        xp = _xp()
        if new_noise or self.cache is None:
            self.cache = self._noise(rng)
        layers, wx, wy = self.cache

        f16 = to_gpu(frame16) if GPU else frame16
        v = f16.astype(np.float32) * (1.0 / 65535.0)
        if self.logc_in:
            lin = logc_decode(v) * self.exposure         # scene-linear, 0.18 = middle grey
        else:
            lin = xp.power(v, g)
            if self.exposure != 1.0:
                lin = lin * self.exposure
        P = [lin[..., c].copy() for c in range(3)]

        # 1. per-layer softening (red layer scatters most, blue least)
        for c in range(3):
            P[c] = gblur(P[c], self.blur_px * CH_BLUR[c])

        # 2. halation: bright areas bleed a red/orange glow
        if self.hal_amt > 0:
            peak = 0.8 * P[0] + 0.2 * P[1]      # halation is driven by red-layer exposure
            thr = self.hal_thr
            hl = xp.clip((peak * self.hal_inv_scale - thr) / self.hal_width, 0.0, 1.0)
            hl = hl * hl * (3.0 - 2.0 * hl) * HAL_GAIN
            glow = None
            for r, wt in zip(self.hal_radii, HAL_W):
                b = big_blur(hl, r) * wt
                glow = b if glow is None else glow + b
            for c in range(3):
                P[c] = P[c] + glow * (self.hal_amt * HAL_TINT[c])

        # 3. grain-driven warp: image detail is displaced by the grain structure
        if wx is not None:
            d = self.warp_amt * self.size_px
            if GPU:
                coords = xp.stack([self.gy + wy * d, self.gx + wx * d])
                P = [cndi.map_coordinates(pl, coords, order=3, mode="reflect") for pl in P]
            else:
                merged = cv2.merge(P)
                merged = cv2.remap(merged, self.gx + wx * d, self.gy + wy * d,
                                   cv2.INTER_CUBIC, borderMode=cv2.BORDER_REFLECT)
                P = list(cv2.split(merged))

        # 4. contrast (about mid grey, in stops)
        if abs(self.contrast - 1.0) > 1e-4:
            pivot = math.log2(0.18 + TOE)
            for c in range(3):
                s_ = xp.log2(xp.maximum(P[c], 0.0) + TOE)
                s_ = pivot + (s_ - pivot) * self.contrast
                P[c] = xp.maximum(xp.exp2(s_) - TOE, 0.0)

        if self.pre_roll:
            P = [self._rolloff(pl, self.roll_knee) for pl in P]
        # 5. grain, per dye layer, in the density (log) domain. Amplitude is looked up
        #    from the local colour of THAT layer, so grain takes on the scene's colour.
        inv_g = 1.0 / g
        if self.model == "halide":
            stops_l = self._halide_stops(P, group)
            for c in range(3):
                P[c] = xp.maximum((P[c] + TOE) * xp.exp2(stops_l[c]) - TOE, 0.0)
        else:
            if GPU and layers is not None:
                layers = [to_gpu(x) for x in layers]
            for c in range(3):
                yb = gblur(xp.power(xp.maximum(P[c], 0.0), inv_g), self.size_px * 1.5)
                amp = amp_curve(yb, p["floor_lo"], p["floor_hi"])
                stops = layers[c] * amp * self.grain_amt
                P[c] = xp.maximum((P[c] + TOE) * xp.exp2(stops) - TOE, 0.0)

        # 6. back to display: shoulder + black lift
        if abs(self.fog) > 1e-6:                           # push veils the blacks, pull deepens them
            P = [xp.maximum(pl + self.fog, 0.0) for pl in P]
        if self.timing is not None:                        # colour timing / tint
            P = [pl * g for pl, g in zip(P, self.timing)]
        out = []
        k = 0.85
        use_lut = self.lut is not None
        if use_lut:
            # your LUT does the LogC -> display conversion: hand it LogC, take its output as the picture
            sig = [xp.clip(logc_encode(pl), 0.0, 1.0) for pl in P]
            out = [xp.clip(y, 0.0, 1.0).astype(np.float32) for y in apply_lut(sig, self.lut)]
        for c in range(3 if not use_lut else 0):
            if self.logc_out:
                y = xp.clip(logc_encode(P[c]), 0.0, 1.0)        # stay in log for grading
            else:
                y = xp.power(xp.maximum(P[c], 0.0), inv_g)      # display (Rec709-style) with soft shoulder
                y = xp.where(y > k, k + (1 - k) * xp.tanh((y - k) / (1 - k)), y)
                y = p["lift"] + y * (1.0 - p["lift"])
            out.append(y.astype(np.float32))
        # 6b. scan/print softness over image + grain together, then the sharpening that
        #     brings back crispness with the grain "crunched in"
        if self.post_blur_px > 0.05:
            out = [gblur(y, self.post_blur_px) for y in out]
        if self.sharpen > 0:
            out = [y + self.sharpen * (y - gblur(y, self.sharpen_px)) for y in out]

        # back to the CPU for dust and gate weave (cheap, and uses OpenCV's Lanczos)
        img = np.ascontiguousarray(np.stack([to_cpu(y) for y in out], axis=-1))

        if self.dust is not None:
            img = self.dust.apply(img, idx, t)

        # 7. organic gate weave: the whole exposed frame (grain included) drifts together
        if self.weave > 0:
            wdx, wdy, wrot = weave_offsets(self.seed, t)
            m = cv2.getRotationMatrix2D((self.W / 2.0, self.H / 2.0),
                                        wrot * WEAVE_ROT_DEG * self.weave, 1.0)
            m[0, 2] += wdx * WEAVE_X_MM * self.pxmm * self.weave
            m[1, 2] += wdy * WEAVE_Y_MM * self.pxmm * self.weave
            img = cv2.warpAffine(img, m, (self.W, self.H), flags=cv2.INTER_LANCZOS4,
                                 borderMode=cv2.BORDER_REFLECT)
        return np.rint(np.clip(img, 0.0, 1.0) * 65535.0).astype("<u2")


# ----------------------------------------------------------------------------
# ffmpeg plumbing
# ----------------------------------------------------------------------------
def probe(path):
    out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_streams",
         "-show_format", "-of", "json", path])
    j = json.loads(out)
    s = j["streams"][0]
    w, h = int(s["width"]), int(s["height"])
    rot = 0
    if "rotate" in s.get("tags", {}):
        rot = int(s["tags"]["rotate"])
    for sd in s.get("side_data_list", []):
        if "rotation" in sd:
            rot = int(float(sd["rotation"]))
    if abs(rot) % 180 == 90:
        w, h = h, w
    fps = s.get("avg_frame_rate", "0/0")
    if fps in ("0/0", "", None):
        fps = s.get("r_frame_rate", "24/1")
    dur = float(s.get("duration") or j.get("format", {}).get("duration") or 0)
    has_audio = bool(subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
         "stream=index", "-of", "csv=p=0", path],
        capture_output=True, text=True).stdout.strip())
    return w, h, fps, dur, has_audio


def sample_white(a, W, H, fps_str, dur):
    """Measure the clip's own highlight level (red-weighted, linear) from a few frames
    spread across it. Returns a scale in (0.15..1]; 1 means 'normal' footage that reaches white."""
    span = a.duration or max(dur - a.start, 0)
    n = 10 if span > 1 else 1
    ts = [a.start + span * (i + 0.5) / n for i in range(n)] if span else [a.start]
    peaks = []
    for t in ts:
        try:
            raw = subprocess.run(
                ["ffmpeg", "-v", "error", "-nostdin", "-ss", f"{t:.3f}", "-i", a.input, "-an",
                 "-frames:v", "1", "-vf", f"scale=480:-2,format=rgb24", "-f", "rawvideo", "pipe:1"],
                capture_output=True, timeout=60).stdout
            ih = int(480 * H / W) // 2 * 2
            if len(raw) < 480 * ih * 3:
                continue
            f = np.frombuffer(raw[:480 * ih * 3], np.uint8).reshape(ih, 480, 3).astype(np.float32) / 255.0
            lin = np.power(f, a.gamma)
            peaks.append((0.8 * lin[..., 0] + 0.2 * lin[..., 1]).ravel())
        except Exception:
            continue
    if not peaks:
        return 1.0
    ref = float(np.percentile(np.concatenate(peaks), 99.7))
    scale = float(np.clip(ref / 0.95, 0.15, 1.0))
    if scale < 0.999:
        print(f"halation: footage is flat (highlights reach {ref:.2f} linear), "
              f"threshold adapted x{scale:.2f}", file=sys.stderr)
    return scale


def even(n):
    n = int(round(n))
    return n + (n % 2)


def out_size(iw, ih, a):
    if a.size:
        w, h = (int(v) for v in a.size.lower().split("x"))
    elif a.height:
        h, w = a.height, iw * a.height / ih
    elif a.width:
        w, h = a.width, ih * a.width / iw
    elif a.scale:
        w, h = iw * a.scale, ih * a.scale
    else:
        w, h = iw, ih
    return even(w), even(h)


YUV = ("scale=in_range=full:out_range=tv:out_color_matrix=bt709:"
       "flags=lanczos+accurate_rnd+full_chroma_int")
TAGS = ["-colorspace", "bt709", "-color_primaries", "bt709",
        "-color_trc", "bt709", "-color_range", "tv"]


TAGS_LOG = ["-color_range", "tv"]
_LUT_NAME = "ARRI_LogC2Video_Classic709_adobe3d_33.cube"                   # ARRI's official LogC3 -> Rec709
_LUT_DIRS = ([os.path.dirname(os.path.abspath(sys.executable))] if getattr(sys, "frozen", False) else []) + \
            [os.path.dirname(os.path.abspath(__file__)), os.path.join(os.path.expanduser("~"), ".filmfake")]
DEFAULT_LUT = next((os.path.join(d, _LUT_NAME) for d in _LUT_DIRS if os.path.exists(os.path.join(d, _LUT_NAME))),
                   os.path.join(_LUT_DIRS[0], _LUT_NAME))
LOGC_HAL_WHITE = 2.6          # scene-linear level where halation is at full strength (18% grey = 0.18)
DEVELOP_CONTRAST = 0.25       # push/pull: +-3 stops changes contrast slope by +-25%
DEVELOP_GRAIN = 0.55          # ...grain strength by +-45%
DEVELOP_GRAIN_SIZE = 0.10     # ...grain clump size by +-12%
DEVELOP_HALATION = 0.10       # ...halation bloom by +-10%
DEVELOP_FOG = 0.0006          # ...black density: push veils the blacks, pull deepens them (linear offset)
TIMING_POINT_STOPS = 0.2      # colour timing: one printer point moves that colour record by about this many stops
TINT_STOPS = (0.7, 0.1, -0.8)  # tint slider at full warm: stops on (R, G, B); full cold is the opposite. Sums to zero.
REC709_ROLL_KNEE = 0.55       # Rec709 + positive exposure: highlights above this compress softly instead of clipping
REC709_HAL_THR = 0.71         # Rec709: halation starts here (linear, red-weighted); above a bright window, below skin / wood
REC709_HAL_WIDTH = 0.12       # ...and reaches full strength this much higher
HAL_EXP_DETECT = 0.75         # exposure changes move the halation threshold only this fraction (log curve, in stops):
                              # the scene's own highlights decide where it glows, so lifting a dark clip does not
                              # make the whole frame halate
HAL_EXP_AMOUNT = 0.70         # ...and glow strength follows the exposure change by this fraction (in stops)
LOGC_HAL_THR_DROP = 0.35      # LogC: halation starts this much lower (in white-relative units) = a gradual ramp from ~+3 stops


def encoder_args(a, W, H):
    TAGS_ = TAGS_LOG if a.out_kind == "logc" else TAGS
    if a.format == "mp4":
        if a.crf is not None:
            rate = ["-crf", str(a.crf)]
            note = f"MP4 quality mode CRF {a.crf} (bitrate varies with the footage)"
        else:
            k = a.bitrate or int(round(16000 * ((W * H) / (1920 * 1080)) ** 0.8 / 100.0) * 100)
            rate = ["-b:v", f"{k}k", "-maxrate", f"{int(k * 1.3)}k", "-bufsize", f"{int(k * 2.5)}k"]
            note = f"MP4 target bitrate {k} kbps"
        print(note, file=sys.stderr)
        return ".mp4", (["-vf", YUV + ",format=yuv420p", "-c:v", "libx264", "-preset", "slow"] + rate +
                        ["-tune", "grain", "-profile:v", "high", "-pix_fmt", "yuv420p",
                         "-movflags", "+faststart"] + TAGS_ + ["-c:a", "aac", "-b:a", "192k"])
    if a.format in ("prores", "prores422", "prores422hq"):
        prof, pf = {"prores": ("4", "yuv444p10le"), "prores422": ("2", "yuv422p10le"),
                    "prores422hq": ("3", "yuv422p10le")}[a.format]
        return ".mov", (["-vf", YUV + f",format={pf}", "-c:v", "prores_ks", "-profile:v", prof,
                         "-vendor", "apl0", "-pix_fmt", pf] + TAGS_ + ["-c:a", "pcm_s16le"])
    return ".avi", ["-c:v", "ffv1", "-level", "3", "-coder", "1", "-context", "1",
                    "-g", "1", "-slices", "16", "-slicecrc", "1", "-pix_fmt", "gbrp16le",
                    "-c:a", "pcm_s16le"]


_W = {}


def _init_worker(p, W, H, a, fps, hold, threads):
    global GRAIN_ON_GPU
    cv2.setNumThreads(threads)
    gpu_init(not a.no_gpu)
    GRAIN_ON_GPU = a.grain_gen == "gpu"
    _W.update(film=Film(p, W, H, a), W=W, H=H, a=a, fps=fps, hold=hold)


def _work(idx, buf):
    w, a = _W, _W["a"]
    frame = np.frombuffer(buf, dtype="<u2").reshape(w["H"], w["W"], 3)
    group = idx // w["hold"]
    rng = make_rng(a.seed, group)
    out = w["film"].process(frame, rng, new_noise=True, t=(a.start + idx / w["fps"]), group=group, idx=idx)
    return out.tobytes()


def auto_workers(W, H, ss):
    n = os.cpu_count() or 1
    if GPU:
        # one card is shared: a few workers keep it fed while others do decode/dust/weave.
        # each worker holds roughly 25 full-size float32 planes (x ss^2) in video memory.
        try:
            free, _total = cp.cuda.runtime.memGetInfo()
            per = W * H * 4 * (14 * ss * ss + 20)
            by_vram = max(1, int(free * 0.75 // per))
        except Exception:
            by_vram = 2
        return max(1, min(4, by_vram, n))
    est = W * H * 4 * (20 * ss * ss + 30)          # rough bytes per worker
    try:
        import psutil
        fit = int(psutil.virtual_memory().available * 0.7 // est)
    except Exception:
        fit = 4
    return max(1, min(n, fit, 8))


def main(argv=None):
    ap = argparse.ArgumentParser(description="Filmfake - film emulation for video")
    ap.add_argument("input")
    ap.add_argument("-o", "--output")
    ap.add_argument("--preset", choices=list(PRESETS), default="s35")
    ap.add_argument("--format", choices=["mp4", "prores422", "prores422hq", "prores", "lossless"], default="mp4",
                    help="prores = ProRes 4444, prores422hq = 422 HQ, prores422 = 422")
    ap.add_argument("--crf", type=int, default=None,
                    help="mp4: use constant-quality CRF (e.g. 24) instead of a target bitrate")
    ap.add_argument("--bitrate", type=int, default=0,
                    help="mp4 target bitrate in kbps (default: ~16000 at 1080p, scaled with resolution)")
    g = ap.add_argument_group("output size (Lanczos; grain is generated AFTER scaling)")
    g.add_argument("--height", type=int)
    g.add_argument("--width", type=int)
    g.add_argument("--scale", type=float)
    g.add_argument("--size", help="WxH, e.g. 3840x2160")
    t = ap.add_argument_group("look multipliers (1.0 = preset)")
    t.add_argument("--grain", type=float, default=1.0, help="grain strength")
    t.add_argument("--grain-size", type=float, default=1.0)
    t.add_argument("--blur", type=float, default=1.0, help="source softening")
    t.add_argument("--halation", type=float, default=1.0)
    t.add_argument("--halation-size", type=float, default=1.0)
    t.add_argument("--contrast", type=float, default=1.0)
    t.add_argument("--weave", type=float, default=1.0,
                   help="gate weave amount (0 = off, 1 = subtle, 2-3 = obvious)")
    t.add_argument("--warp", type=float, default=1.0, help="grain-driven image displacement")
    ap.add_argument("--dust", choices=["off", "light", "medium", "heavy"], default="off",
                    help="random dust specks and gate hairs on the film")
    ap.add_argument("--dust-amount", type=float, default=1.0, help="multiplier on the dust preset")
    ap.add_argument("--dust-seed", type=int, default=0)
    ap.add_argument("--footage", choices=["rec709", "logc"], default="rec709",
                    help="what the input is: Rec709 video or ARRI LogC3 (EI 800)")
    ap.add_argument("--out-curve", choices=["auto", "rec709", "logc"], default="auto",
                    help="LogC input only. rec709 = finished look via the ARRI LUT; logc = stay in ARRI LogC3 "
                         "(auto: Rec709 for MP4, LogC for ProRes / AVI)")
    ap.add_argument("--lut", default="",
                    help="LogC input, Rec709 output: use this 3D .cube LUT (LogC3 in, display out) instead of the bundled ARRI one")
    ap.add_argument("--exposure", type=float, default=0.0,
                    help="exposure correction in stops (-3..+3), applied before the film stage; "
                         "highlights roll off softly instead of clipping")
    ap.add_argument("--tint", type=float, default=0.0,
                    help="tint -100 (cold, blue) .. +100 (warm, orange); 0 leaves the colour untouched")
    for k_, n_ in (("r", "red / cyan"), ("g", "green / magenta"), ("b", "blue / yellow")):
        ap.add_argument("--timing-" + k_, type=float, default=0.0,
                        help="colour timing (printer lights) in points, + toward " + n_.split(" / ")[0] +
                             ", - toward " + n_.split(" / ")[1] + "; about 0.2 stops per point, normally within +-12")
    ap.add_argument("--develop", type=float, default=0.0,
                    help="push (+) / pull (-) development in stops (-3..+3): contrast, grain and black density follow")
    ap.add_argument("--grain-gen", choices=["cpu", "gpu"], default="cpu",
                    help="where grain random numbers are made: cpu = same grain as a CPU render, "
                         "gpu = faster and uses the card more, slightly different grain pattern")
    ap.add_argument("--halation-thr", type=float, default=0.0,
                    help="halation threshold override (0..1, relative to the clip's own white; 0 = preset)")
    ap.add_argument("--hal-ref", type=float, default=0.0,
                    help="clip white level for halation (Rec709: 0..1 linear, 0 = measure it; LogC: scene-linear, default 2.6)")
    ap.add_argument("--hal-auto", action="store_true",
                    help="Rec709 only: measure the clip's brightest level and treat it as white for halation "
                         "(for flat, low-contrast Rec709 footage; off by default so unclipped scenes stay clean)")
    ap.add_argument("--no-hal-auto", dest="still_ref_off", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--no-gpu", action="store_true",
                    help="force the CPU path (default: use an NVIDIA GPU via CuPy if available)")
    ap.add_argument("--workers", type=int, default=0,
                    help="parallel frame workers (0 = auto from CPU cores and free RAM)")
    ap.add_argument("--draft", action="store_true",
                    help="fast preview quality (no grain supersampling, ~2.5x faster)")
    ap.add_argument("--grain-model", choices=["halide", "classic"], default="halide",
                    help="halide = size-varying, exposure-dependent crystals (default)")
    ap.add_argument("--supersample", type=int, default=0,
                    help="generate grain at Nx resolution then downsample (0 = auto)")
    ap.add_argument("--mono-mix", type=float, default=-1,
                    help="0 = fully independent colour grain, 1 = monochrome (default: preset)")
    ap.add_argument("--gate-h", type=float, default=0.0, help="override film gate height in mm")
    t.add_argument("--sharpen-size", type=float, default=1.0, help="sharpen radius multiplier")
    ap.add_argument("--patchy", type=float, default=None,
                    help="large-scale mottle in grain density (0 = perfectly even)")
    ap.add_argument("--edge", type=float, default=None,
                    help="crystal edge softness (higher = smoother, cloudier grain)")
    ap.add_argument("--coarse", type=float, default=None,
                    help="0..0.9: shift grain toward larger crystals (clumpier, heavier tail)")
    t.add_argument("--post-blur", type=float, default=1.0, help="blur over image+grain")
    t.add_argument("--sharpen", type=float, default=1.0, help="sharpen after the post blur")
    ap.add_argument("--grain-fps", type=float, default=0,
                    help="hold each grain pattern to this rate, e.g. 24 (0 = new grain every frame)")
    ap.add_argument("--gamma", type=float, default=2.4)
    ap.add_argument("--matrix", default="bt709", help="source YUV matrix (bt709, bt601, auto)")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--start", type=float, default=0.0)
    ap.add_argument("--suffix", default="", help="text added to the default output name (the window uses it for in/out sections)")
    ap.add_argument("--duration", type=float, default=0.0, help="render only N seconds (test)")
    ap.add_argument("--still", action="store_true",
                    help="process one frame, save a 16-bit PNG, and stop (fast tuning)")
    ap.add_argument("--no-audio", action="store_true")
    a = ap.parse_args(argv)

    iw, ih, fps_str, dur, has_audio = probe(a.input)
    a.footage_kind = a.footage
    if a.out_curve != "auto":
        a.out_kind = a.out_curve
    else:
        a.out_kind = "logc" if (a.footage_kind == "logc" and a.format != "mp4") else "rec709"
    if a.footage_kind == "rec709" and a.out_kind == "logc":
        a.out_kind = "rec709"
    if a.footage_kind == "logc" and a.out_kind == "rec709" and not a.lut:
        if os.path.exists(DEFAULT_LUT):
            a.lut = DEFAULT_LUT
        else:
            print("note: ARRI LUT file not found next to the script; using the built-in transform.",
                  file=sys.stderr)
    if a.lut and not os.path.exists(a.lut):
        raise SystemExit(f"LUT file not found: {a.lut}")
    if a.lut and (a.footage_kind != "logc" or a.out_kind == "logc"):
        print("note: --lut is only used for LogC input with Rec709 output; ignoring it.", file=sys.stderr)
        a.lut = ""
    print(f"input: {'ARRI LogC' if a.footage_kind == 'logc' else 'Rec709'}  ->  output: "
          f"{'LogC (for grading)' if a.out_kind == 'logc' else 'Rec709'}"
          + (f"  (LUT: {os.path.basename(a.lut)})" if a.lut else ""), file=sys.stderr)
    W, H = out_size(iw, ih, a)
    fps = float(Fraction(fps_str))
    p = dict(PRESETS[a.preset])
    if a.gate_h:
        p["gate_h"] = a.gate_h
    if a.mono_mix >= 0:
        p["mono_mix"] = min(a.mono_mix, 1.0)
    if a.draft and not a.supersample:
        a.supersample = 1
    gpu_init(not a.no_gpu)
    global GRAIN_ON_GPU
    GRAIN_ON_GPU = a.grain_gen == "gpu"
    if a.hal_ref > 0:
        a.hal_scale = a.hal_ref if a.footage_kind == "logc" else min(1.0, a.hal_ref / 0.95)
    elif a.footage_kind == "logc":
        a.hal_scale = LOGC_HAL_WHITE   # scene-linear: only highlights ~3.8 stops over grey and up glow
    elif a.halation > 0 and a.hal_auto:
        a.hal_scale = sample_white(a, W, H, fps_str, dur)
    else:
        a.hal_scale = 1.0
    film = Film(p, W, H, a)
    hold = max(1, round(fps / a.grain_fps)) if a.grain_fps else 1
    workers = 1 if a.still else (a.workers or auto_workers(W, H, film.ss))
    pool, pending = None, None
    if workers > 1:
        import multiprocessing as mp
        from collections import deque
        threads = max(1, (os.cpu_count() or 1) // workers)
        pool = mp.get_context("spawn").Pool(workers, initializer=_init_worker,
              initargs=(p, W, H, a, fps, hold, threads))
        pending = deque()
    mode = "GPU (CUDA via CuPy)" if GPU else "CPU"
    print(f"compute: {mode}, workers: {workers}, grain supersample: {film.ss}x", file=sys.stderr)
    ext, enc_opts = encoder_args(a, W, H)

    stem = os.path.splitext(a.input)[0]
    tag = f"{stem}_{a.preset}_{H}p{a.suffix}"
    out_path = a.output or (tag + ("_still.png" if a.still else ext))

    print(f"{p['label']}: {iw}x{ih} -> {W}x{H} @ {fps:.3f} fps | grain clump "
          f"{film.size_px:.2f}px, blur {film.blur_px:.2f}px", file=sys.stderr)

    vf = (f"fps={fps_str},scale={W}:{H}:flags=lanczos+accurate_rnd+full_chroma_int:"
          f"in_color_matrix={a.matrix}:out_range=full,format=rgb48le")
    dec_cmd = ["ffmpeg", "-v", "error", "-nostdin"]
    if a.start:
        dec_cmd += ["-ss", str(a.start)]
    dec_cmd += ["-i", a.input]
    if a.duration:
        dec_cmd += ["-t", str(a.duration)]
    dec_cmd += ["-an", "-sn", "-dn", "-vf", vf, "-f", "rawvideo", "-pix_fmt", "rgb48le", "pipe:1"]

    nbytes = W * H * 6
    dec = subprocess.Popen(dec_cmd, stdout=subprocess.PIPE, bufsize=nbytes * 2)

    enc = None
    if not a.still:
        enc_cmd = ["ffmpeg", "-y", "-v", "warning", "-hide_banner",
                   "-f", "rawvideo", "-pix_fmt", "rgb48le", "-s", f"{W}x{H}",
                   "-framerate", fps_str, "-i", "pipe:0"]
        use_audio = has_audio and not a.no_audio
        if use_audio:
            if a.start:
                enc_cmd += ["-ss", str(a.start)]
            if a.duration:
                enc_cmd += ["-t", str(a.duration)]
            enc_cmd += ["-i", a.input]
        enc_cmd += ["-map", "0:v"] + (["-map", "1:a:0"] if use_audio else [])
        enc_cmd += enc_opts + (["-shortest"] if use_audio else []) + [out_path]
        enc = subprocess.Popen(enc_cmd, stdin=subprocess.PIPE)

    total = int(round((a.duration or max(dur - a.start, 0)) * fps)) or 0
    hold = max(1, round(fps / a.grain_fps)) if a.grain_fps else 1
    buf = bytearray(nbytes)
    mv = memoryview(buf)
    idx, t0, done = 0, time.time(), 0

    def progress(n):
        if n and (n % 3 == 0 or n == total):
            el = time.time() - t0
            eta = (total - n) * el / n if total else 0
            sys.stderr.write(f"\r  frame {n}" + (f"/{total}" if total else "") +
                             f"  {n / el:.2f} fps" + (f"  ETA {eta / 60:.1f} min   " if total else "   "))
            sys.stderr.flush()

    try:
        while True:
            got = 0
            while got < nbytes:
                r = dec.stdout.readinto(mv[got:])
                if not r:
                    break
                got += r
            if got < nbytes:
                break
            if pool is not None:
                pending.append(pool.apply_async(_work, (idx, bytes(buf))))
                idx += 1
                while len(pending) >= workers * 2:
                    enc.stdin.write(pending.popleft().get())
                    done += 1
                progress(done)
                continue
            frame = np.frombuffer(buf, dtype="<u2").reshape(H, W, 3)
            rng = make_rng(a.seed, idx // hold)
            out = film.process(frame, rng, new_noise=(idx % hold == 0), t=(a.start + idx / fps), group=idx // hold, idx=idx)
            idx += 1
            if a.still:
                cv2.imwrite(out_path, np.ascontiguousarray(out[..., ::-1]))
                print(f"saved {out_path}", file=sys.stderr)
                dec.kill()
                return
            enc.stdin.write(out.tobytes())
            done += 1
            progress(done)
        while pending:
            enc.stdin.write(pending.popleft().get())
            done += 1
            progress(done)
    except BrokenPipeError:
        print("\nencoder closed early - see ffmpeg message above", file=sys.stderr)
    finally:
        if pool is not None:
            pool.terminate()
        if enc:
            try:
                enc.stdin.close()
            except Exception:
                pass
            enc.wait()
        dec.stdout.close()
        dec.wait()
    print(f"\ndone: {out_path}", file=sys.stderr)


if __name__ == "__main__":
    main()

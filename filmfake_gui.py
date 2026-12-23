#!/usr/bin/env python3
"""Filmfake - window version.

The window only builds the same command line the .bat builds and runs the existing engine
(filmfake.py), so the look is exactly the one you approved. Needs only the Python standard
library (tkinter) plus numpy / opencv, which the engine already needs.

    python filmfake_gui.py [clip1 clip2 ...]      (or drop clips onto the window)
"""
import sys
import os

# ---------------------------------------------------------------- packaged-exe engine dispatch
# In a packaged .exe there is no separate python to run filmfake.py with, so the exe runs
# itself as the engine when asked:  filmfake.exe --engine <clip> <options...>
if __name__ == "__main__":
    import multiprocessing
    multiprocessing.freeze_support()
    if len(sys.argv) > 1 and sys.argv[1] == "--engine":
        import filmfake
        sys.argv = ["filmfake"] + sys.argv[2:]
        filmfake.main()
        sys.exit(0)

import json
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import queue
import time
import base64
import importlib.util
import urllib.request
import zipfile

FROZEN = bool(getattr(sys, "frozen", False))
HERE = os.path.dirname(os.path.abspath(sys.executable if FROZEN else __file__))
ENGINE = os.path.join(HERE, "filmfake.py")
APP_NAME = "Filmfake"
VERSION = "1.0"
CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

# ================================================================ settings model (no Tk in here)

PRESETS = [("s35", "Super 35  (4-perf)", "finest grain, gentle halation"),
           ("3perf", "Super 35  (3-perf)", "a little coarser, more bite"),
           ("s16", "Super 16", "coarse, soft, strong halation")]
FORMATS = [("mp4", "MP4 high quality  (about 16 Mbps at 1080p)"),
           ("prores422hq", "ProRes 422 HQ  (.mov)"),
           ("prores422", "ProRes 422  (.mov)"),
           ("prores", "ProRes 4444  (.mov)"),
           ("lossless", "Lossless AVI  (FFV1, huge files)")]
SIZES = [("original", "Original size"), ("1080", "1080p"), ("1440", "1440p"),
         ("2160", "2160p (4K)"), ("custom", "Custom height...")]
WEAVES = [("off", "Off", 0.0), ("subtle", "Subtle", 1.0), ("medium", "Medium", 2.0), ("strong", "Strong", 3.5)]
DUSTS = [("off", "Off"), ("light", "Light"), ("medium", "Medium"), ("heavy", "Heavy")]
GRAIN_GENS = [("gpu", "GPU  (faster)"), ("cpu", "CPU  (same grain as a CPU-only render)")]

# (key, label, kind, default, engine flag, hint)   kind: mult | int | blank | check
ADVANCED = [
    ("grain", "Grain strength", "mult", "1.0", "--grain", "1.0 = preset"),
    ("grain_size", "Grain size", "mult", "1.0", "--grain-size", "1.0 = preset"),
    ("blur", "Source softening", "mult", "1.0", "--blur", "1.0 = preset"),
    ("halation", "Halation amount", "mult", "1.0", "--halation", "1.0 = preset"),
    ("halation_size", "Halation size", "mult", "1.0", "--halation-size", "1.0 = preset"),
    ("halation_thr", "Halation threshold", "blank", "", "--halation-thr", "blank = preset; lower = more glow"),
    ("contrast", "Contrast", "mult", "1.0", "--contrast", "1.0 = preset"),
    ("warp", "Grain-driven warp", "mult", "1.0", "--warp", "1.0 = preset"),
    ("post_blur", "Print softness", "mult", "1.0", "--post-blur", "1.0 = preset"),
    ("sharpen", "Sharpening", "mult", "1.0", "--sharpen", "1.0 = preset"),
    ("sharpen_size", "Sharpen radius", "mult", "1.0", "--sharpen-size", "1.0 = preset"),
    ("mono_mix", "Grain colour (0-1)", "blank", "", "--mono-mix", "0 = colour grain, 1 = mono; blank = preset"),
    ("grain_fps", "Hold grain at fps", "blank", "", "--grain-fps", "blank = new grain every frame"),
    ("dust_amount", "Dust amount", "mult", "1.0", "--dust-amount", "1.0 = preset"),
    ("seed", "Random seed", "int", "1", "--seed", "different seed, different grain"),
    ("bitrate", "MP4 bitrate (kbps)", "int", "0", "--bitrate", "0 = automatic"),
    ("workers", "Parallel workers", "int", "0", "--workers", "0 = automatic"),
]
ADV_CHECKS = [("hal_auto", "Judge halation from this clip's brightest level (flat Rec709 only)", "--hal-auto")]


def default_settings():
    return {
        "footage": "rec709",      # rec709 | logc
        "logc_out": "rec709",     # rec709 | logc   (LogC input only)
        "look": "arri",           # arri | custom   (LogC -> Rec709 only)
        "custom_lut": "",         # path of the user's own .cube when look == "custom"
        "preset": "s35",
        "exposure": 0.0,
        "develop": 0.0,
        "tint": 0.0,              # -100 cold .. +100 warm
        "tl_r": 0.0, "tl_g": 0.0, "tl_b": 0.0,     # colour timing, printer-light points toward R / G / B
        "size": "original",
        "custom_height": "1080",
        "fmt": "mp4",
        "quality": "final",       # final | draft
        "weave": "off",
        "dust": "off",
        "gpu": True,
        "gpu_grain": "gpu",
        "adv": {k: d for k, _l, _t, d, _f, _h in ADVANCED},
        "adv_checks": {k: False for k, _l, _f in ADV_CHECKS},
        "extra": "",
    }


def merged_settings(saved):
    """Defaults updated with whatever a saved look contains (old looks keep working)."""
    s = default_settings()
    if not isinstance(saved, dict):
        return s
    if saved.get("look") not in (None, "arri", "custom"):
        saved = dict(saved, look="arri")          # looks saved with the old bundled print LUT fall back to ARRI
    for k, v in saved.items():
        if k in ("adv", "adv_checks") and isinstance(v, dict):
            s[k].update({kk: vv for kk, vv in v.items() if kk in s[k]})
        elif k in s:
            s[k] = v
    return s


def _num(text, default=None):
    try:
        return float(str(text).strip())
    except (TypeError, ValueError):
        return default


def target_height(s):
    """Output height in pixels the engine will be asked for, or None for 'original'."""
    if s["size"] == "custom":
        h = _num(s["custom_height"])
        return int(h) if h and h >= 64 else None
    if s["size"] == "original":
        return None
    return int(s["size"])


def build_args(s):
    """The engine options for these settings (everything except the input clip)."""
    a = ["--footage", s["footage"]]
    if s["footage"] == "logc":
        if s["logc_out"] == "logc":
            a += ["--out-curve", "logc"]
        else:
            a += ["--out-curve", "rec709"]
            if s["look"] == "custom" and s.get("custom_lut"):
                a += ["--lut", s["custom_lut"]]
    a += ["--preset", s["preset"], "--format", s["fmt"]]
    h = target_height(s)
    if h:
        a += ["--height", str(h)]
    ex, dv = _num(s["exposure"], 0.0), _num(s["develop"], 0.0)
    if abs(ex) > 1e-6:
        a += ["--exposure", f"{ex:.2f}"]
    if abs(dv) > 1e-6:
        a += ["--develop", f"{dv:.2f}"]
    tn = _num(s.get("tint"), 0.0)
    if abs(tn) > 1e-6:
        a += ["--tint", f"{tn:.0f}"]
    for k, flag in (("tl_r", "--timing-r"), ("tl_g", "--timing-g"), ("tl_b", "--timing-b")):
        v = _num(s.get(k), 0.0)
        if abs(v) > 1e-6:
            a += [flag, f"{v:g}"]
    wv = {k: v for k, _l, v in WEAVES}.get(s["weave"], 0.0)
    a += ["--weave", f"{wv:g}"]
    if s["dust"] != "off":
        a += ["--dust", s["dust"]]
    if s["quality"] == "draft":
        a += ["--draft"]
    if not s["gpu"]:
        a += ["--no-gpu"]
    else:
        a += ["--grain-gen", s["gpu_grain"]]
    for key, _label, kind, default, flag, _hint in ADVANCED:
        raw = str(s["adv"].get(key, default)).strip()
        if raw == "" or raw == default:
            continue
        v = _num(raw)
        if v is None:
            continue
        if kind == "int":
            if int(v) == int(_num(default, 0)):
                continue
            a += [flag, str(int(v))]
        elif kind == "mult":
            if abs(v - float(default)) < 1e-9:
                continue
            a += [flag, f"{v:g}"]
        else:
            a += [flag, f"{v:g}"]
    for key, _label, flag in ADV_CHECKS:
        if s["adv_checks"].get(key):
            a += [flag]
    extra = (s.get("extra") or "").strip()
    if extra:
        try:
            a += shlex.split(extra, posix=(sys.platform != "win32"))
        except ValueError:
            a += extra.split()
    return a


def summary_line(s):
    """One readable line for a settings set."""
    foot = "Rec709"
    if s["footage"] == "logc":
        foot = "LogC kept" if s["logc_out"] == "logc" else ("LogC to custom LUT" if s["look"] == "custom" else "LogC to Rec709")
    pre = {k: l for k, l, _d in PRESETS}.get(s["preset"], s["preset"])
    fmt = str({k: l for k, l in FORMATS}.get(s["fmt"], s["fmt"])).split("  ")[0]
    return f"{foot} - {pre} - {fmt} - exposure {_num(s['exposure'], 0):+.1f} - develop {_num(s['develop'], 0):+.1f}"


def lut_problem(s):
    """Plain-words problem with the chosen custom LUT, or '' when fine / not used."""
    if s["footage"] != "logc" or s["logc_out"] != "rec709" or s["look"] != "custom":
        return ""
    p = s.get("custom_lut") or ""
    if not p:
        return "Custom LUT is selected but no file is chosen. Use Browse... under Colour transform."
    if not os.path.exists(p):
        return f"LUT file not found:\n{p}"
    try:
        with open(p, "r", errors="replace") as fh:
            head = fh.read(4000)
    except OSError as e:
        return f"Could not read the LUT file: {e}"
    if "LUT_3D_SIZE" not in head:
        return "That file is not a 3D .cube LUT (no LUT_3D_SIZE line)."
    return ""


def total_frames(info):
    return max(1, int(round(info["dur"] * info["fps"])))


def frame_seek_time(info, frame):
    """Seek time that lands on this (0-based) frame: a quarter frame early so rounding cannot skip to the next."""
    fps = info["fps"] or 24.0
    return max(0.0, (float(frame) - 0.25) / fps)


def frame_from_x(x, x0, x1, lo, hi):
    """Frame under a click: x0 / x1 are the pixel positions of the slider centre at its first / last frame."""
    if x1 <= x0 or hi <= lo:
        return int(lo)
    frac = min(1.0, max(0.0, (x - x0) / float(x1 - x0)))
    return int(round(lo + frac * (hi - lo)))


def orig_frame_cmd(clip, t, h, out_png):
    return ["ffmpeg", "-v", "error", "-y", "-ss", f"{t:.4f}", "-i", clip, "-frames:v", "1",
            "-vf", f"scale=-2:{h}:flags=lanczos", out_png]


def thumb_cmd(clip, t, width=240):
    return ["ffmpeg", "-v", "error", "-ss", f"{t:.4f}", "-i", clip, "-frames:v", "1",
            "-vf", f"scale={width}:-2:flags=fast_bilinear", "-f", "image2pipe", "-vcodec", "png", "-"]


class ThumbWorker(threading.Thread):
    """Makes small preview frames for the scrub pop-up. Only the newest request is ever worked on, so
    dragging fast never builds a backlog; results go into the queue as (("thumb", gen, frame), "png", bytes)."""

    def __init__(self, q):
        super().__init__(daemon=True)
        self.q, self.cv, self.req, self.gen = q, threading.Condition(), None, 0

    def request(self, clip, t, frame):
        with self.cv:
            self.gen += 1
            self.req = (self.gen, clip, t, frame)
            self.cv.notify()

    def run(self):
        while True:
            with self.cv:
                while self.req is None:
                    self.cv.wait()
                gen, clip, t, frame = self.req
                self.req = None
            try:
                out = run_hidden(thumb_cmd(clip, t), timeout=30).stdout
            except Exception:
                out = b""
            with self.cv:
                stale = self.req is not None
            if out and not stale:
                self.q.put((("thumb", gen, frame), "png", out))


def with_height(args, h):
    """Engine options with the output height replaced (used for the low-res preview only)."""
    out, skip = [], False
    for i, a in enumerate(args):
        if skip:
            skip = False
        elif a == "--height":
            skip = True
        else:
            out.append(a)
    return out + ["--height", str(int(h))]


def section_args(info, fin, fout):
    """Engine options that render only frames fin..fout (0-based, inclusive); [] = whole clip."""
    if fin is None and fout is None:
        return []
    total = total_frames(info)
    a = 0 if fin is None else int(fin)
    b = total - 1 if fout is None else int(fout)
    b = max(min(b, total - 1), a)
    n = b - a + 1
    fps = info["fps"] or 24.0
    return ["--start", f"{frame_seek_time(info, a):.4f}", "--duration", f"{(n - 0.25) / fps:.4f}",
            "--suffix", f"_f{a + 1}-{b + 1}"]


def io_text(info, fin, fout):
    """'in/out 308-408 / 2003  (101 frames)' for a clip, or '' when no section is set."""
    if fin is None and fout is None:
        return ""
    total = total_frames(info)
    a = 0 if fin is None else fin
    b = total - 1 if fout is None else fout
    b = max(b, a)
    return f"in/out {a + 1}-{b + 1} / {total}  ({b - a + 1} frames)"


def exposure_text(v):
    if abs(v) < 0.05:
        return "0  (as shot)"
    return f"{v:+.1f} stop{'' if abs(abs(v) - 1) < 0.05 else 's'}   (x{2 ** v:.2f} light)"


def tint_text(v):
    if abs(v) < 0.5:
        return "Neutral"
    return f"Warm {v:.0f}" if v > 0 else f"Cold {abs(v):.0f}"


def timing_text(v, pos, neg):
    if abs(v) < 0.5:
        return "0"
    return f"{v:+.0f} pt  ({pos if v > 0 else neg})"


def develop_text(v):
    if abs(v) < 0.05:
        return "Normal"
    return f"Push +{v:.1f}" if v > 0 else f"Pull -{abs(v):.1f}"


# ---------------------------------------------------------------- saved looks

def data_dir():
    """Folder for saved looks: next to the program if writable, else in the user's home."""
    for base in (HERE, os.path.join(os.path.expanduser("~"), ".filmfake")):
        d = os.path.join(base, "looks")
        try:
            os.makedirs(d, exist_ok=True)
            probe = os.path.join(d, ".w")
            with open(probe, "w") as fh:
                fh.write("x")
            os.remove(probe)
            return d
        except OSError:
            continue
    return tempfile.gettempdir()


def safe_name(name):
    n = re.sub(r'[\\/:*?"<>|]+', "_", name).strip().strip(".")
    return n[:60]


def list_looks(folder):
    try:
        return sorted(os.path.splitext(f)[0] for f in os.listdir(folder)
                      if f.lower().endswith(".json") and f.lower() != "last.json")
    except OSError:
        return []


def save_look(folder, name, s):
    with open(os.path.join(folder, safe_name(name) + ".json"), "w", encoding="utf-8") as fh:
        json.dump(s, fh, indent=1)


def load_look(folder, name):
    try:
        with open(os.path.join(folder, name + ".json"), "r", encoding="utf-8") as fh:
            return merged_settings(json.load(fh))
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------- tools and the engine process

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


def tools_dir():
    """Where Filmfake keeps ffmpeg when it has to fetch it itself (per user, no admin rights needed)."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
        return os.path.join(base, "Filmfake", "bin")
    return os.path.join(os.path.expanduser("~"), ".filmfake", "bin")


def tool_env():
    """PATH with the program folder, a bin/ folder and the downloaded-tools folder first, so ffmpeg is found."""
    env = dict(os.environ)
    extra = [HERE, os.path.join(HERE, "bin"), tools_dir()]
    env["PATH"] = os.pathsep.join(extra + [env.get("PATH", "")])
    return env


# ---------------------------------------------------------------- first-run ffmpeg download

def ffmpeg_sources():
    """Download addresses for a static Windows ffmpeg (GPL build: it includes the x264 encoder MP4 needs),
    best first. Filmfake does not redistribute ffmpeg: it fetches it, once, from its maintainers' own hosting."""
    srcs = []
    try:
        with urllib.request.urlopen("https://www.gyan.dev/ffmpeg/builds/release-version", timeout=15) as r:
            ver = r.read().decode("ascii", "replace").strip()
        if re.fullmatch(r"[0-9]+(\.[0-9]+){1,3}", ver):
            srcs.append(f"https://github.com/GyanD/codexffmpeg/releases/download/{ver}/ffmpeg-{ver}-essentials_build.zip")
    except Exception:
        pass
    srcs.append("https://github.com/BtbN/FFmpeg-Builds/releases/latest/download/ffmpeg-master-latest-win64-gpl.zip")
    return srcs


def download_file(url, dest, progress=None, cancel=None, timeout=30):
    """Stream a URL to a file. progress(done_bytes, total_bytes or 0); cancel() -> True stops it."""
    req = urllib.request.Request(url, headers={"User-Agent": "Filmfake"})
    with urllib.request.urlopen(req, timeout=timeout) as r, open(dest, "wb") as out:
        total = int(r.headers.get("Content-Length") or 0)
        done = 0
        while True:
            if cancel and cancel():
                raise InterruptedError("cancelled")
            chunk = r.read(256 * 1024)
            if not chunk:
                break
            out.write(chunk)
            done += len(chunk)
            if progress:
                progress(done, total)
    return dest


def extract_ffmpeg(zip_path, dest_dir):
    """Pull ffmpeg.exe and ffprobe.exe out of a downloaded zip (whatever folder they sit in) into dest_dir."""
    os.makedirs(dest_dir, exist_ok=True)
    found = set()
    with zipfile.ZipFile(zip_path) as zf:
        for name in zf.namelist():
            base = os.path.basename(name).lower()
            if base in ("ffmpeg.exe", "ffprobe.exe") and not name.endswith("/"):
                tmp = os.path.join(dest_dir, base + ".part")
                with zf.open(name) as src, open(tmp, "wb") as dst:
                    shutil.copyfileobj(src, dst, 1024 * 1024)
                os.replace(tmp, os.path.join(dest_dir, base))
                found.add(base)
    return found == {"ffmpeg.exe", "ffprobe.exe"}


def ensure_ffmpeg(progress=None, cancel=None, sources=None, dest_dir=None):
    """Make sure ffmpeg and ffprobe can be found, downloading them if not. Returns (ok, message)."""
    if find_tool("ffmpeg") and find_tool("ffprobe"):
        return True, "ffmpeg is already available"
    dest_dir = dest_dir or tools_dir()
    last = "no download address worked"
    for url in (sources if sources is not None else ffmpeg_sources()):
        tmp = os.path.join(tempfile.gettempdir(), "filmfake_ffmpeg_download.zip")
        try:
            download_file(url, tmp, progress, cancel)
            if extract_ffmpeg(tmp, dest_dir):
                return True, "ffmpeg installed"
            last = "the download did not contain ffmpeg.exe and ffprobe.exe"
        except InterruptedError:
            return False, "cancelled"
        except Exception as e:
            last = f"{type(e).__name__}: {e}"
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
    return False, last


def find_tool(name):
    return shutil.which(name, path=tool_env()["PATH"])


def python_exe():
    exe = sys.executable
    if sys.platform == "win32" and exe.lower().endswith("pythonw.exe"):
        alt = exe[:-len("pythonw.exe")] + "python.exe"
        if os.path.exists(alt):
            return alt
    return exe


def engine_command(clip, args):
    if FROZEN:
        return [sys.executable, "--engine", clip] + args
    return [python_exe(), ENGINE, clip] + args


def run_hidden(cmd, timeout=60):
    return subprocess.run(cmd, capture_output=True, timeout=timeout, env=tool_env(),
                          creationflags=CREATE_NO_WINDOW)


def probe_clip(path):
    """Size, frame rate and duration of a clip, or None if ffprobe cannot read it."""
    try:
        out = run_hidden(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_streams",
                          "-show_format", "-of", "json", path], timeout=30).stdout
        j = json.loads(out.decode("utf-8", "replace"))
        st = j["streams"][0]
        fr = st.get("avg_frame_rate", "0/1")
        n, _, d = fr.partition("/")
        fps = float(n) / float(d or 1) if float(d or 1) else 0.0
        dur = float(st.get("duration") or j.get("format", {}).get("duration") or 0)
        return {"w": int(st["width"]), "h": int(st["height"]), "fps": fps, "dur": dur,
                "pix": st.get("pix_fmt", "")}
    except Exception:
        return None


def clip_info_text(info):
    if not info:
        return "unreadable"
    deep = "10-bit" if any(t in info["pix"] for t in ("10le", "12le", "p010", "16le")) else "8-bit"
    m, sec = divmod(info["dur"], 60)
    return f"{info['w']}x{info['h']}  {info['fps']:.3g} fps  {int(m)}:{sec:04.1f}  {deep}"


PROGRESS_RE = re.compile(r"frame\s+(\d+)(?:/(\d+))?\s+([\d.]+)\s+fps(?:\s+ETA\s+([\d.]+)\s+min)?")


def parse_progress(line):
    """(frame, total, fps, eta_minutes) from an engine progress line, else None."""
    m = PROGRESS_RE.search(line)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)) if m.group(2) else 0, float(m.group(3)),
            float(m.group(4)) if m.group(4) else 0.0)


def kill_tree(proc):
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True,
                           creationflags=CREATE_NO_WINDOW)
        else:
            import signal
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


class Job(threading.Thread):
    """Runs one command, streams its output lines into a queue as (tag, kind, payload)."""

    def __init__(self, tag, cmd, q):
        super().__init__(daemon=True)
        self.tag, self.cmd, self.q = tag, cmd, q
        self.proc = None
        self.cancelled = False

    def run(self):
        try:
            kw = {}
            if sys.platform == "win32":
                kw["creationflags"] = CREATE_NO_WINDOW
            else:
                kw["start_new_session"] = True
            self.proc = subprocess.Popen(self.cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                         stdin=subprocess.DEVNULL, env=tool_env(), **kw)
        except Exception as e:                      # engine or python missing
            self.q.put((self.tag, "line", f"could not start: {e}"))
            self.q.put((self.tag, "exit", -1))
            return
        assert self.proc.stdout is not None
        fd = self.proc.stdout.fileno()
        buf = b""
        while True:
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            parts = re.split(rb"[\r\n]", buf)
            buf = parts.pop()
            for p in parts:
                text = p.decode("utf-8", "replace").strip()
                if text:
                    self.q.put((self.tag, "line", text))
        if buf.strip():
            self.q.put((self.tag, "line", buf.decode("utf-8", "replace").strip()))
        rc = self.proc.wait()
        self.q.put((self.tag, "exit", -2 if self.cancelled else rc))

    def cancel(self):
        self.cancelled = True
        if self.proc and self.proc.poll() is None:
            kill_tree(self.proc)


# ---------------------------------------------------------------- drag and drop (Windows)

def split_dropped(raw):
    """Paths from a drop string that may use {braces} for names with spaces."""
    out = re.findall(r"\{([^}]*)\}|(\S+)", raw)
    return [a or b for a, b in out]


def enable_file_drop(root, callback):
    """Accept files dropped on the window. Windows: native WM_DROPFILES, no extra packages.
    Anywhere else (or if that fails) the Add clips button and command-line files still work."""
    if importlib.util.find_spec("tkinterdnd2") is not None and hasattr(root, "drop_target_register"):
        try:                                                    # when the root was made by tkinterdnd2
            root.drop_target_register("DND_Files")
            root.dnd_bind("<<Drop>>", lambda e: callback(split_dropped(e.data)))
            return True
        except Exception:
            pass
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes
        user32, shell32 = ctypes.windll.user32, ctypes.windll.shell32
        WM_DROPFILES, GWL_WNDPROC = 0x0233, -4
        LRESULT = ctypes.c_ssize_t
        WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        setlong = getattr(user32, "SetWindowLongPtrW", None) or user32.SetWindowLongW
        setlong.restype = ctypes.c_void_p
        setlong.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
        user32.CallWindowProcW.restype = LRESULT
        user32.CallWindowProcW.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT,
                                           wintypes.WPARAM, wintypes.LPARAM]
        shell32.DragQueryFileW.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
        shell32.DragQueryFileW.restype = wintypes.UINT
        shell32.DragFinish.argtypes = [wintypes.HANDLE]
        shell32.DragAcceptFiles.argtypes = [wintypes.HWND, wintypes.BOOL]
        root.update_idletasks()
        hwnd = int(root.wm_frame(), 16)
        old = {"proc": None}

        def py_proc(h, msg, wp, lp):
            if msg == WM_DROPFILES:
                try:
                    n = shell32.DragQueryFileW(wp, 0xFFFFFFFF, None, 0)
                    files = []
                    for i in range(n):
                        buf = ctypes.create_unicode_buffer(2048)
                        shell32.DragQueryFileW(wp, i, buf, 2048)
                        files.append(buf.value)
                    shell32.DragFinish(wp)
                    root.after(10, lambda: callback(files))
                except Exception:
                    pass
                return 0
            return user32.CallWindowProcW(old["proc"], h, msg, wp, lp)

        new_proc = WNDPROC(py_proc)
        root._drop_proc_ref = new_proc                         # keep alive
        old["proc"] = setlong(hwnd, GWL_WNDPROC, ctypes.cast(new_proc, ctypes.c_void_p).value)
        shell32.DragAcceptFiles(hwnd, True)
        return True
    except Exception:
        return False


# ================================================================ the window

BG, PANEL, FIELD, LINE = "#1b1c1f", "#232428", "#2d2f35", "#3a3d45"
FG, DIM, ACCENT, GOOD, BAD = "#e6e6e8", "#9a9da6", "#e8a33d", "#6fbf73", "#e06c6c"
VIDEO_TYPES = [("Video", "*.mp4 *.mov *.mkv *.avi *.mxf *.m4v *.mts *.m2ts *.webm *.wmv"), ("All files", "*.*")]


def run_app(initial_clips):
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox, simpledialog
    import cv2

    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    root = tk.Tk()
    root.title(f"{APP_NAME} {VERSION}")
    root.geometry("1500x860")
    root.minsize(1060, 660)
    root.configure(bg=BG)

    # ------------------------------------------------ theme
    st = ttk.Style(root)
    try:
        st.theme_use("clam")
    except tk.TclError:
        pass
    st.configure(".", background=PANEL, foreground=FG, fieldbackground=FIELD, bordercolor=LINE,
                 lightcolor=PANEL, darkcolor=PANEL, troughcolor=FIELD, focuscolor=PANEL)
    st.configure("TFrame", background=PANEL)
    st.configure("Dark.TFrame", background=BG)
    st.configure("TLabel", background=PANEL, foreground=FG)
    st.configure("Dim.TLabel", background=PANEL, foreground=DIM)
    st.configure("Head.TLabel", background=PANEL, foreground=ACCENT, font=("Segoe UI", 10, "bold"))
    st.configure("Big.TLabel", background=PANEL, foreground=FG, font=("Segoe UI", 11, "bold"))
    st.configure("Title.TLabel", background=PANEL, foreground=FG, font=("Segoe UI", 17, "bold"))
    st.configure("TRadiobutton", background=PANEL, foreground=FG, indicatorcolor=FIELD)
    st.map("TRadiobutton", background=[("active", PANEL)], indicatorcolor=[("selected", ACCENT)])
    st.configure("TCheckbutton", background=PANEL, foreground=FG, indicatorcolor=FIELD)
    st.map("TCheckbutton", background=[("active", PANEL)], indicatorcolor=[("selected", ACCENT)])
    st.configure("TButton", background=FIELD, foreground=FG, padding=(10, 5), borderwidth=1)
    st.map("TButton", background=[("active", LINE), ("disabled", PANEL)], foreground=[("disabled", DIM)])
    st.configure("Accent.TButton", background=ACCENT, foreground="#1b1c1f", padding=(14, 8),
                 font=("Segoe UI", 10, "bold"))
    st.map("Accent.TButton", background=[("active", "#f2b660"), ("disabled", LINE)],
           foreground=[("disabled", DIM)])
    st.configure("Seg.Toolbutton", background=FIELD, foreground=FG, padding=(6, 6), borderwidth=1,
                 anchor="center")
    st.map("Seg.Toolbutton", background=[("selected", ACCENT), ("active", LINE)],
           foreground=[("selected", "#1b1c1f")])
    st.configure("TCombobox", fieldbackground=FIELD, background=FIELD, foreground=FG, arrowcolor=FG,
                 selectbackground=FIELD, selectforeground=FG)
    st.map("TCombobox", fieldbackground=[("readonly", FIELD)], foreground=[("readonly", FG)])
    st.configure("TEntry", fieldbackground=FIELD, foreground=FG, insertcolor=FG)
    st.configure("Horizontal.TProgressbar", background=ACCENT, troughcolor=FIELD, bordercolor=LINE,
                 lightcolor=ACCENT, darkcolor=ACCENT)
    st.configure("Treeview", background=FIELD, fieldbackground=FIELD, foreground=FG, rowheight=26,
                 bordercolor=LINE)
    st.configure("Treeview.Heading", background=LINE, foreground=FG, relief="flat")
    st.map("Treeview", background=[("selected", "#4a4030")], foreground=[("selected", FG)])
    st.configure("Vertical.TScrollbar", background=LINE, troughcolor=PANEL, arrowcolor=FG, bordercolor=PANEL)
    root.option_add("*TCombobox*Listbox.background", FIELD)
    root.option_add("*TCombobox*Listbox.foreground", FG)
    root.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
    root.option_add("*TCombobox*Listbox.selectForeground", "#1b1c1f")

    folder = data_dir()
    jobs_q: "queue.Queue" = queue.Queue()
    V = {}                                  # tk variables by setting name
    A = {}                                  # tk variables for advanced fields
    AC = {}                                 # advanced check variables
    state = {"dirty": True, "preview_id": 0, "result": None, "orig": None, "preview_job": None,
             "orig_job": None, "render_job": None, "rendering": False, "render_cancelled": False,
             "clips": [], "queue": [], "sections": {}, "orig_gen": 0, "oq_job": None, "oq_path": None, "result_frame": None, "pos": 0, "result_path": None, "orig_path": None, "clipboard": None, "outputs": {}, "ok": 0, "bad": 0, "last_frac": 0.0,
             "preview_clip": None, "adv_open": False, "rendering_preview": False, "settings": None}
    tmpdir = os.path.join(tempfile.gettempdir(), "filmfake_gui")
    os.makedirs(tmpdir, exist_ok=True)

    d0 = default_settings()

    hooks = {"changed": lambda: None}       # replaced by on_changed once the window exists

    def var(name, kind, value):
        v = {"s": tk.StringVar, "d": tk.DoubleVar, "b": tk.BooleanVar}[kind](value=value)
        v.trace_add("write", lambda *_: hooks["changed"]())
        return v

    for k in ("footage", "logc_out", "look", "custom_lut", "preset", "size", "custom_height", "fmt", "quality", "weave",
              "dust", "gpu_grain", "extra"):
        V[k] = var(k, "s", d0[k])
    V["exposure"] = var("exposure", "d", 0.0)
    V["develop"] = var("develop", "d", 0.0)
    for k_ in ("tint", "tl_r", "tl_g", "tl_b"):
        V[k_] = var(k_, "d", 0.0)
    V["gpu"] = var("gpu", "b", True)
    for key, _l, _k, default, _f, _h in ADVANCED:
        A[key] = var(key, "s", default)
    for key, _l, _f in ADV_CHECKS:
        AC[key] = var(key, "b", False)

    def get_settings():
        s = {k: V[k].get() for k in V}
        s["exposure"] = round(float(V["exposure"].get()), 2)
        s["develop"] = round(float(V["develop"].get()), 2)
        for k_ in ("tint", "tl_r", "tl_g", "tl_b"):
            s[k_] = round(float(V[k_].get()), 1)
        s["adv"] = {k: A[k].get() for k in A}
        s["adv_checks"] = {k: AC[k].get() for k in AC}
        return s

    loading = {"on": False}

    def apply_settings(s):
        loading["on"] = True
        try:
            s = merged_settings(s)
            for k in V:
                if k in s:
                    V[k].set(s[k])
            for k in A:
                A[k].set(s["adv"].get(k, ""))
            for k in AC:
                AC[k].set(bool(s["adv_checks"].get(k)))
            if not cupy_ok:
                V["gpu"].set(False)
        finally:
            loading["on"] = False
        refresh_visibility()
        refresh_labels()
        on_changed()

    # ------------------------------------------------ layout skeleton
    outer = ttk.Frame(root, style="Dark.TFrame")
    outer.pack(fill="both", expand=True)
    outer.columnconfigure(0, weight=0, minsize=340)
    outer.columnconfigure(1, weight=1)
    outer.columnconfigure(2, weight=0, minsize=330)
    outer.rowconfigure(0, weight=1)

    left = ttk.Frame(outer)
    left.grid(row=0, column=0, sticky="nsew", padx=(8, 4), pady=8)
    centre = ttk.Frame(outer)
    centre.grid(row=0, column=1, sticky="nsew", padx=4, pady=8)
    right = ttk.Frame(outer)
    right.grid(row=0, column=2, sticky="nsew", padx=(4, 8), pady=8)

    # ================================================ LEFT: controls
    left.rowconfigure(0, weight=1)
    left.columnconfigure(0, weight=1)
    lcanvas = tk.Canvas(left, bg=PANEL, highlightthickness=0, bd=0, width=320)
    lscroll = ttk.Scrollbar(left, orient="vertical", command=lcanvas.yview)
    lcanvas.configure(yscrollcommand=lscroll.set)
    lcanvas.grid(row=0, column=0, sticky="nsew")
    lscroll.grid(row=0, column=1, sticky="ns")
    inner = ttk.Frame(lcanvas)
    inner_id = lcanvas.create_window((0, 0), window=inner, anchor="nw")
    inner.bind("<Configure>", lambda e: lcanvas.configure(scrollregion=lcanvas.bbox("all")))
    lcanvas.bind("<Configure>", lambda e: lcanvas.itemconfigure(inner_id, width=e.width))

    def _wheel(e):
        if state["adv_open"] and str(e.widget).startswith(str(adv_canvas)):
            return
        delta = -1 * (e.delta // 120) if e.delta else (1 if e.num == 5 else -1)
        lcanvas.yview_scroll(delta, "units")

    def _bind_wheel(_e):
        root.bind_all("<MouseWheel>", _wheel)
        root.bind_all("<Button-4>", _wheel)
        root.bind_all("<Button-5>", _wheel)

    def _unbind_wheel(_e):
        root.unbind_all("<MouseWheel>")
        root.unbind_all("<Button-4>")
        root.unbind_all("<Button-5>")

    lcanvas.bind("<Enter>", _bind_wheel)
    lcanvas.bind("<Leave>", _unbind_wheel)

    def section(title):
        f = ttk.Frame(inner)
        f.pack(fill="x", padx=12, pady=(12, 0))
        ttk.Label(f, text=title.upper(), style="Head.TLabel").pack(anchor="w")
        body = ttk.Frame(f)
        body.pack(fill="x", pady=(4, 0))
        return body

    title_row = ttk.Frame(inner)
    title_row.pack(fill="x", padx=12, pady=(12, 0))
    ttk.Label(title_row, text=APP_NAME, style="Title.TLabel").pack(side="left")
    ttk.Label(title_row, text=f"v{VERSION}", style="Dim.TLabel").pack(side="left", padx=(8, 0), pady=(7, 0))

    # --- saved looks
    b = section("Saved looks")
    look_box = ttk.Combobox(b, state="readonly", values=list_looks(folder))
    look_box.pack(fill="x")
    lrow = ttk.Frame(b)
    lrow.pack(fill="x", pady=(4, 0))

    def on_look_pick(_e=None):
        name = look_box.get()
        s = load_look(folder, name) if name else None
        if s:
            apply_settings(s)
            state["last_look"] = name

    look_box.bind("<<ComboboxSelected>>", on_look_pick)

    def do_save_look():
        name = simpledialog.askstring("Save look", "Name for this look:", parent=root)
        if name and safe_name(name):
            save_look(folder, name, get_settings())
            look_box.configure(values=list_looks(folder))
            look_box.set(safe_name(name))

    def do_delete_look():
        name = look_box.get()
        if name and messagebox.askyesno("Delete look", f"Delete the look '{name}'?", parent=root):
            try:
                os.remove(os.path.join(folder, name + ".json"))
            except OSError:
                pass
            look_box.configure(values=list_looks(folder))
            look_box.set("")

    ttk.Button(lrow, text="Save as...", command=do_save_look).pack(side="left")
    ttk.Button(lrow, text="Delete", command=do_delete_look).pack(side="left", padx=(6, 0))

    # --- footage
    b = section("Footage")
    ttk.Radiobutton(b, text="Rec709 video", value="rec709", variable=V["footage"]).pack(anchor="w")
    ttk.Radiobutton(b, text="ARRI LogC  (LogC3, EI 800)", value="logc", variable=V["footage"]).pack(anchor="w")
    logc_box = ttk.Frame(b)
    ttk.Label(logc_box, text="Output", style="Dim.TLabel").pack(anchor="w", pady=(8, 0))
    ttk.Radiobutton(logc_box, text="Rec709 display  (finished look)", value="rec709",
                    variable=V["logc_out"]).pack(anchor="w")
    ttk.Radiobutton(logc_box, text="Keep LogC  (for grading)", value="logc",
                    variable=V["logc_out"]).pack(anchor="w")
    look_box_f = ttk.Frame(logc_box)
    ttk.Label(look_box_f, text="Colour transform", style="Dim.TLabel").pack(anchor="w", pady=(8, 0))
    ttk.Radiobutton(look_box_f, text="ARRI Rec709  (clean, neutral)", value="arri",
                    variable=V["look"]).pack(anchor="w")
    ttk.Radiobutton(look_box_f, text="Load a LUT file (.cube)", value="custom", variable=V["look"],
                    command=lambda: on_look_choice()).pack(anchor="w")
    lut_row = ttk.Frame(look_box_f)
    ttk.Button(lut_row, text="Browse...", command=lambda: browse_lut()).pack(side="left")
    lut_name = ttk.Label(lut_row, text="", style="Dim.TLabel", wraplength=190)
    lut_name.pack(side="left", padx=(8, 0))
    ttk.Label(look_box_f, text="A 3D LUT that goes from LogC3 straight to display, so it replaces the ARRI LUT.",
              style="Dim.TLabel", wraplength=290).pack(anchor="w")
    look_box_f.pack(fill="x")
    logc_box.pack(fill="x")

    # --- film format
    b = section("Film format")
    for key, label, hint in PRESETS:
        row = ttk.Frame(b)
        row.pack(fill="x")
        ttk.Radiobutton(row, text=label, value=key, variable=V["preset"]).pack(anchor="w")
        ttk.Label(row, text=hint, style="Dim.TLabel").pack(anchor="w", padx=(22, 0))

    # --- exposure + develop sliders
    label_pairs = []

    def slider_block(parent, title, varname, hint_l, hint_r, label_fn, lo=-3.0, hi=3.0, res=0.1,
                     style="Head.TLabel"):
        head = ttk.Frame(parent)
        head.pack(fill="x")
        ttk.Label(head, text=title, style=style).pack(side="left")
        out = ttk.Label(head, text="", style="TLabel")
        out.pack(side="right")
        sc = tk.Scale(parent, from_=lo, to=hi, resolution=res, orient="horizontal", showvalue=False,
                      variable=V[varname], bg=PANEL, fg=FG, troughcolor=FIELD, highlightthickness=0, bd=0,
                      activebackground=ACCENT, sliderlength=18, length=280)
        sc.pack(fill="x", pady=(2, 0))
        held = {"dbl": False}

        def reset_to_zero(_e):
            # the Scale's own click handling would otherwise move the handle to the pointer position
            # right after this runs (landing on e.g. +0.1), so block it and hold the value at 0
            held["dbl"] = True
            V[varname].set(0.0)
            sc.after(60, lambda: V[varname].set(0.0))
            return "break"

        def drag_motion(_e):
            return "break" if held["dbl"] else None

        def drag_end(_e):
            held["dbl"] = False
            return None

        sc.bind("<Double-Button-1>", reset_to_zero)
        sc.bind("<B1-Motion>", drag_motion)
        sc.bind("<ButtonRelease-1>", drag_end)
        hrow = ttk.Frame(parent)
        hrow.pack(fill="x")
        ttk.Label(hrow, text=hint_l, style="Dim.TLabel").pack(side="left")
        ttk.Label(hrow, text=hint_r, style="Dim.TLabel").pack(side="right")
        label_pairs.append((out, label_fn, varname))
        return out, label_fn

    b = ttk.Frame(inner)
    b.pack(fill="x", padx=12, pady=(14, 0))
    exp_out, exp_fn = slider_block(b, "EXPOSURE", "exposure", "darker", "brighter", exposure_text)
    ttk.Label(b, text="Corrects dark or bright footage before the film stage. Highlights roll off "
                      "softly and keep their grain. Double-click to reset.", style="Dim.TLabel",
              wraplength=300).pack(anchor="w", pady=(2, 0))
    b2 = ttk.Frame(inner)
    b2.pack(fill="x", padx=12, pady=(14, 0))
    dev_out, dev_fn = slider_block(b2, "DEVELOP  (PUSH / PULL)", "develop", "pull", "push", develop_text)
    ttk.Label(b2, text="Pull: softer contrast, finer grain, cleaner blacks. Push: more contrast, "
                       "coarser grain, denser blacks. Double-click to reset.", style="Dim.TLabel",
              wraplength=300).pack(anchor="w", pady=(2, 0))

    # --- colour timing
    b3 = ttk.Frame(inner)
    b3.pack(fill="x", padx=12, pady=(16, 0))
    ttk.Label(b3, text="COLOUR TIMING", style="Head.TLabel").pack(anchor="w")
    ttk.Label(b3, text="Like a lab timing the print: each printer light moves one colour of the finished "
                       "image (about 0.2 stop per point), leaving overall brightness alone. Double-click to reset.",
              style="Dim.TLabel", wraplength=300).pack(anchor="w", pady=(2, 6))
    slider_block(b3, "Tint", "tint", "cold", "warm", tint_text, lo=-100, hi=100, res=1, style="TLabel")
    ttk.Frame(b3, height=6).pack()
    for key_, ttl_, lo_, hi_, pos_, neg_ in (("tl_r", "Printer light: red / cyan", "cyan", "red", "red", "cyan"),
                                             ("tl_g", "Printer light: green / magenta", "magenta", "green", "green", "magenta"),
                                             ("tl_b", "Printer light: blue / yellow", "yellow", "blue", "blue", "yellow")):
        slider_block(b3, ttl_, key_, lo_, hi_, lambda v, p=pos_, n=neg_: timing_text(v, p, n),
                     lo=-12, hi=12, res=1, style="TLabel")
    ttk.Button(b3, text="Reset colour timing",
               command=lambda: [V[k].set(0.0) for k in ("tint", "tl_r", "tl_g", "tl_b")]).pack(anchor="w", pady=(6, 0))

    # --- size / render
    b = section("Output size")
    size_box = ttk.Combobox(b, state="readonly", values=[l for _k, l in SIZES])
    size_box.pack(fill="x")
    custom_row = ttk.Frame(b)
    ttk.Label(custom_row, text="Height in pixels", style="Dim.TLabel").pack(side="left")
    ttk.Entry(custom_row, textvariable=V["custom_height"], width=8).pack(side="left", padx=(8, 0))

    def on_size_pick(_e=None):
        V["size"].set(SIZES[size_box.current()][0])
        refresh_visibility()

    size_box.bind("<<ComboboxSelected>>", on_size_pick)
    ttk.Label(b, text="Scaling happens before the grain is made.", style="Dim.TLabel").pack(anchor="w", pady=(4, 0))

    b = section("Gate weave")
    weave_box = ttk.Combobox(b, state="readonly", values=[l for _k, l, _v in WEAVES])
    weave_box.pack(fill="x")
    weave_box.bind("<<ComboboxSelected>>", lambda e: V["weave"].set(WEAVES[weave_box.current()][0]))

    b = section("Dust and hair")
    dust_box = ttk.Combobox(b, state="readonly", values=[l for _k, l in DUSTS])
    dust_box.pack(fill="x")
    dust_box.bind("<<ComboboxSelected>>", lambda e: V["dust"].set(DUSTS[dust_box.current()][0]))
    ttk.Label(b, text="Generates specks and hairs at random.", style="Dim.TLabel").pack(anchor="w", pady=(4, 0))

    b = section("Graphics card")
    use_gpu_pack()
    cupy_ok = importlib.util.find_spec("cupy") is not None
    gpu_chk = ttk.Checkbutton(b, text="Use NVIDIA GPU (CUDA)", variable=V["gpu"])
    gpu_chk.pack(anchor="w")
    gen_row = ttk.Frame(b)
    gen_row.pack(fill="x", pady=(4, 0))
    ttk.Label(gen_row, text="Grain made on", style="Dim.TLabel").pack(side="left")
    gen_box = ttk.Combobox(gen_row, state="readonly", values=[l for _k, l in GRAIN_GENS], width=30)
    gen_box.pack(side="left", padx=(8, 0), fill="x", expand=True)
    gen_box.bind("<<ComboboxSelected>>", lambda e: V["gpu_grain"].set(GRAIN_GENS[gen_box.current()][0]))
    if not cupy_ok:
        V["gpu"].set(False)
        gpu_chk.state(["disabled"])
        gen_box.state(["disabled"])
        ttk.Label(b, text="GPU pack not installed, so rendering uses the CPU.", style="Dim.TLabel",
                  wraplength=300).pack(anchor="w", pady=(4, 0))
    ttk.Frame(inner, height=14).pack()

    # --- advanced (pinned at the bottom of the left panel)
    adv_toggle = ttk.Button(left, text="Advanced  ▸")
    adv_toggle.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(6, 0))
    adv_wrap = ttk.Frame(left)
    adv_canvas = tk.Canvas(adv_wrap, bg=PANEL, highlightthickness=0, bd=0, height=250)
    adv_scroll = ttk.Scrollbar(adv_wrap, orient="vertical", command=adv_canvas.yview)
    adv_canvas.configure(yscrollcommand=adv_scroll.set)
    adv_canvas.pack(side="left", fill="both", expand=True)
    adv_scroll.pack(side="right", fill="y")
    adv_inner = ttk.Frame(adv_canvas)
    adv_id = adv_canvas.create_window((0, 0), window=adv_inner, anchor="nw")
    adv_inner.bind("<Configure>", lambda e: adv_canvas.configure(scrollregion=adv_canvas.bbox("all")))
    adv_canvas.bind("<Configure>", lambda e: adv_canvas.itemconfigure(adv_id, width=e.width))
    adv_inner.columnconfigure(1, weight=1)
    for i, (key, label, _kind, _default, _flag, hint) in enumerate(ADVANCED):
        ttk.Label(adv_inner, text=label).grid(row=i, column=0, sticky="w", padx=(4, 8), pady=2)
        ttk.Entry(adv_inner, textvariable=A[key], width=9).grid(row=i, column=1, sticky="w", pady=2)
        ttk.Label(adv_inner, text=hint, style="Dim.TLabel", wraplength=170).grid(
            row=i, column=2, sticky="w", padx=(8, 4))
    r0 = len(ADVANCED)
    for j, (key, label, _flag) in enumerate(ADV_CHECKS):
        ttk.Checkbutton(adv_inner, text=label, variable=AC[key]).grid(
            row=r0 + j, column=0, columnspan=3, sticky="w", padx=4, pady=(8, 2))
    ttk.Label(adv_inner, text="Extra engine options").grid(row=r0 + len(ADV_CHECKS), column=0, sticky="w",
                                                           padx=4, pady=(8, 2))
    ttk.Entry(adv_inner, textvariable=V["extra"]).grid(row=r0 + len(ADV_CHECKS), column=1, columnspan=2,
                                                       sticky="ew", padx=(0, 4), pady=(8, 2))
    ttk.Button(adv_inner, text="Reset advanced to defaults",
               command=lambda: [A[k].set(d) for k, _l, _t, d, _f, _h in ADVANCED]
               + [AC[k].set(False) for k in AC] + [V["extra"].set("")]).grid(
        row=r0 + len(ADV_CHECKS) + 1, column=0, columnspan=3, sticky="w", padx=4, pady=8)

    def toggle_adv():
        state["adv_open"] = not state["adv_open"]
        if state["adv_open"]:
            adv_wrap.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(6, 0))
            adv_toggle.configure(text="Advanced  ▾")
        else:
            adv_wrap.grid_remove()
            adv_toggle.configure(text="Advanced  ▸")

    adv_toggle.configure(command=toggle_adv)

    # ================================================ CENTRE: preview
    centre.rowconfigure(2, weight=1)
    centre.columnconfigure(0, weight=1)
    bar = ttk.Frame(centre)
    bar.grid(row=0, column=0, sticky="ew", padx=10, pady=(10, 4))
    preview_btn = ttk.Button(bar, text="Preview frame", style="Accent.TButton")
    preview_btn.pack(side="left")
    snap_btn = ttk.Button(bar, text="Snapshot (.png)")
    snap_btn.pack(side="left", padx=(8, 0))
    auto_var = tk.BooleanVar(value=False)
    ttk.Checkbutton(bar, text="Auto preview on change", variable=auto_var).pack(side="left", padx=(16, 0))
    low_var = tk.BooleanVar(value=False)
    ttk.Checkbutton(bar, text="Low-res preview (50%)", variable=low_var).pack(side="left", padx=(12, 0))
    fs_btn = ttk.Button(bar, text="Fullscreen (Ctrl+F)")
    fs_btn.pack(side="right")
    pstatus = ttk.Label(bar, text="", style="Dim.TLabel")
    pstatus.pack(side="right", padx=(0, 10))
    bar2 = ttk.Frame(centre)
    bar2.grid(row=1, column=0, sticky="ew", padx=10, pady=(0, 6))
    show_var = tk.StringVar(value="result")
    zoom_var = tk.StringVar(value="fit")
    ttk.Radiobutton(bar2, text="Result", value="result", variable=show_var).pack(side="left")
    ttk.Radiobutton(bar2, text="Original", value="orig", variable=show_var).pack(side="left", padx=(8, 0))
    ttk.Label(bar2, text="Size", style="Dim.TLabel").pack(side="left", padx=(20, 4))
    for z, zl in (("fit", "Fit"), ("100", "100%"), ("50", "50%"), ("25", "25%")):
        ttk.Radiobutton(bar2, text=zl, value=z, variable=zoom_var).pack(side="left", padx=(0, 6))
    reset_btn = ttk.Button(bar2, text="Reset to defaults")
    reset_btn.pack(side="right")
    paste_btn = ttk.Button(bar2, text="Paste settings")
    paste_btn.pack(side="right", padx=(0, 6))
    copy_btn = ttk.Button(bar2, text="Copy settings")
    copy_btn.pack(side="right", padx=(0, 6))

    canvas = tk.Canvas(centre, bg="#0f0f11", highlightthickness=0, bd=0)
    canvas.grid(row=2, column=0, sticky="nsew", padx=10)
    trow = ttk.Frame(centre)
    trow.grid(row=3, column=0, sticky="ew", padx=10, pady=(6, 10))
    ttk.Label(trow, text="Preview at", style="Dim.TLabel").pack(side="left")
    tvar = tk.DoubleVar(value=0.0)
    back_btn = ttk.Button(trow, text="\u25C0", width=3, command=lambda: step_frame(-1))
    back_btn.pack(side="left", padx=(8, 0))
    fwd_btn = ttk.Button(trow, text="\u25B6", width=3, command=lambda: step_frame(1))
    fwd_btn.pack(side="left", padx=(4, 0))
    tscale = tk.Scale(trow, from_=0.0, to=1.0, resolution=1, orient="horizontal", showvalue=False,
                      variable=tvar, bg=PANEL, fg=FG, troughcolor=FIELD, highlightthickness=0, bd=0,
                      activebackground=ACCENT, sliderlength=16)
    tscale.pack(side="left", fill="x", expand=True, padx=8)
    scrub = {"on": False}
    tlabel = ttk.Label(trow, text="0.00 s", width=30)
    tlabel.pack(side="left")
    iolabel = ttk.Label(trow, text="", foreground=ACCENT, width=34)
    iolabel.pack(side="left")
    photo_ref: dict = {"img": None}

    def show_message(text):
        canvas.delete("all")
        photo_ref["img"] = None
        canvas.create_text(canvas.winfo_width() / 2, canvas.winfo_height() / 2, text=text, fill=DIM,
                           font=("Segoe UI", 12), justify="center", width=max(300, canvas.winfo_width() - 80))

    fs: dict = {"win": None, "cv": None, "img": None}

    def redraw(_e=None):
        redraw_main()
        fs_draw()

    spin = {"angle": 0, "after": None}

    def draw_spinner(cw):
        canvas.create_rectangle(cw - 150, 10, cw - 10, 42, fill="#000000", outline="", tags="spin")
        canvas.create_text(cw - 104, 26, text="Rendering...", anchor="w", fill=ACCENT,
                           font=("Segoe UI", 10), tags="spin")
        canvas.create_arc(cw - 142, 15, cw - 114, 37, start=spin["angle"], extent=250, style="arc",
                          outline=ACCENT, width=3, tags=("spin", "spin_arc"))

    def spin_tick():
        if spin["after"] is not None:
            return                                       # already running
        def tick():
            spin["after"] = None
            if not state["rendering_preview"]:
                return
            spin["angle"] = (spin["angle"] - 30) % 360
            canvas.itemconfigure("spin_arc", start=spin["angle"])
            spin["after"] = root.after(70, tick)
        spin["after"] = root.after(70, tick)

    def redraw_main():
        arr = state["result"] if show_var.get() == "result" else state["orig"]
        if arr is None:
            if state["rendering_preview"]:
                show_message("Rendering preview...")
            else:
                show_message("Drop a clip into the Render list on the right,\nthen press Preview frame.")
            return
        h, w = arr.shape[:2]
        cw, ch = max(canvas.winfo_width(), 50), max(canvas.winfo_height(), 50)
        canvas.delete("all")
        z = zoom_var.get()
        sc = min(cw / w, ch / h) if z == "fit" else int(z) / 100.0
        if abs(sc - 1.0) > 1e-6:
            arr = cv2.resize(arr, (max(1, int(w * sc)), max(1, int(h * sc))),
                             interpolation=cv2.INTER_AREA if sc < 1 else cv2.INTER_LINEAR)
        ih, iw = arr.shape[:2]
        ok, buf = cv2.imencode(".png", arr)
        photo_ref["img"] = tk.PhotoImage(data=base64.b64encode(buf.tobytes()).decode("ascii"))
        x = (cw - iw) // 2 if iw < cw else 0
        y = (ch - ih) // 2 if ih < ch else 0
        canvas.create_image(x, y, image=photo_ref["img"], anchor="nw")
        canvas.configure(scrollregion=(0, 0, max(iw, cw), max(ih, ch)))
        if z == "fit":
            canvas.xview_moveto(0)
            canvas.yview_moveto(0)
        if state["rendering_preview"]:
            draw_spinner(cw)
        if state["dirty"] and show_var.get() == "result" and not state["rendering_preview"]:
            canvas.create_rectangle(10, 10, 340, 36, fill="#000000", outline="")
            canvas.create_text(20, 23, text="Settings or frame changed - preview is out of date", anchor="w",
                               fill=ACCENT, font=("Segoe UI", 9))

    def fs_draw():
        win, cv = fs["win"], fs["cv"]
        if not win or not cv:
            return
        arr = state["result"] if show_var.get() == "result" else state["orig"]
        cv.delete("all")
        cw, ch = max(cv.winfo_width(), 50), max(cv.winfo_height(), 50)
        if arr is None:
            cv.create_text(cw / 2, ch / 2, fill=DIM, font=("Segoe UI", 14),
                           text="No preview yet - press Esc, then Preview frame")
            return
        h, w = arr.shape[:2]
        sc = min(cw / w, ch / h)
        img = cv2.resize(arr, (max(1, int(w * sc)), max(1, int(h * sc))),
                         interpolation=cv2.INTER_AREA if sc < 1 else cv2.INTER_LINEAR)
        ok, buf = cv2.imencode(".png", img)
        fs["img"] = tk.PhotoImage(data=base64.b64encode(buf.tobytes()).decode("ascii"))
        cv.create_image(cw // 2, ch // 2, image=fs["img"], anchor="center")
        if state["rendering_preview"]:
            cv.create_text(cw - 20, 20, text="Rendering...", anchor="ne", fill=ACCENT, font=("Segoe UI", 12))

    def toggle_fullscreen(_e=None):
        if fs["win"]:
            fs["win"].destroy()
            fs["win"] = fs["cv"] = None
            return "break"
        win = tk.Toplevel(root)
        win.configure(bg="#000000")
        win.attributes("-fullscreen", True)
        cv = tk.Canvas(win, bg="#000000", highlightthickness=0, bd=0)
        cv.pack(fill="both", expand=True)
        win.bind("<Escape>", toggle_fullscreen)
        win.bind("<space>", lambda e: show_var.set("orig" if show_var.get() == "result" else "result"))
        cv.bind("<Configure>", lambda e: fs_draw())
        win.protocol("WM_DELETE_WINDOW", toggle_fullscreen)
        fs["win"], fs["cv"] = win, cv
        win.focus_force()
        fs_draw()
        return "break"

    fs_btn.configure(command=toggle_fullscreen)
    for key in ("<Control-f>", "<Control-F>"):
        root.bind_all(key, toggle_fullscreen)
    canvas.bind("<Configure>", lambda e: root.after_idle(redraw))
    canvas.bind("<ButtonPress-1>", lambda e: canvas.scan_mark(e.x, e.y))
    canvas.bind("<B1-Motion>", lambda e: canvas.scan_dragto(e.x, e.y, gain=1) if zoom_var.get() != "fit" else None)
    show_var.trace_add("write", lambda *_: redraw())
    zoom_var.trace_add("write", lambda *_: redraw())

    # ================================================ RIGHT: clips and render
    right.columnconfigure(0, weight=1)
    right.rowconfigure(1, weight=1)
    ttk.Label(right, text="RENDER", style="Head.TLabel").grid(row=0, column=0, sticky="w", padx=12, pady=(12, 4))
    tree = ttk.Treeview(right, columns=("clip", "status"), show="headings", selectmode="browse", height=8)
    tree.heading("clip", text="Clip")
    tree.heading("status", text="Status")
    tree.column("clip", width=200, anchor="w")
    tree.column("status", width=100, anchor="w")
    tree.tag_configure("done", foreground=GOOD)
    tree.tag_configure("err", foreground=BAD)
    tree.tag_configure("run", foreground=ACCENT)
    tree.grid(row=1, column=0, sticky="nsew", padx=12)
    info_lbl = ttk.Label(right, text="Drop video files anywhere on this window.", style="Dim.TLabel",
                         wraplength=300)
    info_lbl.grid(row=2, column=0, sticky="w", padx=12, pady=(4, 0))
    crow = ttk.Frame(right)
    crow.grid(row=3, column=0, sticky="ew", padx=12, pady=(6, 0))
    btn_row = ttk.Frame(right)
    start_btn = ttk.Button(btn_row, text="Render all clips", style="Accent.TButton")
    sel_btn = ttk.Button(btn_row, text="Render selected clip", style="Accent.TButton")
    cancel_btn = ttk.Button(right, text="Cancel")
    prog_clip = ttk.Progressbar(right, maximum=100)
    prog_all = ttk.Progressbar(right, maximum=100)
    prog_txt = ttk.Label(right, text="", style="Dim.TLabel", wraplength=300)
    log_txt = tk.Text(right, height=7, bg=FIELD, fg=DIM, bd=0, highlightthickness=0, wrap="word",
                      font=("Consolas", 9), state="disabled")
    ttk.Label(right, text="RENDER AS", style="Head.TLabel").grid(row=4, column=0, sticky="w", padx=12, pady=(14, 2))
    fmt_frame = ttk.Frame(right)
    fmt_frame.grid(row=5, column=0, sticky="ew", padx=12)
    short_fmt = {"mp4": "MP4", "prores422hq": "ProRes 422 HQ", "prores422": "ProRes 422",
                 "prores": "ProRes 4444", "lossless": "Lossless AVI"}
    for i, (k, _l) in enumerate(FORMATS):
        ttk.Radiobutton(fmt_frame, text=short_fmt.get(k, k), value=k, variable=V["fmt"],
                        style="Seg.Toolbutton").grid(row=i // 3, column=i % 3, sticky="ew", padx=2, pady=2)
    for cc in range(3):
        fmt_frame.columnconfigure(cc, weight=1, uniform="fmt")
    qual_frame = ttk.Frame(right)
    qual_frame.grid(row=6, column=0, sticky="ew", padx=12)
    for i, (k, lbl) in enumerate((("final", "Final quality"), ("draft", "Draft (faster)"))):
        ttk.Radiobutton(qual_frame, text=lbl, value=k, variable=V["quality"],
                        style="Seg.Toolbutton").grid(row=0, column=i, sticky="ew", padx=2, pady=2)
        qual_frame.columnconfigure(i, weight=1, uniform="q")
    fmt_hint = ttk.Label(right, text="", style="Dim.TLabel", wraplength=300)
    fmt_hint.grid(row=7, column=0, sticky="w", padx=12, pady=(2, 0))
    io_row = ttk.Frame(right)
    io_row.grid(row=8, column=0, sticky="ew", padx=12, pady=(10, 0))
    in_btn = ttk.Button(io_row, text="Set In (I)", command=lambda: set_in())
    out_btn = ttk.Button(io_row, text="Set Out (O)", command=lambda: set_out())
    clr_btn = ttk.Button(io_row, text="Clear in/out", command=lambda: clear_io())
    for k, b_ in enumerate((in_btn, out_btn, clr_btn)):
        b_.grid(row=0, column=k, sticky="ew", padx=(0 if k == 0 else 3, 0))
        io_row.columnconfigure(k, weight=1, uniform="io")
    btn_row.grid(row=9, column=0, sticky="ew", padx=12, pady=(10, 0))
    start_btn.grid(row=0, column=0, sticky="ew", padx=(0, 3))
    sel_btn.grid(row=0, column=1, sticky="ew", padx=(3, 0))
    btn_row.columnconfigure(0, weight=1, uniform="rb")
    btn_row.columnconfigure(1, weight=1, uniform="rb")
    cancel_btn.grid(row=10, column=0, sticky="ew", padx=12, pady=(4, 0))
    ttk.Label(right, text="This clip", style="Dim.TLabel").grid(row=11, column=0, sticky="w", padx=12, pady=(10, 0))
    prog_clip.grid(row=12, column=0, sticky="ew", padx=12)
    ttk.Label(right, text="All clips", style="Dim.TLabel").grid(row=13, column=0, sticky="w", padx=12, pady=(6, 0))
    prog_all.grid(row=14, column=0, sticky="ew", padx=12)
    prog_txt.grid(row=15, column=0, sticky="ew", padx=12, pady=(4, 0))
    log_txt.grid(row=16, column=0, sticky="ew", padx=12, pady=(8, 12))

    def log(text):
        log_txt.configure(state="normal")
        log_txt.insert("end", text + "\n")
        n = int(log_txt.index("end-1c").split(".")[0])
        if n > 400:
            log_txt.delete("1.0", f"{n - 400}.0")
        log_txt.see("end")
        log_txt.configure(state="disabled")

    # ---- clip list handling
    def set_status(i, text, tag=""):
        iid = str(i)
        if tree.exists(iid):
            tree.item(iid, values=(os.path.basename(state["clips"][i]["path"]), text), tags=(tag,) if tag else ())

    def add_clips(paths):
        added = 0
        for p in paths:
            p = os.path.abspath(p)
            if os.path.isdir(p):
                continue
            if any(c["path"] == p for c in state["clips"]):
                continue
            info = probe_clip(p)
            if info is None:
                log(f"Could not read {os.path.basename(p)} (is ffmpeg/ffprobe installed?)")
                continue
            state["clips"].append({"path": p, "info": info, "status": "Queued", "in": None, "out": None})
            i = len(state["clips"]) - 1
            tree.insert("", "end", iid=str(i), values=(os.path.basename(p), "Queued"))
            added += 1
        if added:
            if not tree.selection():
                tree.selection_set("0")
            on_clip_select()
        return added

    def remove_selected():
        if state["rendering"]:
            return
        sel = tree.selection()
        if not sel:
            return
        i = int(sel[0])
        state["clips"].pop(i)
        state["outputs"] = {(k if k < i else k - 1): v for k, v in state["outputs"].items() if k != i}
        for iid in tree.get_children():
            tree.delete(iid)
        for j, c in enumerate(state["clips"]):
            tree.insert("", "end", iid=str(j), values=(os.path.basename(c["path"]), c["status"]))
        on_clip_select()

    def clear_clips():
        if state["rendering"]:
            return
        state["clips"].clear()
        for iid in tree.get_children():
            tree.delete(iid)
        state["result"] = state["orig"] = None
        on_clip_select()
        redraw()

    def pick_clips():
        paths = filedialog.askopenfilenames(title="Add clips", filetypes=VIDEO_TYPES)
        add_clips(list(paths))

    def current_clip():
        sel = tree.selection()
        if sel and int(sel[0]) < len(state["clips"]):
            return state["clips"][int(sel[0])]
        return state["clips"][0] if state["clips"] else None

    def on_clip_select(_e=None):
        c = current_clip()
        if not c:
            info_lbl.configure(text="Drop video files anywhere on this window.")
            tscale.configure(to=1)
            update_time_label()
            return
        info_lbl.configure(text=clip_info_text(c["info"]))
        total = total_frames(c["info"])
        tscale.configure(to=max(total - 1, 1))
        if state["preview_clip"] != c["path"]:
            tvar.set(int(total * 0.25))
            state["preview_clip"] = c["path"]
            state["result"] = state["orig"] = None
            state["result_path"] = state["orig_path"] = None
            redraw()
        update_time_label()

    tree.bind("<<TreeviewSelect>>", on_clip_select)
    auto: dict = {"after": None}

    def schedule_auto(*_):
        """Auto preview: wait for adjustments to settle (half a second), then make one frame."""
        if loading["on"] or scrub["on"] or not auto_var.get() or state["rendering"] or not state["clips"]:
            return
        if auto["after"] is not None:
            try:
                root.after_cancel(auto["after"])
            except Exception:
                pass
        auto["after"] = root.after(500, fire_auto)

    def fire_auto():
        auto["after"] = None
        if auto_var.get() and not state["rendering"] and state["clips"]:
            start_preview(quiet=True)

    orig_q: dict = {"after": None}

    def schedule_orig(*_):
        """Quick refresh of the Original view: a plain source frame is far cheaper than a film render."""
        if scrub["on"] or loading["on"] or not state["clips"]:
            return
        if orig_q["after"] is not None:
            try:
                root.after_cancel(orig_q["after"])
            except Exception:
                pass
        orig_q["after"] = root.after(150, fire_orig)

    def fire_orig():
        orig_q["after"] = None
        c = current_clip()
        if not c or state["rendering_preview"]:
            return
        h = preview_h(c, get_settings())
        f = int(round(float(tvar.get())))
        state["orig_gen"] += 1
        gen = state["orig_gen"]
        if state["oq_job"] and state["oq_job"].is_alive():
            state["oq_job"].cancel()
        path = os.path.join(tmpdir, f"origq_{gen}.png")
        job = Job(("origq", gen, path), orig_frame_cmd(c["path"], frame_seek_time(c["info"], f), h, path), jobs_q)
        state["oq_job"] = job
        job.start()

    def update_time_label(*_):
        f = int(round(float(tvar.get())))
        c = current_clip()
        if c:
            tlabel.configure(text=f"{f / (c['info']['fps'] or 24.0):.2f} s    frame {f + 1} / {total_frames(c['info'])}")
            iolabel.configure(text=io_text(c["info"], c["in"], c["out"]))
        else:
            tlabel.configure(text="0.00 s")
            iolabel.configure(text="")
        if state["result"] is not None and state["result_frame"] != f and not state["dirty"]:
            state["dirty"] = True                         # the shown result is for another frame
            redraw()
        schedule_auto()
        schedule_orig()

    def set_in(*_):
        c = current_clip()
        if not c:
            return
        f = int(round(float(tvar.get())))
        c["in"] = f
        if c["out"] is not None and c["out"] < f:
            c["out"] = None
        update_time_label()

    def set_out(*_):
        c = current_clip()
        if not c:
            return
        f = int(round(float(tvar.get())))
        c["out"] = f
        if c["in"] is not None and c["in"] > f:
            c["in"] = None
        update_time_label()

    def clear_io(*_):
        c = current_clip()
        if c:
            c["in"] = c["out"] = None
            update_time_label()

    thumbs = ThumbWorker(jobs_q)
    thumbs.start()
    pop: dict = {"win": None, "img_lbl": None, "txt_lbl": None, "img": None}

    def pop_place(x_root):
        win = pop["win"]
        if not win:
            return
        win.update_idletasks()
        wd, ht = win.winfo_reqwidth(), win.winfo_reqheight()
        left = tscale.winfo_rootx()
        x = int(min(max(x_root - wd // 2, left - wd // 2), left + tscale.winfo_width() - wd // 2))
        x = max(0, min(x, win.winfo_screenwidth() - wd))
        win.geometry(f"+{x}+{max(0, tscale.winfo_rooty() - ht - 8)}")

    def pop_show(x_root, f, c):
        if not pop["win"]:
            w = tk.Toplevel(root)
            w.overrideredirect(True)
            w.attributes("-topmost", True)
            w.configure(bg=ACCENT)
            inner_f = tk.Frame(w, bg="#000000")
            inner_f.pack(padx=2, pady=2)
            pop["img_lbl"] = tk.Label(inner_f, bg="#000000", bd=0)
            pop["img_lbl"].pack()
            pop["txt_lbl"] = tk.Label(inner_f, bg="#000000", fg=FG, font=("Segoe UI", 9))
            pop["txt_lbl"].pack()
            pop["win"] = w
        fps = c["info"]["fps"] or 24.0
        pop["txt_lbl"].configure(text=f"frame {f + 1} / {total_frames(c['info'])}    {f / fps:.2f} s")
        pop_place(x_root)

    def pop_hide():
        if pop["win"]:
            pop["win"].destroy()
        pop["win"] = pop["img_lbl"] = pop["txt_lbl"] = pop["img"] = None

    def scrub_to(e):
        c = current_clip()
        if not c:
            return None
        hi = max(total_frames(c["info"]) - 1, 1)
        x0, x1 = tscale.coords(0)[0], tscale.coords(hi)[0]
        f = frame_from_x(e.x, x0, x1, 0, hi)
        tvar.set(f)
        thumbs.request(c["path"], frame_seek_time(c["info"], f), f)
        pop_show(e.x_root, f, c)
        return None

    def scrub_press(e):
        scrub["on"] = True
        scrub_to(e)
        return "break"                    # our own handling replaces the Scale's one-step-per-click

    def scrub_motion(e):
        if scrub["on"]:
            scrub_to(e)
        return "break"

    def scrub_release(e):
        was = scrub["on"]
        scrub["on"] = False
        pop_hide()
        if was:
            schedule_auto()
            schedule_orig()
        return "break"

    tscale.bind("<Button-1>", scrub_press)
    tscale.bind("<B1-Motion>", scrub_motion)
    tscale.bind("<ButtonRelease-1>", scrub_release)

    def step_frame(d):
        c = current_clip()
        if not c:
            return
        last = total_frames(c["info"]) - 1
        tvar.set(max(0, min(last, int(round(float(tvar.get()))) + d)))

    def _typing(e):
        try:
            return e.widget.winfo_class() in ("Entry", "TEntry", "TCombobox", "Text", "Spinbox")
        except Exception:
            return False

    def _arrow(e, d):
        try:
            if e.widget.winfo_class() in ("Scale", "Entry", "TEntry", "TCombobox", "Text", "Spinbox"):
                return None          # those already use the arrow keys
        except Exception:
            pass
        step_frame(d)
        return None

    root.bind_all("<Left>", lambda e: _arrow(e, -1))
    root.bind_all("<Right>", lambda e: _arrow(e, 1))
    for key, fn in (("i", set_in), ("I", set_in), ("o", set_out), ("O", set_out)):
        root.bind_all(f"<KeyPress-{key}>", lambda e, fn=fn: None if _typing(e) else fn())

    tvar.trace_add("write", update_time_label)
    auto_var.trace_add("write", schedule_auto)
    low_var.trace_add("write", schedule_auto)

    def open_selected_output(_e=None):
        sel = tree.selection()
        if not sel:
            return
        out = state["outputs"].get(int(sel[0]))
        if out and os.path.exists(out):
            try:
                if sys.platform == "win32":
                    subprocess.Popen(["explorer", "/select,", os.path.normpath(out)])
                elif sys.platform == "darwin":
                    subprocess.Popen(["open", "-R", out])
                else:
                    subprocess.Popen(["xdg-open", os.path.dirname(out)])
            except OSError:
                pass

    tree.bind("<Double-1>", open_selected_output)
    ttk.Button(crow, text="Add clips...", command=pick_clips).pack(side="left")
    ttk.Button(crow, text="Remove", command=remove_selected).pack(side="left", padx=(6, 0))
    ttk.Button(crow, text="Clear", command=clear_clips).pack(side="left", padx=(6, 0))

    # ================================================ behaviour
    def browse_lut():
        p = filedialog.askopenfilename(parent=root, title="Choose a 3D LUT (.cube)",
                                       filetypes=[("3D LUT", "*.cube"), ("All files", "*.*")])
        if p:
            V["custom_lut"].set(p)
            V["look"].set("custom")
        elif not V["custom_lut"].get():
            V["look"].set("arri")
        refresh_visibility()

    def on_look_choice():
        if V["look"].get() == "custom" and not V["custom_lut"].get():
            browse_lut()

    def refresh_visibility():
        if V["footage"].get() == "logc":
            logc_box.pack(fill="x")
            if V["logc_out"].get() == "rec709":
                look_box_f.pack(fill="x")
                if V["look"].get() == "custom":
                    lut_row.pack(anchor="w", pady=(2, 2))
                    lut_name.configure(text=os.path.basename(V["custom_lut"].get()) or "no file chosen")
                else:
                    lut_row.pack_forget()
            else:
                look_box_f.pack_forget()
        else:
            logc_box.pack_forget()
        if V["size"].get() == "custom":
            custom_row.pack(fill="x", pady=(4, 0))
        else:
            custom_row.pack_forget()
        size_box.current([k for k, _l in SIZES].index(V["size"].get()) if V["size"].get() in dict(SIZES) else 0)
        hint = dict(FORMATS).get(V["fmt"].get(), "")
        if V["quality"].get() == "draft":
            hint += "   -   Draft: about 2.5x faster, a little less grain"
        fmt_hint.configure(text=hint)
        weave_box.current([k for k, _l, _v in WEAVES].index(V["weave"].get()) if V["weave"].get() in
                          {k for k, _l, _v in WEAVES} else 0)
        dust_box.current([k for k, _l in DUSTS].index(V["dust"].get()) if V["dust"].get() in dict(DUSTS) else 0)
        gen_box.current([k for k, _l in GRAIN_GENS].index(V["gpu_grain"].get())
                        if V["gpu_grain"].get() in dict(GRAIN_GENS) else 0)

    def refresh_labels():
        exp_out.configure(text=exp_fn(float(V["exposure"].get())))
        dev_out.configure(text=dev_fn(float(V["develop"].get())))
        for out_, fn_, name_ in label_pairs:
            out_.configure(text=fn_(float(V[name_].get())))

    def on_changed():
        if loading["on"]:
            return
        refresh_labels()
        refresh_visibility()
        if not state["dirty"]:
            state["dirty"] = True
            redraw()
        state["dirty"] = True
        schedule_auto()

    hooks["changed"] = on_changed

    # ---- preview
    def preview_h(c, s):
        h = target_height(s) or c["info"]["h"]
        return max(64, (h // 2) // 2 * 2) if low_var.get() else h

    def start_preview(quiet=False):
        c = current_clip()
        if not c:
            if not quiet:
                messagebox.showinfo(APP_NAME, "Add a clip first (Add clips... or drop a file on the window).", parent=root)
            return
        if state["rendering"]:
            return
        problem = lut_problem(get_settings())
        if problem:
            if not quiet:
                messagebox.showwarning(APP_NAME, problem, parent=root)
            else:
                pstatus.configure(text="LUT problem - see Colour transform")
            return
        for k in ("preview_job", "orig_job"):
            if state[k] and state[k].is_alive():
                state[k].cancel()
        s = get_settings()
        state["preview_id"] += 1
        pid = state["preview_id"]
        out_png = os.path.join(tmpdir, f"preview_{pid}.png")
        orig_png = os.path.join(tmpdir, f"orig_{pid}.png")
        t = frame_seek_time(c["info"], float(tvar.get()))
        h = preview_h(c, s)
        args = build_args(s)
        if low_var.get():
            args = with_height(args, h)                  # half height; the final render is never affected
        state["orig_gen"] += 1                           # any quick "Original" refresh still running is now stale
        if state["oq_job"] and state["oq_job"].is_alive():
            state["oq_job"].cancel()
        state["result_frame"] = int(round(float(tvar.get())))
        args += ["--still", "--start", f"{t:.4f}", "-o", out_png]
        job = Job(("preview", pid, out_png), engine_command(c["path"], args), jobs_q)
        state["preview_job"] = job
        ojob = Job(("orig", pid, orig_png), orig_frame_cmd(c["path"], t, h, orig_png), jobs_q)
        state["orig_job"] = ojob
        state["rendering_preview"] = True                # the previous frame stays up for A/B comparison
        state["dirty"] = False
        preview_btn.state(["disabled"])
        pstatus.configure(text="Rendering preview...")
        redraw()
        spin_tick()
        ojob.start()
        job.start()

    def flash(text):
        pstatus.configure(text=text)
        root.after(2500, lambda: pstatus.configure(text="") if not state["rendering_preview"] else None)

    def snapshot():
        showing_result = show_var.get() == "result"
        src = state["result_path"] if showing_result else state["orig_path"]
        if not src or not os.path.exists(src):
            messagebox.showinfo(APP_NAME, "Make a preview first, then take the snapshot.", parent=root)
            return
        c = current_clip()
        base = os.path.splitext(os.path.basename(c["path"]))[0] if c else "frame"
        opts = {"parent": root, "title": "Save snapshot", "defaultextension": ".png",
                "filetypes": [("PNG image", "*.png")],
                "initialfile": f"{base}_frame{int(round(float(tvar.get()))) + 1}{'' if showing_result else '_original'}.png"}
        if c:
            opts["initialdir"] = os.path.dirname(c["path"])
        dest = filedialog.asksaveasfilename(**opts)
        if dest:
            try:
                shutil.copyfile(src, dest)
                flash("Snapshot saved")
            except OSError as e:
                messagebox.showerror(APP_NAME, f"Could not save the snapshot: {e}", parent=root)

    def copy_settings():
        s = get_settings()
        state["clipboard"] = s
        try:
            root.clipboard_clear()
            root.clipboard_append(json.dumps(s))
        except Exception:
            pass
        flash("Settings copied")

    def paste_settings():
        s = state["clipboard"]
        if not isinstance(s, dict):
            flash("Nothing to paste - press Copy settings first")
            return
        apply_settings(s)
        flash("Settings pasted")

    def reset_settings():
        apply_settings(default_settings())
        flash("Reset to defaults")

    snap_btn.configure(command=snapshot)
    copy_btn.configure(command=copy_settings)
    paste_btn.configure(command=paste_settings)
    reset_btn.configure(command=reset_settings)
    preview_btn.configure(command=start_preview)

    # ---- render queue
    def set_render_ui(running):
        state["rendering"] = running
        start_btn.state(["disabled"] if running else ["!disabled"])
        cancel_btn.state(["!disabled"] if running else ["disabled"])
        sel_btn.state(["disabled"] if running else ["!disabled"])
        preview_btn.state(["disabled"] if running else ["!disabled"])

    def next_clip():
        q = state["queue"]
        if state["render_cancelled"] or state["pos"] >= len(q):
            finish_render()
            return
        i = q[state["pos"]]
        c = state["clips"][i]
        c["status"] = "Rendering"
        set_status(i, "Rendering...", "run")
        tree.selection_set(str(i))
        args = build_args(state["settings"]) + section_args(c["info"], *state["sections"].get(i, (None, None)))
        job = Job(("render", i, None), engine_command(c["path"], args), jobs_q)
        state["render_job"] = job
        state["last_frac"] = 0.0
        prog_clip.configure(value=0)
        prog_txt.configure(text=f"Clip {state['pos'] + 1} of {len(q)}: starting...")
        log(f"--- {os.path.basename(c['path'])}")
        job.start()

    def start_render(only_selected=False):
        if state["rendering"]:
            return
        if not state["clips"]:
            messagebox.showinfo(APP_NAME, "Add one or more clips first.", parent=root)
            return
        if not find_tool("ffmpeg"):
            messagebox.showerror(APP_NAME, "ffmpeg was not found. Put ffmpeg.exe and ffprobe.exe next to this "
                                           "program or install them and add them to PATH.", parent=root)
            return
        problem = lut_problem(get_settings())
        if problem:
            messagebox.showwarning(APP_NAME, problem, parent=root)
            return
        if only_selected:
            c = current_clip()
            queue_ids = [state["clips"].index(c)] if c else []
        else:
            queue_ids = list(range(len(state["clips"])))
        if not queue_ids:
            return
        if auto["after"] is not None:
            try:
                root.after_cancel(auto["after"])
            except Exception:
                pass
            auto["after"] = None
        for k in ("preview_job", "orig_job"):
            if state[k] and state[k].is_alive():
                state[k].cancel()
        state["settings"] = get_settings()
        save_last()
        state["queue"] = queue_ids
        state["sections"] = {i: (state["clips"][i]["in"], state["clips"][i]["out"]) for i in queue_ids}
        for i in queue_ids:
            state["clips"][i]["status"] = "Queued"
            set_status(i, "Queued")
            state["outputs"].pop(i, None)
        state.update(pos=0, ok=0, bad=0, render_cancelled=False)
        prog_all.configure(value=0)
        set_render_ui(True)
        next_clip()

    def finish_render():
        set_render_ui(False)
        state["render_job"] = None
        prog_clip.configure(value=0)
        if state["render_cancelled"]:
            prog_txt.configure(text="Cancelled.")
        else:
            prog_all.configure(value=100)
            prog_txt.configure(text=f"Finished: {state['ok']} done" + (f", {state['bad']} failed" if state["bad"] else "")
                               + ".  Double-click a finished clip to show it in its folder.")

    def cancel_render():
        if state["render_job"] and state["rendering"]:
            state["render_cancelled"] = True
            state["render_job"].cancel()
            prog_txt.configure(text="Cancelling...")

    start_btn.configure(command=start_render)
    sel_btn.configure(command=lambda: start_render(True))
    cancel_btn.configure(command=cancel_render)
    cancel_btn.state(["disabled"])

    # ---- poll engine output
    def poll():
        try:
            while True:
                (kind, ident, extra), what, payload = jobs_q.get_nowait()
                if kind == "render":
                    handle_render(ident, what, payload)
                elif kind == "preview":
                    if ident == state["preview_id"]:
                        handle_preview(what, payload, extra)
                elif kind == "orig":
                    if ident == state["preview_id"] and what == "exit" and payload == 0 and os.path.exists(extra):
                        img = cv2.imread(extra)
                        if img is not None:
                            old_o = state["orig_path"]
                            state["orig"] = img
                            state["orig_path"] = extra
                            if old_o and old_o != extra and old_o != state["oq_path"]:
                                try:
                                    os.remove(old_o)
                                except OSError:
                                    pass
                            if show_var.get() == "orig":
                                redraw()
                elif kind == "origq":
                    if ident == state["orig_gen"] and what == "exit" and payload == 0 and os.path.exists(extra):
                        img = cv2.imread(extra)
                        if img is not None:
                            old = state["oq_path"]
                            state["orig"], state["orig_path"], state["oq_path"] = img, extra, extra
                            if old and old != extra:
                                try:
                                    os.remove(old)
                                except OSError:
                                    pass
                            redraw()
                elif kind == "thumb":
                    if pop["win"] and scrub["on"]:
                        pop["img"] = tk.PhotoImage(data=base64.b64encode(payload).decode("ascii"))
                        pop["img_lbl"].configure(image=pop["img"])
                        pop_place(pop["win"].winfo_pointerx())
        except queue.Empty:
            pass
        root.after(80, poll)

    def handle_preview(what, payload, png):
        if what == "line":
            if not parse_progress(payload):
                log(payload)
        elif what == "exit":
            state["rendering_preview"] = False
            preview_btn.state(["!disabled"] if not state["rendering"] else ["disabled"])
            pstatus.configure(text="")
            img = cv2.imread(png) if payload == 0 and os.path.exists(png) else None
            if img is None:
                if payload != -2:
                    pstatus.configure(text="Preview failed - see the log")
                redraw()                               # removes the spinner; the held frame stays
                if payload != -2 and state["result"] is None:
                    show_message("Preview failed. The log on the right has the details.")
                return
            state["result"] = img
            if state["result_frame"] != int(round(float(tvar.get()))):
                state["dirty"] = True
            old_png = state["result_path"]
            if old_png and old_png != png:
                try:
                    os.remove(old_png)
                except OSError:
                    pass
            state["result_path"] = png
            redraw()

    def handle_render(i, what, payload):
        n = len(state["queue"])
        pos = state["pos"]
        if what == "line":
            pr = parse_progress(payload)
            if pr:
                frame, total, fps, eta = pr
                frac = (frame / total) if total else 0.0
                state["last_frac"] = frac
                prog_clip.configure(value=frac * 100)
                prog_all.configure(value=((pos + frac) / n) * 100)
                prog_txt.configure(text=f"Clip {pos + 1} of {n}: frame {frame}" + (f"/{total}" if total else "")
                                   + f"   {fps:.2f} fps" + (f"   about {eta:.1f} min left" if eta else ""))
                set_status(i, f"{frac * 100:.0f}%", "run")
            else:
                m = re.match(r"done:\s*(.+)$", payload)
                if m:
                    state["outputs"][i] = m.group(1).strip()
                log(payload)
        elif what == "exit":
            c = state["clips"][i]
            if payload == 0 and i in state["outputs"]:
                c["status"] = "Done"
                set_status(i, "Done", "done")
                state["ok"] += 1
            elif payload == -2:
                c["status"] = "Queued"
                set_status(i, "Cancelled")
            else:
                c["status"] = "Error"
                set_status(i, "Error - see log", "err")
                state["bad"] += 1
            state["pos"] = pos + 1
            prog_all.configure(value=(state["pos"] / n) * 100)
            next_clip()

    # ---- first run: fetch ffmpeg automatically (Windows)
    def first_run_setup():
        win = tk.Toplevel(root)
        win.title(f"{APP_NAME} - first-time setup")
        win.configure(bg=PANEL)
        win.geometry("460x170")
        win.resizable(False, False)
        win.transient(root)
        ttk.Label(win, text="Setting up Filmfake (first run only)", style="Big.TLabel").pack(anchor="w", padx=16, pady=(14, 2))
        msg = ttk.Label(win, text="Downloading ffmpeg, the video engine Filmfake uses. This happens once.",
                        style="Dim.TLabel", wraplength=420)
        msg.pack(anchor="w", padx=16)
        bar = ttk.Progressbar(win, maximum=100)
        bar.pack(fill="x", padx=16, pady=(12, 4))
        info = ttk.Label(win, text="Connecting...", style="Dim.TLabel")
        info.pack(anchor="w", padx=16)
        flags = {"cancel": False, "done": None, "pct": 0.0, "txt": "Connecting..."}

        def progress(done, total):
            flags["pct"] = (done / total * 100.0) if total else 0.0
            flags["txt"] = f"{done / 1e6:.0f} MB" + (f" of {total / 1e6:.0f} MB" if total else "")

        def work():
            flags["done"] = ensure_ffmpeg(progress, lambda: flags["cancel"])

        def cancel():
            flags["cancel"] = True

        ttk.Button(win, text="Cancel", command=cancel).pack(anchor="e", padx=16, pady=(10, 0))
        threading.Thread(target=work, daemon=True).start()

        def tick():
            if flags["done"] is None:
                bar.configure(value=flags["pct"])
                info.configure(text=flags["txt"])
                root.after(150, tick)
                return
            ok, why = flags["done"]
            win.destroy()
            if not ok:
                messagebox.showwarning(
                    APP_NAME, "Filmfake could not download ffmpeg automatically "
                              f"({why}).\n\nPut ffmpeg.exe and ffprobe.exe in:\n{tools_dir()}\n"
                              "(or next to this program) and restart.", parent=root)

        root.after(150, tick)

    # ---- last settings, close
    def save_last():
        try:
            with open(os.path.join(folder, "last.json"), "w", encoding="utf-8") as fh:
                json.dump(dict(get_settings(), auto_preview=bool(auto_var.get()), low_res_preview=bool(low_var.get())), fh, indent=1)
        except OSError:
            pass

    def on_close():
        if state["rendering"]:
            if not messagebox.askyesno(APP_NAME, "A render is running. Cancel it and quit?", parent=root):
                return
            state["render_cancelled"] = True
            if state["render_job"]:
                state["render_job"].cancel()
        for k in ("preview_job", "orig_job"):
            if state[k] and state[k].is_alive():
                state[k].cancel()
        save_last()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)

    # ---- start up
    try:
        with open(os.path.join(folder, "last.json"), "r", encoding="utf-8") as fh:
            last = json.load(fh)
        apply_settings(last)
        auto_var.set(bool(last.get("auto_preview", False)))
        low_var.set(bool(last.get("low_res_preview", False)))
    except (OSError, ValueError, AttributeError):
        apply_settings(default_settings())
    refresh_visibility()
    refresh_labels()
    state["dirty"] = True
    if not find_tool("ffmpeg") or not find_tool("ffprobe"):
        if sys.platform == "win32":
            root.after(300, first_run_setup)
        else:
            root.after(300, lambda: messagebox.showwarning(
                APP_NAME, "ffmpeg / ffprobe were not found. Install them and add them to PATH before rendering.",
                parent=root))
    enable_file_drop(root, add_clips)
    if initial_clips:
        root.after(200, lambda: add_clips(initial_clips))
    root.after(200, redraw)
    root.after(80, poll)
    setattr(root, "_app", {"state": state, "V": V, "A": A, "add_clips": add_clips, "start_preview": start_preview,
                 "start_render": start_render, "cancel_render": cancel_render, "apply": apply_settings,
                 "get": get_settings, "tree": tree, "log": log_txt, "auto": auto_var, "zoom": zoom_var,
                 "tvar": tvar, "tlabel": tlabel, "iolabel": iolabel, "set_in": set_in, "set_out": set_out, "clear_io": clear_io,
                 "fullscreen": toggle_fullscreen, "first_run": first_run_setup, "tscale": tscale, "pop": pop, "scrub": scrub, "low": low_var, "step": step_frame, "fs": fs, "snapshot": snapshot, "copy": copy_settings,
                 "paste": paste_settings, "reset": reset_settings, "sel": lambda: start_render(True)})      # handles for automated tests
    root.mainloop()


if __name__ == "__main__":
    run_app([a for a in sys.argv[1:] if not a.startswith("--") and os.path.exists(a)])

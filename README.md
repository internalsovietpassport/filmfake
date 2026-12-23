# Filmfake

**Film emulation for video where the picture is built from the grain, not covered by it.**

Most "film grain" tools lay a looping scan of grain over a clean image. Filmfake works the other way round: the image is rebuilt out of simulated silver-halide crystals, one dye layer at a time, fresh on every frame. Zoom in and you are looking at grain that forms the picture, not noise stuck on top of it.

![Source on the left, Filmfake Super 35 3-perf on the right](docs/img/hero.jpg)

*Demo images in this page use a synthetic test scene (see `docs/demo/make_scene.py`), so there is a clean "before" to compare. Everything on the right is real Filmfake output.*

---

## Why it looks different

- **The tones are made of crystals.** Light is converted to the exposure each dye layer of a negative would receive. Five sizes of silver-halide crystal then respond to that exposure, and a crystal only shows up where exposure is mid-way through its response. So grain appears where film grain appears: big crystals dominate the shadows, fine ones carry the highlights, and there is nothing to "overlay".
- **Three dye layers, three grains.** Red, green and blue layers each get their own grain, so the grain picks up the colour of the scene instead of being grey noise.
- **New grain every frame, nothing loops.** Grain is generated at your output resolution on every frame (you can choose to hold it at a lower rate, such as 24 fps on 60 fps footage).
- **Sized in microns, not pixels.** Grain is defined in real units on the film gate, so Super 16 is physically coarser than Super 35 at any output size, the way it really is.
- **The grain moves the picture.** Fine detail is nudged by the grain structure, so edges breathe with it instead of sitting rigidly under a noise layer.

![The same pixels on three consecutive frames: the grain is different every time](docs/img/grain-every-frame.jpg)

*The same patch of pixels on three consecutive frames of a still image. Nothing is repeating.*

![Source versus Filmfake at 300% zoom](docs/img/grain-closeup.jpg)

> Filmfake is an emulation tuned by eye against reference footage. It is not a measured model of any particular film stock.

---

## Film formats

| Preset | Gate | What you get |
|---|---|---|
| **Super 35 (4-perf)** | 18.7 mm tall | Finest grain, gentle halation |
| **Super 35 (3-perf)** | 13.9 mm tall | A little coarser with more bite. A good all-rounder |
| **Super 16** | 7.41 mm tall | Coarse, soft, strong halation, more colourful grain |

![Super 35 4-perf, 3-perf and Super 16 at the same zoom](docs/img/stocks.jpg)

---

## The spicy features

### Halation
Bright highlights bleed a red-orange glow into their surroundings, the way light bounces back through a real negative. Glow sizes are defined in millimetres on the film, and the strength is adjustable.

![Halation off, default and strong](docs/img/halation.jpg)

### Exposure and push/pull development
- **Exposure (±3 stops)** corrects dark or bright footage *before* the film stage. Highlights roll off softly and keep their grain, and halation follows exposure on a log curve so lifting a dark clip doesn't make the whole frame glow.
- **Develop (±3, pull to push)** is a tone control in the spirit of push/pull processing. Pull gives softer contrast, finer grain and cleaner blacks. Push gives more contrast, coarser grain and denser blacks.

![Exposure -2, 0 and +2 stops](docs/img/exposure.jpg)
![Pull -3, normal and push +3](docs/img/develop.jpg)

### Colour timing and tint
Three printer-light sliders (red/cyan, green/magenta, blue/yellow, about 0.2 stop per point) work like a lab timing a print, and a cold-to-warm tint slider gives a quick overall shift. They change colour only, so brightness stays with the exposure control.

![Cold, neutral and warm tint](docs/img/tint.jpg)

### Gate weave, dust and hair
Organic frame weave (the grain travels with the image) plus randomly generated dust specks and gate hairs at light, medium or heavy settings. Nothing is looped, so a long clip never repeats the same hair.

### Footage and output
- **Rec709 video** or **ARRI LogC3 (EI 800)** footage in.
- LogC can come out as a finished **Rec709** image through a 3D LUT (or your own `.cube` file), or stay in **LogC** for grading.
- Render to **MP4**, **ProRes 422 / 422 HQ / 4444** or **lossless FFV1**, at the original size or scaled to 1080p / 1440p / 4K *before* the grain is made.

---

## The window

`filmfake_gui.py` is a drag-and-drop app built on the same engine, so the look is identical.

- Preview any frame with **Result / Original** toggle, fit, 100%, 50% and 25% sizes, a fullscreen view (**Ctrl+F**) and **snapshot** to PNG.
- A **scrubber** that jumps to the frame you click, with a small pop-up thumbnail while you drag, plus frame-step buttons and the arrow keys.
- The previous frame stays on screen while a new one renders, so you can A/B a change by eye. Optional **auto preview**, and a **low-res preview** for speed.
- **In / out points** (`I` and `O`) to render just part of a clip, a **render queue** for batches, and **Render selected clip**.
- **Saved looks**, plus **copy / paste / reset** of all settings for quick clip-to-clip changes.
- An **Advanced** drawer with every multiplier (grain, grain size, softening, halation amount and size, contrast, warp, sharpening, seed and more).

![The Filmfake controls panel (an earlier build)](docs/img/gui-controls.jpg)

---

## Download (Windows)

Get **Filmfake-Setup.exe** from the [Releases](../../releases) page (it has an optional NVIDIA GPU tick box), or **Filmfake-Setup-CPU.exe** for a smaller download without it. Install, open Filmfake, and on first launch it downloads ffmpeg by itself (about 90 MB, once). No Python needed.

## Quick start

**You need:** Python 3, `numpy`, `opencv-python`, and `ffmpeg` + `ffprobe` on your PATH. An NVIDIA GPU with [CuPy](https://cupy.dev) is optional and makes it a lot faster.

```bash
pip install numpy opencv-python
python filmfake_gui.py            # the window (or double-click filmfake_gui.bat on Windows)
```

Or from the command line:

```bash
# Rec709 clip, Super 35 3-perf, MP4
python filmfake.py clip.mp4 --preset 3perf --format mp4

# lift a dark clip by a stop, pull the development, warm it slightly
python filmfake.py clip.mp4 --preset s35 --exposure 1 --develop -1 --tint 20

# ARRI LogC3 in, keep LogC out (ProRes) for grading
python filmfake.py clip.mov --footage logc --out-curve logc --format prores422hq

# one frame to a PNG, to tune a look quickly
python filmfake.py clip.mp4 --still --start 12.5 -o frame.png
```

On Windows, `filmfake.bat` is a drag-and-drop menu: drop one or more clips on it and answer the prompts.

### LogC to Rec709
Filmfake can use ARRI's free LogC3-to-Rec709 LUT. It is **not included in this repository**: generate or download it from [ARRI's LUT Generator](https://www.arri.com/en/learn-help/learn-help-camera-system/tools/lut-generator) (LogC3 to Rec709, 33-point `.cube`), then either save it next to the scripts as `ARRI_LogC2Video_Classic709_adobe3d_33.cube` or pick it with **Load a LUT file** in the window / `--lut path.cube`. Without a LUT, Filmfake falls back to a built-in transform.

### Speed
Film-quality per-frame processing is heavy. On the author's PC, a GTX 1080 Ti renders at roughly 1.5 frames per second with GPU grain, against roughly 0.2 frames per second on CPU alone. Draft mode (about 2.5x faster, slightly less grain) and the low-res preview are there for working quickly. The final render is never affected by preview settings.

---

## Notes

- Filmfake is an independent project and is not affiliated with or endorsed by Kodak or ARRI. Their names are used only to describe what the tool is compatible with.
- Rendering uses `ffmpeg`; if you distribute a build that bundles it, check the licence of the ffmpeg build you include.

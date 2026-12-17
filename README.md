# Tracey

Batch image export with reusable processing profiles.

![Tracey](docs/screenshot.png)

Drop JPEG, PNG, TIFF or PSD images, or folders of them, onto the window, configure the pipeline, and run the batch.
Every file passes through the enabled stages in order:

- **Color**: convert or assign sRGB, eciRGB v2, CMYK or ISO Coated v2, with rendering intent and black point compensation
- **Bit depth**: 8-bit, 16-bit or 32-bit float
- **Resolution / DPI**: resize, and tag or resample the DPI
- **Background**: fill with a color, as a separate layer or merged
- **Shadow**: composite a shadow file, optionally as K-only ink for CMYK
- **Path**: trace the alpha channel or a mask file into a Photoshop (clipping) path
- **Naming**: build the export names from parts: fixed text, the source or folder name, counters, dates, and input fields or choice lists filled in per file, e.g. a product ID
- **Write**: export to TIFF, PSD, JPEG and/or PNG

Profiles are saved to `tracey.db` in the working directory, or to another SQLite database chosen under **Settings**.
That choice is kept in `config.json`, in `%LOCALAPPDATA%\Tracey` on Windows and `~/.tracey` on macOS.

## Run

Requires [uv](https://docs.astral.sh/uv/) and Python 3.14.

```bash
uv run tracey
```

## Build

Builds a standalone executable into `dist/` with PyInstaller.

```bash
uv run build.py
```

## License

[MIT](LICENSE)

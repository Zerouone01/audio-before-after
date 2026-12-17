# audio-before-after — Loudness-Matched Before/After Audio Demo Generator

> **Zero-dependency Python CLI (`ffmpeg` + stdlib only) for mixing & mastering engineers. Automatically picks the loudest/densest section of a track, matches integrated LUFS so the comparison is 100% honest, crossfades seamlessly (`BEFORE → 50 ms crossfade → AFTER`), and exports 320 kbps MP3 + 24-bit WAV.**

### Features
- **Honest loudness matching (LUFS):** Measures both files with `ffmpeg` `ebur128` so clients hear actual tonal/punch improvements rather than a volume trick
- **Automatic peak-section finder:** Scans 1-second energy windows to grab the chorus/drop automatically (or pass `--start` manually)
- **Batch or single-pair mode:** Drop pairs into `inbox/` or pass `raw.wav mix.wav` directly on the CLI
- **Dry-run by default:** Prints LUFS measurements, chosen window, and export plan unless `--go` is passed
- **Zero pip dependencies:** Uses only Python standard library + `ffmpeg` / `ffprobe`
- **Optional Telegram delivery:** Set `TG_BOT_TOKEN` and `TG_CHAT_ID` in `.env` (see `.env.example`) to auto-deliver finished 320 kbps MP3s

### Quick Start
```bash
# Preview (dry-run) on a single pair
python3 before_after.py raw_demo.wav final_mix.wav

# Render 15s BEFORE -> 50ms crossfade -> 15s AFTER
python3 before_after.py raw_demo.wav final_mix.wav --start 48 --seg 15 --go

# Batch-process all pairs in inbox/
mkdir -p inbox
python3 before_after.py --go
```
Exports are written to `output/` as `<name>_before_after.mp3` (320 kbps) and `<name>_before_after.wav` (24-bit PCM).

### License
MIT

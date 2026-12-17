#!/usr/bin/env python3
"""
Генератор аудио-сравнения «До / После» с точным выравниванием громкости по LUFS.
15 сек ДО -> плавный кроссфейд 50 мс -> 15 сек ПОСЛЕ.
Выдаёт два файла в папку output/:
  - <name>_before_after.mp3 (320 kbps — ready for Telegram / social sharing)
  - <name>_before_after.wav (24-bit PCM — archival / website quality)

Режимы запуска:
  python3 before_after.py --go                        # обработать все пары из папки inbox/
  python3 before_after.py raw.wav mix.wav --go        # обработать конкретную пару файлов
  python3 before_after.py raw.wav mix.wav --start 48 --seg 15 --go
  (без --go работает в режиме просмотра: измеряет LUFS, выбирает фрагмент и печатает план)
"""

from __future__ import annotations

import argparse
import datetime
import json
import mimetypes
import os
import re
import shutil
import struct
import subprocess
import sys
import urllib.request
import uuid
from pathlib import Path

from jobkit import Job

BASE_DIR = Path(__file__).resolve().parent
INBOX_DIR = BASE_DIR / "inbox"
OUT_DIR = BASE_DIR / "output"
ARCHIVE_DIR = BASE_DIR / "_archive"
FFMPEG = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
FFPROBE = shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"
AUDIO_EXTS = {".wav", ".mp3", ".flac", ".aiff", ".aif", ".m4a"}

job = Job("генератор До/После", BASE_DIR)


def get_duration(path: Path) -> float:
    out = subprocess.check_output([
        FFPROBE, "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path)
    ])
    return float(out.strip())


def find_best_segment_start(path: Path, seg_len: float, total_dur: float) -> float:
    """Находит начало самого плотного/громкого фрагмента длиной seg_len (с шагом 1 сек)."""
    if total_dur <= seg_len + 1.0:
        return 0.0
    # Декодируем в 1000 Hz mono s16le для мгновенного поиска пика энергии
    raw = subprocess.check_output([
        FFMPEG, "-v", "error", "-i", str(path),
        "-ac", "1", "-ar", "1000", "-f", "s16le", "-"
    ])
    n_samples = len(raw) // 2
    samples = struct.unpack(f"<{n_samples}h", raw)
    # Энергия по 1-секундным окнам
    sec_energy = []
    for s in range(0, n_samples, 1000):
        chunk = samples[s:s + 1000]
        if not chunk:
            break
        sec_energy.append(sum(x * x for x in chunk) / len(chunk))

    win = max(1, int(round(seg_len)))
    if len(sec_energy) <= win:
        return 0.0

    # Не берём самые первые и самые последние 3 секунды, если трек длиннее 40с
    min_start = 4 if len(sec_energy) > win + 10 else 0
    max_start = len(sec_energy) - win - (2 if len(sec_energy) > win + 10 else 0)
    if max_start <= min_start:
        min_start, max_start = 0, len(sec_energy) - win

    best_start = min_start
    best_sum = -1.0
    cur_sum = sum(sec_energy[min_start:min_start + win])
    best_sum = cur_sum
    for i in range(min_start + 1, max_start + 1):
        cur_sum += sec_energy[i + win - 1] - sec_energy[i - 1]
        if cur_sum > best_sum:
            best_sum = cur_sum
            best_start = i
    return float(best_start)


def measure_lufs_and_peak(path: Path, start: float, duration: float) -> tuple[float, float]:
    """Возвращает (Integrated_LUFS, True_Peak_dBTP) для выбранного фрагмента."""
    proc = subprocess.run(
        [
            FFMPEG, "-nostats", "-ss", f"{start:.3f}", "-t", f"{duration:.3f}",
            "-i", str(path), "-af", "ebur128=peak=true:framelog=quiet",
            "-f", "null", "-"
        ],
        capture_output=True, text=True, check=False
    )
    stderr = proc.stderr
    m_i = re.search(r"I:\s+(-?\d+(?:\.\d+)?)\s+LUFS", stderr)
    m_tp = re.search(r"Peak:\s+(-?\d+(?:\.\d+)?)\s+dBFS", stderr)
    lufs = float(m_i.group(1)) if m_i else -14.0
    peak = float(m_tp.group(1)) if m_tp else -1.0
    return lufs, peak


def parse_start_arg(val: str | None) -> float | None:
    if not val:
        return None
    if ":" in val:
        parts = val.split(":")
        return float(parts[0]) * 60.0 + float(parts[1])
    return float(val)


def fmt_time(sec: float) -> str:
    m = int(sec) // 60
    s = int(sec) % 60
    return f"{m:02d}:{s:02d}"


def free_name(target: Path) -> Path:
    candidate, n = target, 2
    while candidate.exists():
        candidate = target.with_name(f"{target.stem}-{n}{target.suffix}")
        n += 1
    return candidate


def send_telegram_audio(mp3_path: Path, caption: str) -> bool:
    token = job.env("TG_BOT_TOKEN")
    chat_id = job.env("TG_CHAT_ID")
    url = f"https://api.telegram.org/bot{token}/sendAudio"
    boundary = uuid.uuid4().hex
    parts = []

    def add_field(name: str, value: str):
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode("utf-8")
        )

    add_field("chat_id", chat_id)
    add_field("caption", caption)
    add_field("parse_mode", "HTML")
    add_field("title", mp3_path.stem.replace("_before_after", " (До / После)"))
    add_field("performer", "MIXANDMASTER.GURU")

    file_bytes = mp3_path.read_bytes()
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"audio\"; filename=\"{mp3_path.name}\"\r\n"
        f"Content-Type: audio/mpeg\r\n\r\n".encode("utf-8") + file_bytes + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)

    req = urllib.request.Request(
        url, data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"}
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            res = json.loads(resp.read().decode("utf-8"))
            return bool(res.get("ok"))
    except Exception as e:
        job.log(f"Не удалось отправить аудио в Telegram: {type(e).__name__}: {e}")
        return False


def process_pair(raw_path: Path, mix_path: Path, title: str, start_sec: float | None, seg_len: float, target_lufs: float | None) -> None:
    dur_raw = get_duration(raw_path)
    dur_mix = get_duration(mix_path)
    common_dur = min(dur_raw, dur_mix)
    actual_seg = min(seg_len, common_dur)

    if start_sec is None:
        start_sec = find_best_segment_start(mix_path, actual_seg, common_dur)
    else:
        start_sec = max(0.0, min(start_sec, max(0.0, common_dur - actual_seg)))

    lufs_raw, peak_raw = measure_lufs_and_peak(raw_path, start_sec, actual_seg)
    lufs_mix, peak_mix = measure_lufs_and_peak(mix_path, start_sec, actual_seg)

    # Целевой LUFS: по умолчанию уровень более тихого файла (обычно ДО),
    # чтобы НЕ поднимать исходник в клиппинг и НЕ трогать динамику лимитером.
    if target_lufs is None:
        ref_lufs = min(lufs_raw, lufs_mix)
        # Если оба очень тихие (< -18 LUFS), можно безопасно приподнять до -14 если позволяет True Peak
        if ref_lufs < -18.0:
            headroom_raw = -0.5 - peak_raw
            headroom_mix = -0.5 - peak_mix
            max_safe_gain = min(headroom_raw, headroom_mix)
            ref_lufs = min(-14.0, max(lufs_raw, lufs_mix) if (max(lufs_raw, lufs_mix) - min(lufs_raw, lufs_mix)) <= max_safe_gain else ref_lufs)
    else:
        ref_lufs = target_lufs

    gain_raw = ref_lufs - lufs_raw
    gain_mix = ref_lufs - lufs_mix

    # Страховка от перегруза True Peak > -0.3 dBFS
    if peak_raw + gain_raw > -0.3 or peak_mix + gain_mix > -0.3:
        excess = max(peak_raw + gain_raw + 0.3, peak_mix + gain_mix + 0.3)
        gain_raw -= excess
        gain_mix -= excess
        ref_lufs -= excess

    end_sec = start_sec + actual_seg
    job.log(
        f"Проект «{title}» | Фрагмент: {fmt_time(start_sec)}–{fmt_time(end_sec)} ({actual_seg:.1f}с)\n"
        f"  ДО    ({raw_path.name}): {lufs_raw:.1f} LUFS (Peak {peak_raw:.1f} dBFS) -> сдвиг {gain_raw:+.2f} dB\n"
        f"  ПОСЛЕ ({mix_path.name}): {lufs_mix:.1f} LUFS (Peak {peak_mix:.1f} dBFS) -> сдвиг {gain_mix:+.2f} dB\n"
        f"  Итоговая громкость обоих кусков: {ref_lufs:.1f} LUFS"
    )

    if not job.go:
        job.log("Режим просмотра: файлы не создавались. Запусти с --go.")
        return

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    safe_title = re.sub(r"[^\w\s\-\.\(\)]", "", title).strip() or "track"
    out_wav = free_name(OUT_DIR / f"{safe_title}_before_after.wav")
    out_mp3 = free_name(OUT_DIR / f"{safe_title}_before_after.mp3")

    fade_out_at = max(0.5, actual_seg * 2.0 - 0.55)
    filter_complex = (
        f"[0:a]atrim=start={start_sec:.3f}:duration={actual_seg:.3f},asetpts=PTS-STARTPTS,"
        f"volume={gain_raw:.3f}dB,aresample=48000,afade=t=in:st=0:d=0.25[a0];"
        f"[1:a]atrim=start={start_sec:.3f}:duration={actual_seg:.3f},asetpts=PTS-STARTPTS,"
        f"volume={gain_mix:.3f}dB,aresample=48000[a1];"
        f"[a0][a1]acrossfade=d=0.05:c1=tri:c2=tri,afade=t=out:st={fade_out_at:.3f}:d=0.5[out]"
    )

    # 1. Рендерим WAV 24-bit
    subprocess.run([
        FFMPEG, "-y", "-v", "error",
        "-i", str(raw_path), "-i", str(mix_path),
        "-filter_complex", filter_complex,
        "-map", "[out]", "-c:a", "pcm_s24le", str(out_wav)
    ], check=True)

    # 2. Рендерим MP3 320 kbps с метаданными
    subprocess.run([
        FFMPEG, "-y", "-v", "error",
        "-i", str(out_wav),
        "-c:a", "libmp3lame", "-b:a", "320k",
        "-metadata", f"title={title} (До / После)",
        "-metadata", "artist=ZEROUONE · mixandmaster.guru",
        str(out_mp3)
    ], check=True)

    job.log(f"Готово:\n  WAV: {out_wav}\n  MP3: {out_mp3}")

    caption = (
        f"🎚 <b>До / После: {title}</b>\n"
        f"⏱ Фрагмент: <code>{fmt_time(start_sec)}–{fmt_time(end_sec)}</code> ({int(actual_seg)}с ДО → {int(actual_seg)}с ПОСЛЕ)\n"
        f"🔊 Выровнено по громкости: <b>{ref_lufs:.1f} LUFS</b>\n"
        f"• Было (ДО): {lufs_raw:.1f} LUFS (сдвиг {gain_raw:+.1f} dB)\n"
        f"• Было (ПОСЛЕ): {lufs_mix:.1f} LUFS (сдвиг {gain_mix:+.1f} dB)\n\n"
        f"<i>WAV 24-bit для сайта лежит в папке</i> <code>до-после/output/</code>"
    )
    if job.wait_for_network(["https://api.telegram.org/"], max_minutes=2):
        if send_telegram_audio(out_mp3, caption):
            job.log("MP3 sent to Telegram.")


def identify_pair(files: list[Path]) -> tuple[Path, Path] | None:
    if len(files) < 2:
        return None
    raw_cand = None
    mix_cand = None
    for f in files:
        low = f.stem.lower()
        if any(k in low for k in ("raw", "до", "before", "dry", "исход", "rough", "unmix")):
            raw_cand = f
        elif any(k in low for k in ("mix", "master", "после", "after", "wet", "final", "готов")):
            mix_cand = f
    if raw_cand and mix_cand and raw_cand != mix_cand:
        return raw_cand, mix_cand
    # Fallback: более тихий по LUFS файл считаем ДО, более громкий — ПОСЛЕ
    scored = []
    for f in files[:2]:
        dur = get_duration(f)
        lufs, _ = measure_lufs_and_peak(f, min(15.0, dur * 0.25), min(15.0, dur))
        scored.append((lufs, f))
    scored.sort(key=lambda x: x[0])
    return scored[0][1], scored[1][1]


def main() -> int:
    parser = argparse.ArgumentParser(description="Генератор До / После с выравниванием LUFS")
    parser.add_argument("files", nargs="*", help="Необязательно: путь_до путь_после")
    parser.add_argument("--title", default=None, help="Название трека")
    parser.add_argument("--start", default=None, help="Старт фрагмента (секунды или ММ:СС)")
    parser.add_argument("--seg", type=float, default=15.0, help="Длина каждого куска в секундах (по умолчанию 15)")
    parser.add_argument("--lufs", type=float, default=None, help="Целевой LUFS (по умолчанию авто-матч)")
    parser.add_argument("--go", action="store_true", help="Выполнить рендер и отправку")
    args = parser.parse_args()

    start_sec = parse_start_arg(args.start)

    with job.lock():
        job.log(f"Старт: {job.name}, режим {'ДЕЛАЮ' if job.go else 'ПРОСМОТР'}")
        if len(args.files) >= 2:
            raw_p = Path(args.files[0]).expanduser().resolve()
            mix_p = Path(args.files[1]).expanduser().resolve()
            if not raw_p.exists() or not mix_p.exists():
                job.log("Один из указанных файлов не найден.")
                return 2
            title = args.title or mix_p.stem
            process_pair(raw_p, mix_p, title, start_sec, args.seg, args.lufs)
            return 0

        # Режим разбора папки inbox/
        INBOX_DIR.mkdir(parents=True, exist_ok=True)
        subdirs = [d for d in sorted(INBOX_DIR.iterdir()) if d.is_dir() and not d.name.startswith(".")]
        root_audio = [f for f in sorted(INBOX_DIR.iterdir()) if f.is_file() and f.suffix.lower() in AUDIO_EXTS]

        processed = 0
        for sub in subdirs:
            auds = [f for f in sorted(sub.iterdir()) if f.is_file() and f.suffix.lower() in AUDIO_EXTS]
            pair = identify_pair(auds)
            if not pair:
                job.log(f"Пропускаю {sub.name}: нужно 2 аудиофайла (ДО и ПОСЛЕ).")
                continue
            process_pair(pair[0], pair[1], args.title or sub.name, start_sec, args.seg, args.lufs)
            processed += 1
            if job.go:
                dest = free_name(ARCHIVE_DIR / f"{datetime.date.today():%Y-%m-%d}_{sub.name}")
                ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
                shutil.move(str(sub), str(dest))

        if len(root_audio) >= 2:
            pair = identify_pair(root_audio[:2])
            if pair:
                title = args.title or pair[1].stem
                process_pair(pair[0], pair[1], title, start_sec, args.seg, args.lufs)
                processed += 1
                if job.go:
                    dest_dir = free_name(ARCHIVE_DIR / f"{datetime.date.today():%Y-%m-%d}_{title}")
                    dest_dir.mkdir(parents=True, exist_ok=True)
                    for f in pair:
                        shutil.move(str(f), str(dest_dir / f.name))

        if processed == 0:
            job.log(
                f"В папке {INBOX_DIR} пока нет пар файлов. "
                "Положи туда папку с 2 файлами (raw + mix) или передай два файла аргументами."
            )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        job.log(f"ОШИБКА: {type(error).__name__}: {error}")
        if job.go:
            job.send_telegram(f"❗️ Задача «{job.name}» упала: {type(error).__name__}", parse_mode="")
        sys.exit(1)

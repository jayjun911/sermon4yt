import os
import sys
import subprocess
import argparse
import re
import tempfile
from pathlib import Path
import imageio_ffmpeg

try:
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    if hasattr(sys.stderr, 'reconfigure'):
        sys.stderr.reconfigure(encoding='utf-8')
except Exception:
    pass

ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()


def format_time(seconds: float) -> str:
    m = int(seconds // 60)
    s = seconds % 60
    return f"{m:02d}:{s:05.2f}"


def get_file_info(file_path: Path, silence_thresh_db: float = -35.0) -> dict | None:
    # 1. Container duration
    cmd = [ffmpeg, "-i", str(file_path)]
    res = subprocess.run(cmd, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+\.\d+)", res.stderr)
    if not m:
        return None
    h, mn, s = m.groups()
    container_dur = int(h) * 3600 + int(mn) * 60 + float(s)

    # 2. Audio duration
    cmd_audio = [ffmpeg, "-i", str(file_path), "-map", "0:a", "-c", "copy", "-f", "null", "-"]
    res_a = subprocess.run(cmd_audio, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
    m_a = re.findall(r"time=(\d+):(\d+):(\d+\.\d+)", res_a.stderr)
    if not m_a:
        return None
    h, mn, s = m_a[-1]
    audio_dur = int(h) * 3600 + int(mn) * 60 + float(s)

    # 3. Detect trailing silence in audio
    check_start = max(0, audio_dur - 120)
    cmd_s = [
        ffmpeg, "-ss", str(check_start), "-i", str(file_path),
        "-map", "0:a", "-af", f"silencedetect=noise={silence_thresh_db}dB:d=1.0",
        "-f", "null", "-"
    ]
    res_s = subprocess.run(cmd_s, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")

    events = []
    for line in res_s.stderr.splitlines():
        sm = re.search(r"silence_start:\s*([-\d.]+)", line)
        if sm:
            events.append(("start", float(sm.group(1)) + check_start))
        em = re.search(r"silence_end:\s*([-\d.]+)", line)
        if em:
            events.append(("end", float(em.group(1)) + check_start))

    last_sound_time = audio_dur
    if events:
        last_event = events[-1]
        if last_event[0] == "start":
            last_sound_time = last_event[1]
        elif last_event[0] == "end" and (audio_dur - last_event[1]) < 0.5:
            for ev in reversed(events[:-1]):
                if ev[0] == "start":
                    last_sound_time = ev[1]
                    break

    return {
        "path": file_path,
        "container_dur": container_dur,
        "audio_dur": audio_dur,
        "gap": container_dur - audio_dur,
        "last_sound_time": last_sound_time,
        "tail_silence": audio_dur - last_sound_time
    }


def trim_file(file_path: Path, target_duration: float, backup: bool = False):
    temp_dir = file_path.parent
    with tempfile.NamedTemporaryFile(suffix=".mp4", dir=temp_dir, delete=False) as tmp:
        temp_out = Path(tmp.name)

    try:
        # Re-encode 1fps video with ultrafast stillimage, copy audio stream untouched
        cmd = [
            ffmpeg, "-y",
            "-i", str(file_path),
            "-t", f"{target_duration:.3f}",
            "-c:v", "libx264", "-preset", "ultrafast", "-tune", "stillimage",
            "-c:a", "copy",
            "-pix_fmt", "yuv420p",
            str(temp_out)
        ]
        res = subprocess.run(cmd, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
        if res.returncode != 0:
            raise RuntimeError(f"FFmpeg error: {res.stderr[-300:]}")

        if backup:
            bak_path = file_path.with_suffix(".mp4.bak")
            if bak_path.exists():
                bak_path.unlink()
            file_path.rename(bak_path)
            temp_out.rename(file_path)
        else:
            os.replace(temp_out, file_path)
    finally:
        if temp_out.exists():
            try:
                temp_out.unlink()
            except Exception:
                pass


def main():
    parser = argparse.ArgumentParser(description="Trim trailing silence and phantom video tails from MP4 files")
    parser.add_argument("--dir", default="./ytube", help="Directory containing MP4 files (default: ./ytube)")
    parser.add_argument("--mode", choices=["audio-end", "silence-detect"], default="audio-end",
                        help="Trim mode: 'audio-end' (cuts at audio stream end, removes ~80s blank tail) or 'silence-detect' (cuts trailing silence in audio)")
    parser.add_argument("--margin", type=float, default=1.5, help="Safety margin in seconds after sound stops (for silence-detect mode)")
    parser.add_argument("--threshold", type=float, default=-35.0, help="Silence detection threshold in dB (default: -35.0)")
    parser.add_argument("--dry-run", action="store_true", help="Analyze and display trim summary without modifying files")
    parser.add_argument("--backup", action="store_true", help="Keep original files as .bak")
    parser.add_argument("--file", help="Trim only a specific file (name or relative path)")
    args = parser.parse_args()

    base_dir = Path(args.dir)
    if not base_dir.exists():
        print(f"[Error] Directory not found: {base_dir}")
        return

    if args.file:
        cand = base_dir / args.file
        if not cand.exists():
            cand = Path(args.file)
        if not cand.exists():
            print(f"[Error] File not found: {args.file}")
            return
        mp4_files = [cand]
    else:
        mp4_files = sorted(base_dir.rglob("*.mp4"))

    if not mp4_files:
        print("No MP4 files found.")
        return

    print(f"Scanning {len(mp4_files)} file(s) in {base_dir} (Mode: {args.mode}) ...\n")
    print(f"{'No.':<4} | {'File':<40} | {'Current':<9} | {'Target':<9} | {'Trimmed':<9} | {'Status'}")
    print("-" * 90)

    total_trimmed_sec = 0.0
    items_to_process = []

    for idx, f in enumerate(mp4_files, 1):
        rel_path = f.relative_to(base_dir) if f.is_relative_to(base_dir) else f.name
        rel_str = str(rel_path)
        if len(rel_str) > 38:
            rel_str = "..." + rel_str[-35:]

        info = get_file_info(f, silence_thresh_db=args.threshold)
        if not info:
            print(f"{idx:<4} | {rel_str:<40} | {'-':<9} | {'-':<9} | {'-':<9} | [Err: Read fail]")
            continue

        c_dur = info["container_dur"]
        a_dur = info["audio_dur"]

        if args.mode == "audio-end":
            target_dur = a_dur
        else:
            # silence-detect
            target_dur = min(a_dur, info["last_sound_time"] + args.margin)

        trimmed_dur = max(0.0, c_dur - target_dur)

        status = "OK"
        if trimmed_dur < 1.0:
            status = "Skip (Clean)"
        else:
            status = f"-{trimmed_dur:.1f}s"
            total_trimmed_sec += trimmed_dur
            items_to_process.append((f, target_dur, c_dur, trimmed_dur))

        print(f"{idx:<4} | {rel_str:<40} | {format_time(c_dur):<9} | {format_time(target_dur):<9} | {format_time(trimmed_dur):<9} | {status}")

    print("-" * 90)
    print(f"Total time to be saved: {format_time(total_trimmed_sec)} ({total_trimmed_sec:.1f}s) across {len(items_to_process)} file(s).")

    if args.dry_run:
        print("\n[Dry-run] No changes made to files.")
        return

    if not items_to_process:
        print("\nAll files are already clean. Nothing to trim.")
        return

    print(f"\nProcessing {len(items_to_process)} file(s) ...")
    for idx, (f, target_dur, c_dur, trimmed_dur) in enumerate(items_to_process, 1):
        rel = f.name
        print(f"[{idx}/{len(items_to_process)}] Trimming {rel} ({format_time(c_dur)} -> {format_time(target_dur)}) ...", end="", flush=True)
        try:
            trim_file(f, target_dur, backup=args.backup)
            print(" [Done]")
        except Exception as e:
            print(f" [Failed: {e}]")

    print("\nAll trimming completed successfully!")


if __name__ == "__main__":
    main()

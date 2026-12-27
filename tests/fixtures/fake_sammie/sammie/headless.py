"""Fake Sammie: follows the contract of sammie/headless.py without models or CUDA.

The name of the input file decides what happens.
"""

import json
import os
import shutil
import signal
import struct
import sys
import threading
import time
import zlib
from pathlib import Path

CANCEL = threading.Event()
SETTINGS = {"sam_model", "grow", "matany_model", "matany_res"}


def write_rgb_matte_png(path: Path, frame: int) -> None:
    width = 64
    height = 48
    foreground_width = 16 + frame * 8
    foreground_value = 64 + frame * 64
    rows = []
    for _ in range(height):
        pixels = bytearray()
        for x in range(width):
            value = foreground_value if x < foreground_width else 0
            pixels.extend((value, value, value))
        rows.append(b"\x00" + bytes(pixels))

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    payload = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"".join(rows)))
        + chunk(b"IEND", b"")
    )
    path.write_bytes(payload)


def emit(**message):
    print(json.dumps(message), flush=True)


def finish(code, **result):
    emit(event="result", **result)
    os._exit(code)


def watch_input():
    while sys.stdin.buffer.read(1024):
        pass
    CANCEL.set()


def main():
    options = sys.argv[1:]
    assert options[0] == "-", options
    job = json.loads(sys.stdin.buffer.readline())
    unknown = set(job["settings"]) - SETTINGS
    if unknown:
        finish(1, status="error", reason=f"Unknown setting: {', '.join(unknown)}")
    if "--check" in options:
        finish(0, status="complete")
    assert "--cancel-on-eof" in options, options
    threading.Thread(target=watch_input, daemon=True).start()
    signal.signal(signal.SIGTERM, lambda *_: CANCEL.set())

    source = Path(job["input"])
    name = source.stem
    session = Path(job["session_dir"])
    session.mkdir()
    (session / "job.json").write_text(json.dumps(job), encoding="utf-8")
    print("text from the models", file=sys.stderr, flush=True)
    emit(event="progress", stage="loading", percent=0)

    if name == "slow":
        if CANCEL.wait(30):
            finish(130, status="cancelled")
    if name in ("stubborn", "silent"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        time.sleep(60)
    if name == "crash":
        os._exit(7)
    if name == "garbage":
        print("this is not JSON", flush=True)
        time.sleep(60)
    marker = source.with_suffix(".fake-retry-marker")
    if name == "retry" and not marker.exists():
        marker.write_text("first attempt failed", encoding="utf-8")
        finish(1, status="error", reason="Synthetic retryable failure")

    if name.startswith("oom") and not marker.exists():
        # Always for "oom-always" and "oom-alone", and only the first time for the others
        if name not in ("oom-always", "oom-alone"):
            marker.touch()
        free, own = ("100.00 MiB", "10.90 GiB") if name == "oom-alone" else ("164.56 MiB", "2.43 GiB")
        error = (f"CUDA out of memory. Tried to allocate 124.00 MiB. GPU 0 has a total capacity of 11.55 GiB "
                 f"of which {free} is free. Process 1 has 8.15 GiB memory in use. Including non-PyTorch "
                 f"memory, this process has {own} memory in use.")
        if job.get("output_dir"):
            (Path(job["output_dir"]) / "combined").mkdir()  # left halfway
        if name == "oom-log":  # Sammie only prints some errors
            print(f"Error during matting: {error}", file=sys.stderr, flush=True)
            error = "Matting failed. See the log."
        finish(1, status="error", reason=error)

    if "preview_path" in job:
        write_rgb_matte_png(Path(job["preview_path"]), 0)
    points = job.get("points")
    if (name.startswith(("nobody", "skip", "window-closed", "broken", "die"))) and not points:
        found = [{"frame": 0, "object_id": 0, "positive": True, "x": 1, "y": 2}] if name == "nobody2" else []
        finish(3, status="review", reason="Nothing was found", warnings=[], objects=[], points=found)

    saved = source.suffix == ".sammie" or bool(points)
    if job["selection"] is None and (name == "no-points" or not saved):
        finish(3, status="review", reason="The input has no saved points", warnings=[], objects=[])
    result = {
        "status": "complete",
        "warnings": ["The number of objects changes"] if name == "crowd" else [],
        "total_frames": 3, "width": 64, "height": 48, "selected_frame": 0,
        "source": "points" if saved else "text",
        "objects": [{"id": 0}] if saved else [{"id": 0, "label": job["selection"]["text"], "score": 0.9}],
    }
    if job.get("detect_only"):
        finish(0, **result)
    if name == "changes-during-render":
        with source.open("ab") as handle:
            handle.write(b"changed")
    folders = []
    for output in job["outputs"]:
        folders += {"combined": ["combined"], "separate": ["object_0"], "exr": ["exr"]}[output]
    for folder in folders:
        target = Path(job["output_dir"]) / folder
        target.mkdir()
        for frame in range(3):
            if name == "missing-frame" and frame == 1:
                continue
            if folder == "exr":  # made by the test, because there is no OpenCV here
                shutil.copy("frame.exr", target / f"{job['output_name']}.{frame:04d}.exr")
            else:
                write_rgb_matte_png(target / f"{job['output_name']}.{frame:04d}.png", frame)
    if name == "extra-folder":
        (Path(job["output_dir"]) / "object_1").mkdir()
    frames_written = 2 if name == "invalid-count" else 3
    if name == "invalid-size":
        result["width"] = 0
    finish(0, **result, frames_written=frames_written, empty_frames=[], outputs=folders, settings=job["settings"])


if __name__ == "__main__":
    main()

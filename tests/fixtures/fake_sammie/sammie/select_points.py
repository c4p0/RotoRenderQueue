"""Fake selection window: the name of each clip decides what the person does with it."""

import json
import os
import sys
from pathlib import Path


def emit(**message):
    print(json.dumps(message), flush=True)


def main():
    assert sys.argv[1:] == ["-"], sys.argv
    job = json.loads(sys.stdin.buffer.readline())
    session = Path(job["session_dir"])
    session.mkdir()
    Path("last_selection.json").write_text(json.dumps(job), encoding="utf-8")
    for index, clip in enumerate(job["clips"]):
        name = Path(clip["input"]).stem
        if name.startswith("skip"):
            emit(event="skipped", index=index)
        elif name.startswith("broken"):
            emit(event="failed", index=index, reason="Synthetic failure")
        elif name.startswith("window-closed"):
            break
        elif name.startswith("die"):
            os._exit(9)
        else:
            points = clip["points"] + [{"frame": 1, "object_id": 0, "positive": True, "x": 5, "y": 6}]
            emit(event="saved", index=index, points=points)
    emit(event="result", status="complete")


if __name__ == "__main__":
    main()

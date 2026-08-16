#!/usr/bin/env python3
"""Servidor Samosa falso para probar la cola sin importar modelos ni CUDA."""

import argparse
import hashlib
import json
import os
import struct
import threading
import time
import uuid
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

JOBS = {}
LOADED_PROJECT = ""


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


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print(fmt % args, flush=True)

    def json_response(self, body, status=200):
        encoded = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def body(self):
        length = int(self.headers.get("Content-Length", "0"))
        return json.loads(self.rfile.read(length).decode("utf-8")) if length else {}

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/health":
            self.json_response({
                "ok": True,
                "service": "samosa-ae",
                "repo": str(Path(self.server.sammie_repo).resolve()),
                "device": "cuda:0",
                "cuda": True,
                "mock": False,
                "backend_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            })
            return
        if parsed.path == "/api/job":
            job_id = parse_qs(parsed.query).get("id", [""])[0]
            job = JOBS.get(job_id)
            if job is None:
                self.json_response({"error": "Job not found"}, 404)
            else:
                self.json_response(job)
            return
        self.json_response({"error": "Endpoint not found"}, 404)

    def create_job(self, kind, result=None, running=False, failed=False):
        job_id = uuid.uuid4().hex
        status = "failed" if failed else ("running" if running else "complete")
        JOBS[job_id] = {
            "id": job_id,
            "kind": kind,
            "status": status,
            "progress": 25 if running else 100,
            "message": "Synthetic failure" if failed else (
                "Waiting for cancellation" if running else f"{kind} complete"
            ),
            "result": result,
            "error": "Synthetic retryable failure" if failed else None,
        }
        self.json_response(JOBS[job_id])

    def do_POST(self):
        global LOADED_PROJECT
        parsed = urlparse(self.path)
        payload = self.body()
        if parsed.path == "/api/project/load":
            LOADED_PROJECT = str(payload["path"])
            if Path(LOADED_PROJECT).stem == "slow-load":
                time.sleep(30)
            self.json_response({
                "loaded": True,
                "path": LOADED_PROJECT,
                "width": 64,
                "height": 48,
                "total_frames": 3,
                "points": [
                    {"frame": 0, "object_id": 0, "positive": True, "x": 10, "y": 10}
                ],
                "settings": {
                    "sam_model": (
                        "UnsupportedSAM"
                        if Path(LOADED_PROJECT).stem == "invalid-sam-model"
                        else "Base"
                    )
                },
            })
            return
        if parsed.path == "/api/settings":
            if Path(LOADED_PROJECT).stem == "ignore-settings":
                self.json_response({"settings": {"matany_model": "MatAnyone2"}})
            else:
                self.json_response({"settings": payload})
            return
        if parsed.path == "/api/propagate":
            project_path = Path(LOADED_PROJECT)
            retry_marker = project_path.with_suffix(".fake-retry-marker")
            failed = project_path.stem == "retry" and not retry_marker.exists()
            if failed:
                retry_marker.write_text("first attempt failed", encoding="utf-8")
            self.create_job(
                "propagation",
                running=project_path.stem == "slow",
                failed=failed,
            )
            return
        if parsed.path == "/api/matting":
            self.create_job("matting")
            return
        if parsed.path == "/api/export":
            if payload.get("output_type") != "Matting-Matte" or payload.get("format") != "png":
                self.json_response({"error": "Expected Matting-Matte/png export contract"}, 400)
                return
            if payload.get("object_id") != -1:
                self.json_response({"error": "Expected all-object export"}, 400)
                return
            if Path(LOADED_PROJECT).stem == "changes-during-render":
                with Path(LOADED_PROJECT).open("ab") as handle:
                    handle.write(b"changed")
            output_root = Path(payload["output_dir"])
            folder = output_root / (str(payload["name"]) + "_fake")
            folder.mkdir(parents=True)
            for frame in range(3):
                target = folder / f"{payload['name']}.{frame:04d}.png"
                write_rgb_matte_png(target, frame)
            result = {
                "folder": str(folder),
                "path": str(folder / f"{payload['name']}.0000.png"),
                "sequence": True,
                "frame_count": 3,
                "fps": 24.0,
            }
            project_name = Path(LOADED_PROJECT).stem
            if project_name == "invalid-sequence-metadata":
                result["sequence"] = False
            elif project_name == "invalid-path-metadata":
                result["path"] = str(folder / f"{payload['name']}.0001.png")
            elif project_name == "invalid-folder-metadata":
                result["folder"] = folder.name
            elif project_name == "invalid-count-metadata":
                result["frame_count"] = 2
            self.create_job("export", result)
            return
        if parsed.path == "/api/job/cancel":
            job = JOBS.get(str(payload.get("id")))
            if job is None:
                self.json_response({"error": "Job not found"}, 404)
            else:
                job["status"] = "cancelled"
                job["message"] = "Cancelled"
                self.json_response(job)
            return
        if parsed.path == "/shutdown":
            self.json_response({"ok": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        self.json_response({"error": "Endpoint not found"}, 404)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True)
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--parent-pid")
    parser.add_argument("--client-token")
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.sammie_repo = args.repo
    server.serve_forever()
    server.server_close()


if __name__ == "__main__":
    main()

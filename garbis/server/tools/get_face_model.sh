#!/usr/bin/env bash
# Downloads the face model (camera.py, 2026-12-28): MediaPipe Face Landmarker, ~4 MB, runs on the CPU.
# Goes in data/models/ (git-ignored). Restart Garbis afterwards.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p data/models
url=https://storage.googleapis.com/mediapipe-models/face_landmarker/face_landmarker/float16/1/face_landmarker.task
curl -fSL -o data/models/face_landmarker.task.part "$url"
mv data/models/face_landmarker.task.part data/models/face_landmarker.task
ls -lh data/models/face_landmarker.task

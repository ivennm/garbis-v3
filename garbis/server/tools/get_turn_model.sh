#!/usr/bin/env bash
# Downloads Smart Turn v3.2 (turn_end.py, 2026-12-29): hears whether I've finished talking, 8 MB, runs on the CPU.
# Goes in data/models/ (git-ignored). Restart Garbis afterwards.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p data/models
url=https://huggingface.co/pipecat-ai/smart-turn-v3/resolve/f766f81d3cfdf7737ac64aad813d91bbfd56bf93/smart-turn-v3.2-cpu.onnx
curl -fSL -o data/models/smart-turn.onnx.part "$url"
echo "2bb026316b14a660486a75b1733cd3fbab8c2fd0314dc9af7be49f8cca967e4f  data/models/smart-turn.onnx.part" | sha256sum -c
mv data/models/smart-turn.onnx.part data/models/smart-turn.onnx
ls -lh data/models/smart-turn.onnx

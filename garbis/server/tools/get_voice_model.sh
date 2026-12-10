#!/usr/bin/env bash
# Downloads the voice recognition model (voices.py, 2026-12-10): NeMo TitaNet-small as ONNX, ~40 MB, from the
# sherpa-onnx releases. Goes in data/models/ (git-ignored). Restart Garbis afterwards.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p data/models
url=https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/nemo_en_titanet_small.onnx
curl -fSL -o data/models/nemo_en_titanet_small.onnx.part "$url"
mv data/models/nemo_en_titanet_small.onnx.part data/models/nemo_en_titanet_small.onnx
ls -lh data/models/nemo_en_titanet_small.onnx

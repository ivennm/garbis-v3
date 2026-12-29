"""Has he finished talking, or is he just pausing? (2026-12-29)

Smart Turn v3.2 (pipecat-ai, BSD-2, 8 MB ONNX, CPU): judges from the sound of the last 8 seconds whether a phrase is
over. Asked once per pause, config.TURN_CHECK_MS into it (conversation._on_pause):
  sounds finished   -> the phrase ends right there instead of after MIC_END_SILENCE_MS
  sounds unfinished -> "garbis, can you tell me about the, um..." gets up to MIC_HOLD_SILENCE_MS
  not sure          -> MIC_END_SILENCE_MS, as before
No model file (tools/get_turn_model.sh) = always MIC_END_SILENCE_MS.
"""
import asyncio
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from . import config

log = logging.getLogger(__name__)

SAMPLE_RATE = 16000
SECONDS = 8
SAMPLES = SECONDS * SAMPLE_RATE
MEL_FRAMES = SECONDS * 100


class TurnEnd:
    def __init__(self, path: Path | str = config.TURN_MODEL):
        self.path = Path(path)
        self.session = None
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="turn-end")

    def load(self) -> bool:
        if not self.path.exists():
            log.info("turn end: no model (tools/get_turn_model.sh); a fixed %d ms pause", config.MIC_END_SILENCE_MS)
            return False
        try:
            import onnxruntime
            from faster_whisper.feature_extractor import FeatureExtractor
            opts = onnxruntime.SessionOptions()
            opts.inter_op_num_threads = 1
            opts.intra_op_num_threads = 2
            session = onnxruntime.InferenceSession(str(self.path), sess_options=opts,
                                                   providers=["CPUExecutionProvider"])
            self.mel = FeatureExtractor(chunk_length=SECONDS)
            self.input = session.get_inputs()[0].name
            self.session = session
            t = time.monotonic()
            self._run(np.zeros(SAMPLE_RATE, dtype=np.float32))
            log.info("turn end: Smart Turn ready (%.0f ms a check)", (time.monotonic() - t) * 1000)
        except Exception as e:
            self.session = None
            log.warning("turn end: couldn't load the model (%s: %s)", type(e).__name__, e)
        return self.session is not None

    async def finished(self, audio: np.ndarray) -> float | None:
        """0..1, how finished the phrase sounds; None = can't tell."""
        if self.session is None:
            return None
        try:
            return await asyncio.get_running_loop().run_in_executor(self.executor, self._run, audio)
        except Exception as e:
            log.warning("turn end: check failed (%s: %s)", type(e).__name__, e)
            return None

    def _run(self, audio: np.ndarray) -> float:
        a = np.asarray(audio, dtype=np.float32)[-SAMPLES:]
        a = np.pad(a, (SAMPLES - len(a), 0))                      # the model wants the phrase at the end
        a = ((a - a.mean()) / np.sqrt(a.var() + 1e-7)).astype(np.float32)
        mel = self.mel(a, padding=0)[:, :MEL_FRAMES].astype(np.float32)
        return float(np.asarray(self.session.run(None, {self.input: mel[None]})[0]).reshape(-1)[0])

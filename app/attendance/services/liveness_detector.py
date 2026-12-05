"""Thread-safe neural/passive face anti-spoofing and bounded async worker execution."""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from typing import Any, Callable, Optional, Tuple, TypeVar
import weakref

import anyio
from fastapi import HTTPException, status

from app.core.config import settings

logger = logging.getLogger(__name__)
T = TypeVar("T")

_loop_limiters: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, anyio.CapacityLimiter]" = (
    weakref.WeakKeyDictionary()
)
_limiter_lock = threading.Lock()
_onnx_lock = threading.Lock()
_onnx_session: Any = None
_onnx_loaded_path: Optional[str] = None
_onnx_load_error: Optional[str] = None


def get_face_worker_limiter() -> anyio.CapacityLimiter:
    """Return a per-event-loop CapacityLimiter for CPU-bound face operations."""
    max_workers = max(1, min(int(getattr(settings, "FACE_PROCESSING_MAX_WORKERS", 4)), 32))
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return anyio.CapacityLimiter(max_workers)
    with _limiter_lock:
        limiter = _loop_limiters.get(loop)
        if limiter is None or limiter.total_tokens != max_workers:
            limiter = anyio.CapacityLimiter(max_workers)
            _loop_limiters[loop] = limiter
        return limiter


async def run_in_face_worker(func: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Execute blocking image/face processing in a bounded thread pool with timeout."""
    timeout_seconds = max(
        0.5, float(getattr(settings, "FACE_PROCESSING_TIMEOUT_SECONDS", 15.0))
    )
    limiter = get_face_worker_limiter()

    def _runner() -> T:
        return func(*args, **kwargs)

    try:
        with anyio.fail_after(timeout_seconds):
            return await anyio.to_thread.run_sync(
                _runner, abandon_on_cancel=True, limiter=limiter
            )
    except TimeoutError as exc:
        logger.warning("Face processing exceeded timeout of %.1fs", timeout_seconds)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "FACE_PROCESSING_TIMEOUT",
                "message": "Biometric verification timed out under server load. Please retry.",
            },
        ) from exc


def reset_liveness_model_cache() -> None:
    """Clear cached ONNX session (intended for tests)."""
    global _onnx_session, _onnx_loaded_path, _onnx_load_error
    with _onnx_lock:
        _onnx_session = None
        _onnx_loaded_path = None
        _onnx_load_error = None


def _get_onnx_liveness_session() -> Tuple[Any, Optional[str]]:
    """Thread-safe lazy loader for configured ONNX face anti-spoofing model."""
    global _onnx_session, _onnx_loaded_path, _onnx_load_error
    model_path = (getattr(settings, "FACE_LIVENESS_MODEL_PATH", "") or "").strip()
    if not model_path:
        return None, "FACE_LIVENESS_MODEL_PATH is not configured."

    with _onnx_lock:
        if _onnx_session is not None and _onnx_loaded_path == model_path:
            return _onnx_session, None
        if not os.path.isfile(model_path):
            _onnx_session = None
            _onnx_loaded_path = model_path
            _onnx_load_error = f"Liveness ONNX model file not found at configured path."
            return None, _onnx_load_error
        try:
            import onnxruntime as ort  # type: ignore

            opts = ort.SessionOptions()
            opts.intra_op_num_threads = 2
            opts.inter_op_num_threads = 1
            session = ort.InferenceSession(
                model_path,
                sess_options=opts,
                providers=["CPUExecutionProvider"],
            )
            _onnx_session = session
            _onnx_loaded_path = model_path
            _onnx_load_error = None
            return _onnx_session, None
        except Exception as exc:
            _onnx_session = None
            _onnx_loaded_path = model_path
            _onnx_load_error = f"Failed to initialize ONNX liveness runtime: {exc}"
            logger.error("Failed to load ONNX face liveness model: %s", exc)
            return None, _onnx_load_error


def _run_onnx_inference(session: Any, face_crop_rgb: Any) -> float:
    """Run ONNX anti-spoofing inference on a cropped RGB face array."""
    import cv2
    import numpy as np

    inputs = session.get_inputs()
    input_meta = inputs[0]
    input_shape = input_meta.shape
    target_h = int(input_shape[2]) if len(input_shape) >= 4 and isinstance(input_shape[2], int) else 80
    target_w = int(input_shape[3]) if len(input_shape) >= 4 and isinstance(input_shape[3], int) else 80

    resized = cv2.resize(face_crop_rgb, (target_w, target_h), interpolation=cv2.INTER_AREA)
    arr = resized.astype(np.float32) / 255.0
    if len(input_shape) == 4 and (input_shape[1] == 3 or not isinstance(input_shape[1], int)):
        # Standard NCHW
        tensor = np.transpose(arr, (2, 0, 1))[np.newaxis, ...]
    else:
        tensor = arr[np.newaxis, ...]

    outputs = session.run(None, {input_meta.name: tensor})
    logits = np.asarray(outputs[0]).squeeze()
    if logits.ndim == 0:
        prob = float(logits)
        return max(0.0, min(1.0, prob if 0.0 <= prob <= 1.0 else 1.0 / (1.0 + np.exp(-prob))))
    if logits.size == 1:
        val = float(logits.item())
        return max(0.0, min(1.0, val if 0.0 <= val <= 1.0 else float(1.0 / (1.0 + np.exp(-val)))))
    # Multi-class logits: softmax (class 1 = live in standard binary FAS, or index 1 among [spoof, live, ...])
    exp = np.exp(logits - np.max(logits))
    probs = exp / np.sum(exp)
    live_prob = float(probs[1] if probs.size > 1 else probs[0])
    return max(0.0, min(1.0, live_prob))


def verify_face_liveness_hybrid(
    rgb_array: Any,
    face_location: Tuple[int, int, int, int],
    *,
    min_score: float = 0.45,
) -> float:
    """Verify face anti-spoofing liveness.

    Fail-closed behavior (A14):
    - When ``is_neural_liveness_required`` is True (explicit ``FACE_LIVENESS_REQUIRED=True``
      or production environment), a working ONNX neural PAD model is mandatory; missing
      models/runtime raise HTTP 503 ``LIVENESS_MODEL_UNAVAILABLE``.
    - When neural PAD is optional in non-production/test environments, passive optical +
      frequency-domain checks execute (never returning a fake 1.0 score).
    """
    import cv2
    import numpy as np

    top, right, bottom, left = face_location
    h, w = rgb_array.shape[:2]
    pad_y = max(0, int((bottom - top) * 0.15))
    pad_x = max(0, int((right - left) * 0.15))
    y1, y2 = max(0, top - pad_y), min(h, bottom + pad_y)
    x1, x2 = max(0, left - pad_x), min(w, right + pad_x)
    crop = rgb_array[y1:y2, x1:x2]

    if crop.size == 0 or crop.shape[0] < 16 or crop.shape[1] < 16:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "FACE_QUALITY_LOW", "message": "Face crop is too small for liveness inspection."},
        )

    require_neural = bool(
        getattr(settings, "FACE_LIVENESS_REQUIRED", False)
        or getattr(settings, "is_production", False)
        or getattr(settings, "is_neural_liveness_required", False)
    )
    onnx_session, load_err = _get_onnx_liveness_session()
    if require_neural and onnx_session is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "LIVENESS_MODEL_UNAVAILABLE",
                "message": load_err or "Neural face anti-spoofing model is unavailable.",
            },
        )

    gray = cv2.cvtColor(crop, cv2.COLOR_RGB2GRAY)
    # 1. Color & chrominance variance (filters monochrome prints / washed overlays)
    ycrcb = cv2.cvtColor(crop, cv2.COLOR_RGB2YCrCb)
    cr_std = float(np.std(ycrcb[:, :, 1]))
    cb_std = float(np.std(ycrcb[:, :, 2]))
    chroma_score = min(1.0, (cr_std + cb_std) / 14.0)

    # 2. Micro-texture Laplacian energy (filters flat cards & heavy re-capture blur)
    lap_var = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    texture_score = min(1.0, lap_var / 90.0) if lap_var >= 8.0 else 0.0

    # 3. Local gradient / illumination diversity
    gray_std = float(np.std(gray))
    contrast_score = min(1.0, gray_std / 28.0)

    # 4. FFT periodic moire / pixel-grid suppression score (high periodic spikes indicate LCD screen)
    f = np.fft.fft2(cv2.resize(gray, (64, 64)))
    fshift = np.fft.fftshift(f)
    mag = np.log1p(np.abs(fshift))
    cy, cx = 32, 32
    mag[cy - 4 : cy + 5, cx - 4 : cx + 5] = 0.0
    mean_mag = float(np.mean(mag)) + 1e-6
    peak_ratio = float(np.max(mag)) / mean_mag
    # Extreme periodic peaks (moire screen grids) push penalty down
    moire_score = 1.0 if peak_ratio < 5.5 else max(0.0, 1.0 - (peak_ratio - 5.5) / 4.0)

    passive_score = round(
        0.30 * chroma_score + 0.30 * texture_score + 0.25 * contrast_score + 0.15 * moire_score,
        4,
    )

    if onnx_session is not None:
        neural_score = _run_onnx_inference(onnx_session, crop)
        combined = round(0.75 * neural_score + 0.25 * passive_score, 4)
        if neural_score < 0.50 or combined < min_score:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "LIVENESS_FAILED",
                    "message": "Anti-spoofing verification failed. Please present your live face directly to the camera.",
                },
            )
        return combined

    if gray_std < 8.0 or lap_var < 8.0 or passive_score < min_score:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "LIVENESS_FAILED",
                "message": "Liveness verification failed. Ensure clear natural lighting without glare or screen replay.",
            },
        )
    return passive_score

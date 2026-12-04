"""Regression checks for camera quality decisions without biometric test data."""

import numpy as np
import pytest
from fastapi import HTTPException

from app.attendance.services.face_service import FaceRecognitionService


def test_background_blur_does_not_reject_sharp_face():
    image = np.full((300, 300, 3), 120, dtype=np.uint8)
    # The old full-frame metric is below 50 although the face metric is above 100.
    pattern = (np.indices((120, 120)).sum(axis=0) % 2 * 3 + 120).astype(np.uint8)
    image[90:210, 90:210] = pattern[:, :, None]
    quality = FaceRecognitionService.check_image_quality(image, (90, 210, 210, 90))
    assert quality["category"] == "good"


def test_sharp_background_does_not_rescue_unusable_face():
    pattern = (np.indices((300, 300)).sum(axis=0) % 2 * 80 + 80).astype(np.uint8)
    image = np.repeat(pattern[:, :, None], 3, axis=2)
    image[90:210, 90:210] = 120
    with pytest.raises(HTTPException) as exc:
        FaceRecognitionService.check_image_quality(image, (90, 210, 210, 90))
    assert exc.value.detail["code"] == "FACE_QUALITY_LOW"


def test_bad_base64_rejected():
    with pytest.raises(HTTPException) as exc:
        FaceRecognitionService.decode_base64_image("AAAA!!")
    assert exc.value.status_code == 400

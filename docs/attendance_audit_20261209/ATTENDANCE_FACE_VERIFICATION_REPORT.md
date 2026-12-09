# OFC360 Attendance Backend — Face Verification Report

- **Biometric Crypto:** `app/attendance/utils/biometric_crypto.py` encrypts face embeddings at rest.
- **Quality & Region:** `tests/attendance/test_face_quality_region.py` (3 unit tests passed).
- **Non-blocking Worker:** `test_a20_non_blocking_face_worker_and_timeout` passed.
- **Liveness / Anti-Spoofing:** `app/attendance/services/liveness_detector.py` present; full spoof dataset benchmarking not executed in this environment.

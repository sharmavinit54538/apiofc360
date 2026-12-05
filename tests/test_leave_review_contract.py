"""Synthetic request validation for the leave review API contract."""

import pytest
from pydantic import ValidationError

from app.schemas.leave import LeaveApprovalRequest


def test_approval_payload():
    request = LeaveApprovalRequest.model_validate({"status": "APPROVED"})
    assert request.model_dump() == {"status": "APPROVED", "rejection_reason": None}


def test_rejection_payload_is_trimmed():
    request = LeaveApprovalRequest.model_validate(
        {"status": "REJECTED", "rejection_reason": "  Valid rejection reason  "}
    )
    assert request.rejection_reason == "Valid rejection reason"


@pytest.mark.parametrize("payload, field", [
    ({"status": "REJECTED"}, "rejection_reason"),
    ({"status": "REJECTED", "rejection_reason": "  "}, "rejection_reason"),
    ({"status": "approved"}, "status"),
])
def test_invalid_review_payload_has_field_error(payload, field):
    with pytest.raises(ValidationError) as error:
        LeaveApprovalRequest.model_validate(payload)
    assert error.value.errors()[0]["loc"] == (field,)

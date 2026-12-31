"""Two copies of one job read the same sheet and both write to the same clinics."""
from pathlib import Path

import pytest

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"


@pytest.mark.parametrize("name", ["pipeline.yml", "replies.yml", "send.yml"])
def test_a_job_that_emails_clinics_never_overlaps_itself(name):
    text = (WORKFLOWS / name).read_text(encoding="utf-8")
    assert "\nconcurrency:\n  group: " in text and "cancel-in-progress: false" in text

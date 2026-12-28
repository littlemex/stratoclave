"""An `image_url` that is not an object is an image that cannot be measured, not
a crash in the survey that sizes the reservation."""
from __future__ import annotations

import pytest

from mvp.reservation_bound import survey_and_hash_openai_chat_payload


@pytest.mark.parametrize("image_url", ["x", 5, ["x"]])
def test_the_survey_takes_any_shape(image_url):
    survey, _, _ = survey_and_hash_openai_chat_payload({"messages": [
        {"role": "user", "content": [{"type": "image_url", "image_url": image_url}]}]})
    assert survey.unmeasurable_images == 1

"""Desktop worker startup uses local resources only."""
from unittest.mock import Mock

import pytest

from app import main
from app.conversation import language_detection
from app.inference.openai_backend import OpenAIResponsesInferenceEngine


def test_preload_reuses_detector_and_prepares_responses_without_client(monkeypatch):
    import openai
    from langid.langid import LanguageIdentifier
    from openai.types.responses import Response

    monkeypatch.delenv("ORSI_RESTRICTED_LOCAL", raising=False)
    monkeypatch.setattr(language_detection, "_identifier", None)
    load = Mock(wraps=LanguageIdentifier.from_modelstring)
    monkeypatch.setattr(LanguageIdentifier, "from_modelstring", load)
    client = Mock(side_effect=AssertionError("Preload cannot create a client"))
    monkeypatch.setattr(openai, "AsyncOpenAI", client)
    monkeypatch.setattr(openai, "OpenAI", client)

    main._preload_worker_dependencies()
    load.assert_called_once()
    # Pydantic returns None when the schema is already complete.
    assert Response.model_rebuild() is None
    assert language_detection.detect_language("Kérlek magyarázd el, hogyan működik ez a rendszer.") == "hu"
    load.assert_called_once()
    client.assert_not_called()


@pytest.mark.parametrize("restricted", [False, True])
def test_preload_failures_are_independent_and_keep_private_details_out_of_logs(monkeypatch, caplog, restricted):
    monkeypatch.setenv("ORSI_RESTRICTED_LOCAL", "1" if restricted else "0")
    detector = Mock(side_effect=ValueError("private detector detail"))
    sdk = Mock(side_effect=ImportError("private SDK detail"))
    monkeypatch.setattr(language_detection, "prepare_language_detector", detector)
    monkeypatch.setattr(OpenAIResponsesInferenceEngine, "prepare_responses", sdk)

    main._preload_worker_dependencies()
    detector.assert_called_once_with()
    assert sdk.call_count == (0 if restricted else 1)
    assert "private" not in caplog.text
    assert "Language detector preload failed" in caplog.text
    assert ("OpenAI Responses preload failed" in caplog.text) == (not restricted)

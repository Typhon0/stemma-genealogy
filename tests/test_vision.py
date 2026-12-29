from __future__ import annotations

import inspect
import json
from pathlib import Path

import pytest

from stemma import vision
from stemma.imaging import enhance_crop
from stemma.vision import VisionResponseError, validate_reading, vision_screen, vision_transcribe
from stemma.vision_budget import VisionBudget, init_budget

PRIVILEGED = {"model", "crop_acte", "budget_file", "phase", "effort"}


def test_public_vision_signatures_have_no_privileged_params() -> None:
    for function in (vision_screen, vision_transcribe):
        assert PRIVILEGED.isdisjoint(inspect.signature(function).parameters)


def test_strict_schema_rejects_partial_json_and_forces_escalation() -> None:
    with pytest.raises(VisionResponseError):
        validate_reading({"text": "partial"}, "transcribe")
    with pytest.raises(VisionResponseError):
        validate_reading({"text": 4, "zones_floues": [], "needs_escalation": False}, "transcribe")
    reading = validate_reading(
        {"text": "literal", "zones_floues": ["signature"], "needs_escalation": False},
        "transcribe",
    )
    assert reading["needs_escalation"] is True


def test_screen_never_escalates_and_preserves_attempt(
    config,
    image_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("STEMMA_VISION_ESCALATION_MODEL", "synthetic-escalation")
    calls = []

    def backend(request):
        calls.append(request)
        return {"doc_type": "act", "zones_floues": [], "needs_escalation": True}

    result = vision_screen(image_file, config=config, backend=backend)
    assert len(calls) == 1
    assert len(result["attempts"]) == 1
    assert result["attempts"][0]["reading"]["doc_type"] == "act"


def test_transcribe_requires_real_crop_or_verified_sidecar(config, image_file: Path) -> None:
    with pytest.raises(vision.VisionError) as missing:
        vision_transcribe(image_file, config=config, backend=lambda request: {})
    assert missing.value.code == "crop_required"
    with pytest.raises(vision.VisionError) as full:
        vision_transcribe(image_file, (0, 0, 240, 160), config=config, backend=lambda request: {})
    assert full.value.code == "crop_required"


def test_transcribe_preserves_first_reading_and_uses_one_carbon_escalation(
    config,
    image_file: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    crop = enhance_crop(image_file, (0, 0, 100, 100), tmp_path / "verified.png", config=config)
    init_budget(config, ceilings={"screen": 0, "transcribe": 1, "carbon": 1}, force=True)
    monkeypatch.setenv("STEMMA_VISION_ESCALATION_MODEL", "synthetic-escalation")
    calls = []

    def backend(request):
        calls.append(request)
        if request.get("escalation"):
            return {"text": "second reading", "zones_floues": [], "needs_escalation": False}
        return {"text": "first reading", "zones_floues": ["signature"], "needs_escalation": False}

    result = vision_transcribe(
        crop["output_path"],
        config=config,
        budget=VisionBudget(config),
        backend=backend,
    )
    assert len(calls) == 2
    assert len(result["attempts"]) == 2
    assert result["attempts"][0]["reading"]["text"] == "first reading"
    assert result["attempts"][0]["reading"]["needs_escalation"] is True
    assert result["attempts"][1]["reading"]["text"] == "second reading"
    assert result["reading"]["text"] == "first reading"
    assert result["readings_diverged"] is True
    status = VisionBudget(config).status()
    assert status["attempts"]["transcribe"] == 1
    assert status["attempts"]["carbon"] == 1


def test_openai_and_agy_backends_are_mockable_without_network(
    config,
    image_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            content = '{"doc_type":"act","zones_floues":[],"needs_escalation":false}'
            return {"choices": [{"message": {"content": content}}]}

    class Client:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def post(self, url, json):
            assert url.endswith("/chat/completions")
            return Response()

    monkeypatch.setattr("httpx.Client", Client)
    raw = vision._dispatch(
        image_file,
        "synthetic prompt",
        backend_name="openai",
        model_name="server-default",
        preprocess="raw_crop",
    )
    assert json.loads(raw)["doc_type"] == "act"

    commands = []

    def fake_run(command, **kwargs):
        commands.append(command)
        attributes = {
            "returncode": 0,
            "stdout": '{"text":"ok","zones_floues":[],"needs_escalation":false}',
            "stderr": "",
        }
        return type("Completed", (), attributes)()

    monkeypatch.setattr(vision.subprocess, "run", fake_run)
    raw = vision._dispatch(
        image_file,
        "synthetic prompt",
        backend_name="agy",
        model_name="unused",
        preprocess="raw_crop",
    )
    assert json.loads(raw)["text"] == "ok"
    command = commands[0]
    assert command[command.index("--effort") + 1] == "low"
    assert "--dangerously-skip-permissions" not in command
    assert "--headless" not in command
    for flag in ("-p", "--output-format", "json", "--json-schema", "--print-timeout", "180s"):
        assert flag in command

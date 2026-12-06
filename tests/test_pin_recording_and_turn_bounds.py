"""Bounds and boundary screens on the recordings and the stored turn that no other test crossed.

Each limit is spelled as a literal beside a separate pin of the constant, so a test that spells
its bound with the constant under test cannot move with it. Each screen is called on the model
directly: the command-level paths re-check some of these later, so only a direct call can tell
which layer refused.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from kit.plan import recording as plan_recording
from kit.plan.recording import PlanRecording, RefineRecording
from kit.session import models as session_models
from kit.session.models import Turn

DEMO = Path(__file__).resolve().parents[1] / "fixtures" / "plan" / "demo"


def _plan() -> dict[str, Any]:
    data: dict[str, Any] = json.loads((DEMO / "plan.json").read_text("utf-8"))
    return data


def _refine() -> dict[str, Any]:
    data: dict[str, Any] = json.loads((DEMO / "refine.json").read_text("utf-8"))
    return data


def _fresh_turn(name: str) -> dict[str, Any]:
    return {"name": name, "stop_reason": "end_turn", "text": "ok"}


# -- the fence nonce on the two recordings ---------------------------------------------------------


@pytest.mark.parametrize("nonce", ["", "short", "a>b" + "x" * 8, "x" * 65, "has space " * 2])
def test_the_plan_recording_refuses_a_nonce_that_cannot_carry_a_fence(nonce: str) -> None:
    PlanRecording.model_validate(_plan())
    data = _plan()
    data["fence_nonce"] = nonce
    with pytest.raises(ValidationError):
        PlanRecording.model_validate(data)


@pytest.mark.parametrize("nonce", ["", "short", "a>b" + "x" * 8, "x" * 65, "has space " * 2])
def test_the_refine_recording_refuses_a_nonce_that_cannot_carry_a_fence(nonce: str) -> None:
    RefineRecording.model_validate(_refine())
    data = _refine()
    data["fence_nonce"] = nonce
    with pytest.raises(ValidationError):
        RefineRecording.model_validate(data)


# -- a recorded turn does not carry the opening ----------------------------------------------------


@pytest.mark.parametrize("field", ["user_message", "system", "fence_nonce"])
@pytest.mark.parametrize("arm", ["prefix", "planned", "direct"])
def test_a_plan_arm_turn_may_not_carry_any_opening_field(arm: str, field: str) -> None:
    data = _plan()
    data[arm][-1][field] = "abcdefgh12345678" if field == "fence_nonce" else "opening"
    with pytest.raises(ValidationError):
        PlanRecording.model_validate(data)


@pytest.mark.parametrize("field", ["user_message", "system", "fence_nonce"])
def test_a_refine_attempt_turn_may_not_carry_any_opening_field(field: str) -> None:
    data = _refine()
    data["attempt"][-1][field] = "abcdefgh12345678" if field == "fence_nonce" else "opening"
    with pytest.raises(ValidationError):
        RefineRecording.model_validate(data)


# -- the turn count of an arm ----------------------------------------------------------------------


def test_an_arm_is_accepted_at_24_turns_and_refused_at_25() -> None:
    def padded(count: int) -> dict[str, Any]:
        data = _plan()
        data["description"] = ""
        template = data["prefix"][0]
        data["prefix"] = [{**template, "name": f"pad-{i}"} for i in range(count)]
        return data

    PlanRecording.model_validate(padded(24))
    with pytest.raises(ValidationError):
        PlanRecording.model_validate(padded(25))
    assert plan_recording._MAX_TURNS == 24


# -- the stored turn's field bounds ----------------------------------------------------------------


def test_turn_text_is_accepted_at_200000_and_refused_at_200001() -> None:
    Turn.model_validate({**_fresh_turn("t"), "text": "t" * 200_000})
    with pytest.raises(ValidationError):
        Turn.model_validate({**_fresh_turn("t"), "text": "t" * 200_001})
    assert session_models._MAX_TEXT_CHARS == 200_000


def test_turn_system_is_accepted_at_100000_and_refused_at_100001() -> None:
    Turn.model_validate({**_fresh_turn("t"), "system": "s" * 100_000})
    with pytest.raises(ValidationError):
        Turn.model_validate({**_fresh_turn("t"), "system": "s" * 100_001})
    assert session_models._MAX_SYSTEM_CHARS == 100_000


def test_a_turn_holds_at_most_32_tool_calls_and_32_results() -> None:
    def uses(count: int) -> list[dict[str, Any]]:
        return [{"id": f"u{i}", "name": "read_file", "input": {}} for i in range(count)]

    def results(count: int) -> list[dict[str, Any]]:
        return [{"tool_use_id": f"u{i}", "content": ""} for i in range(count)]

    base = {**_fresh_turn("t"), "stop_reason": "tool_use"}
    Turn.model_validate({**base, "tool_uses": uses(32)})
    Turn.model_validate({**base, "tool_results": results(32)})
    with pytest.raises(ValidationError):
        Turn.model_validate({**base, "tool_uses": uses(33)})
    with pytest.raises(ValidationError):
        Turn.model_validate({**base, "tool_results": results(33)})
    assert session_models._MAX_TOOLS == 32

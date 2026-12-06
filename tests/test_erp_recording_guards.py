"""The recorded leg of the drift alarm: `Recording.check_against` refuses a recording that drifted.

`kit erp` replays `transcript.json` after `check_against(contract)`. The live leg is skipped in CI
unless `KIT_ERP_LIVE=1`, so this check is what stands between the committed recording and a
frozen contract that has moved. Until these tests, only the committed (conforming) recording was
ever passed to it, so every refusal inside it could be removed with the suite staying green.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import JsonValue

from kit.core.contract import load_contract
from kit.erp.errors import ErpCode, ErpError
from kit.erp.models import CallResult, LiveTool
from kit.erp.transcript import Recording, load_recording

REPO = Path(__file__).resolve().parent.parent
FROZEN = REPO / "contracts" / "p2p-erp.json"


def _refused(recording: Recording) -> None:
    with pytest.raises(ErpError) as caught:
        recording.check_against(load_contract(FROZEN))
    assert caught.value.code is ErpCode.REPLAY_INVALID
    assert caught.value.__cause__ is None


def _with_calls(extra: dict[tuple[str, str], CallResult]) -> Recording:
    base = load_recording()
    calls = dict(base._calls)
    calls.update(extra)
    return replace(base, _calls=calls)


def _error(category: str, retryable: bool) -> CallResult:
    body: dict[str, JsonValue] = {"error_category": category, "is_retryable": retryable}
    return CallResult(is_error=True, structured=body)


def test_the_committed_recording_still_passes() -> None:
    load_recording().check_against(load_contract(FROZEN))


def test_a_recording_that_drops_a_read_tool_is_refused() -> None:
    base = load_recording()
    _refused(replace(base, tools=base.tools[:-1]))


def test_a_recording_that_lists_an_extra_tool_is_refused() -> None:
    base = load_recording()
    extra = LiveTool(name="release_payment", read_only=True, description="stub")
    _refused(replace(base, tools=(*base.tools, extra)))


def test_a_recording_that_lists_a_tool_twice_is_refused() -> None:
    base = load_recording()
    _refused(replace(base, tools=(*base.tools, base.tools[0])))


def test_a_recording_that_calls_a_tool_not_read_only_is_refused() -> None:
    base = load_recording()
    first = base.tools[0]
    flipped = LiveTool(name=first.name, read_only=False, description=first.description)
    _refused(replace(base, tools=(flipped, *base.tools[1:])))


def test_a_recording_from_another_server_is_refused() -> None:
    _refused(replace(load_recording(), server_name="not-p2p-erp"))


def test_a_recorded_call_to_an_unpublished_tool_is_refused() -> None:
    ok = CallResult(is_error=False, structured={"id": "X"})
    _refused(_with_calls({("release_payment", "{}"): ok}))


@pytest.mark.parametrize(
    "bad",
    [
        _error("permission", True),  # the flag disagrees with the category
        _error("transient", False),  # a retryable category recorded as not retryable
        _error("exploded", False),  # a category the contract does not name
        CallResult(is_error=True, structured={"error_category": "permission"}),  # no flag
    ],
)
def test_a_recorded_error_the_frozen_shape_would_refuse_is_refused(bad: CallResult) -> None:
    _refused(_with_calls({("get_invoice", '{"invoice_id":"INV-9999"}'): bad}))


def test_a_recorded_error_in_the_frozen_shape_is_accepted() -> None:
    good = _error("permission", False)
    _with_calls({("get_invoice", '{"invoice_id":"INV-9999"}'): good}).check_against(
        load_contract(FROZEN)
    )


def test_a_live_error_missing_a_field_the_contract_names_is_drift() -> None:
    """The field loop in `match_error_shape` is independent of the two checks after it.

    With today's frozen file the named fields are exactly `error_category` and `is_retryable`,
    which the category and flag checks that follow also require, so the loop looks redundant. It
    is the check that makes a third frozen field mean something; a contract naming `message`
    must refuse a live error without one.
    """
    from kit.erp.contract_check import match_error_shape

    contract = load_contract(FROZEN)
    assert contract.errors.fields == ("error_category", "is_retryable")
    widened = contract.model_copy(
        update={
            "errors": contract.errors.model_copy(
                update={"fields": ("error_category", "is_retryable", "message")}
            )
        }
    )
    with pytest.raises(ErpError) as caught:
        match_error_shape(widened, _error("permission", False))
    assert caught.value.code is ErpCode.CONTRACT_DRIFT
    assert caught.value.detail["part"] == "errors"
    with_message: dict[str, JsonValue] = {
        "error_category": "permission",
        "is_retryable": False,
        "message": "no such tool",
    }
    match_error_shape(widened, CallResult(is_error=True, structured=with_message))

"""FN-09 (20 § Purity contract, step FN3): the contract kit's function
checks. The fake passes them in both modes (CF-02 runs ``check_functions``
and ``plain_check_functions``); with the fake's ``impure`` control on a
function, its results change from call to call and the kit fails, naming
the function; a provider declaring entries other than the bundle's fails
too. The calls the kit makes go to a process never configured (the
driver's ``fresh_channel``)."""

from __future__ import annotations

import pytest

from buldoz_provider.contract_kit import (
    ContractViolation,
    Kit,
    PlainKit,
    check_functions,
    plain_check_functions,
)

MODES = [(check_functions, Kit, True), (plain_check_functions, PlainKit, False)]
IDS = ["extension", "plain"]


def _kit(provider, driver, control, mode):
    check, make, extension = mode
    if not extension:
        control.control("extension", on=False)
    return check, make(provider.channel, driver)


@pytest.mark.parametrize("function", ["concat", "echo", "split"])
@pytest.mark.parametrize("mode", MODES, ids=IDS)
def test_fn09_an_impure_function_fails_the_kit(provider, driver, control, mode, function):
    check, kit = _kit(provider, driver, control, mode)
    check(kit)  # pure: passes
    control.control("functions", impure=[function])
    with pytest.raises(ContractViolation) as exc:
        check(kit)
    assert f"fake::{function}" in str(exc.value) and "not pure" in str(exc.value), str(exc.value)


@pytest.mark.parametrize("mode", MODES, ids=IDS)
def test_fn09_declarations_other_than_the_bundles_fail_the_kit(provider, driver, control, mode):
    check, kit = _kit(provider, driver, control, mode)
    entries = driver.function_entries()
    driver.function_entries = lambda: {k: v for k, v in entries.items() if k != "fake::split"}
    with pytest.raises(ContractViolation) as exc:
        check(kit)
    assert "split" in str(exc.value) and "function_entries" in str(exc.value), str(exc.value)


def test_fn09_a_hash_other_than_the_bundles_fails_the_kit(provider, driver, control):
    control.control("functions", hashes={"fake::echo": "sha256:" + "1" * 64})
    with pytest.raises(ContractViolation) as exc:
        check_functions(Kit(provider.channel, driver))
    assert "fake::echo" in str(exc.value), str(exc.value)

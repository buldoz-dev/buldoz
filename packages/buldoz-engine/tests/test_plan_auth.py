"""Plan file authentication (08 § Apply step 1 ◆): the `.auth` sidecar."""

import pytest

from buldoz_core import digest
from buldoz_engine.crypto import LEGACY_HMAC
from buldoz_engine.planfile import PlanFileError, check_plan_auth, write_plan

ARTIFACT = {"stack": "demo", "store_id": "s" * 26, "actions": []}
KEY = ("dev-0123abcd", b"k" * 32)
HASH = digest(ARTIFACT)


def test_valid_sidecar_authenticates(tmp_path):
    path = write_plan(ARTIFACT, tmp_path, mac_key=KEY)
    check_plan_auth(path, HASH, ARTIFACT["store_id"], KEY)
    with pytest.raises(PlanFileError) as exc:  # bound to the store
        check_plan_auth(path, HASH, "t" * 26, KEY)
    assert exc.value.code == "planfile.auth_invalid"


@pytest.mark.parametrize("mac_key", [None, LEGACY_HMAC, ("none", b"")])
def test_no_sidecar_without_a_private_key(tmp_path, mac_key):
    write_plan(ARTIFACT, tmp_path, mac_key=KEY)  # a leftover sidecar is removed
    path = write_plan(ARTIFACT, tmp_path, mac_key=mac_key)
    assert not path.with_name(path.name + ".auth").exists()
    with pytest.raises(PlanFileError) as exc:
        check_plan_auth(path, HASH, ARTIFACT["store_id"], KEY)
    assert exc.value.code == "planfile.unauthenticated"
    check_plan_auth(path, HASH, ARTIFACT["store_id"], KEY, expect_hash=HASH)


def test_other_key_or_public_key_is_unauthenticated(tmp_path):
    path = write_plan(ARTIFACT, tmp_path, mac_key=KEY)
    for key in (("dev-ffffffff", b"x" * 32), LEGACY_HMAC, None):
        with pytest.raises(PlanFileError) as exc:
            check_plan_auth(path, HASH, ARTIFACT["store_id"], key)
        assert exc.value.code == "planfile.unauthenticated"
        check_plan_auth(path, HASH, ARTIFACT["store_id"], key, expect_hash=HASH)


def test_forged_mac_is_refused_even_with_expect_hash(tmp_path):
    path = write_plan(ARTIFACT, tmp_path, mac_key=KEY)
    auth = path.with_name(path.name + ".auth")
    auth.write_text(auth.read_text().replace('"mac":"', '"mac":"0'))
    with pytest.raises(PlanFileError) as exc:
        check_plan_auth(path, HASH, ARTIFACT["store_id"], KEY, expect_hash=HASH)
    assert exc.value.code == "planfile.auth_invalid"

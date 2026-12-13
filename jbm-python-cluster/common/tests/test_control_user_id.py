import pytest

from jbm_cluster_py.common.cluster_control_admission import valid_control_user_id


@pytest.mark.parametrize("value", [0, "0", 7, "1890000000000000001"])
def test_control_user_id(value):
    assert valid_control_user_id(value)


@pytest.mark.parametrize("value", [None, "", False, True, -1, 0.0, "00", " 0", "1a", [], {}])
def test_reject_invalid_user_id(value):
    assert not valid_control_user_id(value)

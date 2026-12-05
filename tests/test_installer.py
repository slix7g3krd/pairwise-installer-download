import pytest
import desktop.installer as mod

CASES = [
    ("ins_resume", (1,)),
    ("ins_hash_check", (1,)),
    ("ins_temp_cleanup", (1,)),
    ("ins_version_name", (1,)),
    ("ins_path_read", (1,)),
    ("ins_retry", (1,)),
    ("load_installer", (1,)),
    ("build_installer", (1,)),
    ("render_installer", (1,)),
    ("validate_installer", (1,)),
    ("metrics_installer", (1,)),
    ("audit_installer", (1,)),
    ("fallback_installer", (1,)),
    ("determinism_installer", (1,)),
    ("replay_installer", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None

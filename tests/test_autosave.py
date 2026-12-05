import pytest
import desktop.autosave as mod

CASES = [
    ("asv_diff_merge", (1,)),
    ("asv_version_compare", (1,)),
    ("asv_external_watch", (1,)),
    ("asv_failure_notice", (1,)),
    ("asv_journal_append", (1,)),
    ("asv_restore_timeline", (1,)),
    ("load_autosave", (1,)),
    ("build_autosave", (1,)),
    ("render_autosave", (1,)),
    ("validate_autosave", (1,)),
    ("metrics_autosave", (1,)),
    ("audit_autosave", (1,)),
    ("fallback_autosave", (1,)),
    ("determinism_autosave", (1,)),
    ("replay_autosave", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None

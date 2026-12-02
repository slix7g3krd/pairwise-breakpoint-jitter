import pytest
import desktop.breakpoints as mod

CASES = [
    ("brk_content_width", (1,)),
    ("brk_scaled_measure", (1,)),
    ("brk_frame_throttle", (1,)),
    ("brk_anim_converge", (1,)),
    ("brk_restore_recalc", (1,)),
    ("brk_hysteresis", (1,)),
    ("load_breakpoints", (1,)),
    ("build_breakpoints", (1,)),
    ("render_breakpoints", (1,)),
    ("validate_breakpoints", (1,)),
    ("metrics_breakpoints", (1,)),
    ("audit_breakpoints", (1,)),
    ("fallback_breakpoints", (1,)),
    ("determinism_breakpoints", (1,)),
    ("replay_breakpoints", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None

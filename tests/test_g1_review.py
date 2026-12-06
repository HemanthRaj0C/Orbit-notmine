"""Review fixes for G1: the strict validator must still accept configs main accepted."""
from core.config import DEFAULTS, validate
import copy


def _cfg(**sections):
    cfg = copy.deepcopy(DEFAULTS)
    for k, v in sections.items():
        cfg[k] = v
    return cfg


def _errors(cfg):
    return [p for p in validate(cfg) if p.level == "error"]


def test_empty_section_is_a_warning_and_uses_defaults():
    cfg = _cfg(policy=None)
    probs = validate(cfg)
    assert not [p for p in probs if p.level == "error"]
    assert any(p.path == "policy" and p.level == "warning" for p in probs)
    assert cfg["policy"]["throttle_votes"] == DEFAULTS["policy"]["throttle_votes"]


def test_quoted_and_integer_valued_float_numbers_are_accepted():
    cfg = copy.deepcopy(DEFAULTS)
    cfg["enforcer"]["cpu_throttle_weight"] = "50"
    cfg["policy"]["confidence_threshold"] = "0.9"
    cfg["collector"]["poll_interval_active"] = 7.0
    assert _errors(cfg) == []
    assert cfg["enforcer"]["cpu_throttle_weight"] == 50
    assert cfg["policy"]["confidence_threshold"] == 0.9
    assert cfg["collector"]["poll_interval_active"] == 7


def test_non_integer_float_on_int_key_and_garbage_still_rejected():
    cfg = copy.deepcopy(DEFAULTS)
    cfg["collector"]["poll_interval_active"] = 7.5
    cfg["enforcer"]["io_throttle_weight"] = "lots"
    paths = {p.path for p in _errors(cfg)}
    assert {"collector.poll_interval_active", "enforcer.io_throttle_weight"} <= paths


def test_log_level_warn_alias():
    cfg = copy.deepcopy(DEFAULTS)
    cfg["logging"]["level"] = "warn"
    assert _errors(cfg) == []
    assert cfg["logging"]["level"] == "WARNING"

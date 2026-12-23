"""Unit tests for the systematics configuration."""

from types import SimpleNamespace

import pytest

from xyh.config.systematics import (
    Normalization,
    NtupleShift,
    SystematicsConfig,
    get_systematics,
    resolve_template,
)


class _Aux:
    def __init__(self, **values):
        self._values = values

    def __getattr__(self, name):
        try:
            return self._values[name]
        except KeyError as e:
            raise AttributeError(name) from e

    def __call__(self, name, default=None):
        return self._values.get(name, default)


def _campaign(name="2024_nano_v15", year=2024, postfix=None):
    return SimpleNamespace(name=name, x=_Aux(year=year, postfix=postfix))


def _channel(name="mt"):
    return SimpleNamespace(name=name)


def test_resolve_template_replaces_year_and_postfix():
    campaign = _campaign(year=2022, postfix="EE")
    assert resolve_template("a_{year}{postfix}", campaign) == "a_2022EE"


def test_resolve_template_missing_postfix_is_empty():
    assert resolve_template("a_{year}{postfix}", _campaign()) == "a_2024"


@pytest.mark.parametrize("name", ["a__b", "a-b", ""])
def test_ntuple_shift_invalid_name_raises(name):
    with pytest.raises(ValueError):
        NtupleShift(name=name, shift="s")


def test_ntuple_shift_shift_with_double_underscore_raises():
    with pytest.raises(ValueError, match="__"):
        NtupleShift(name="n", shift="a__b")


def test_normalization_invalid_name_raises():
    with pytest.raises(ValueError):
        Normalization(name="a-b", value=1.0)


def test_ntuple_shift_resolve_keeps_selection_fields():
    shift = NtupleShift(
        name="n_{year}", shift="s_{year}", processes=("dy",), channels=("mt",)
    )
    resolved = shift.resolve(_campaign())
    assert (resolved.name, resolved.shift) == ("n_2024", "s_2024")
    assert resolved.processes == ("dy",)
    assert resolved.channels == ("mt",)


class TestSystematicsConfig:
    def test_from_cfg_none_is_disabled(self):
        assert not SystematicsConfig.from_cfg(None).enabled

    def test_from_cfg_reads_all_keys(self):
        cfg = SystematicsConfig.from_cfg(
            {
                "enabled": True,
                "include": ["a*"],
                "exclude": ["ab"],
                "variables": ["m"],
            }
        )
        assert cfg == SystematicsConfig(True, ("a*",), ("ab",), ("m",))

    def test_selects_applies_include_and_exclude(self):
        cfg = SystematicsConfig(include=("CMS_*",), exclude=("CMS_x*",))
        assert cfg.selects("CMS_a")
        assert not cfg.selects("CMS_xa")
        assert not cfg.selects("other")


class TestGetSystematics:
    def test_names_are_resolved_for_campaign(self):
        systematics = get_systematics(_campaign(), _channel())
        names = {s.name for s in systematics}
        assert "CMS_pileup_2024" in names
        assert not any("{" in n for n in names)

    def test_names_are_unique_and_valid(self):
        names = [s.name for s in get_systematics(_campaign(), _channel())]
        assert len(names) == len(set(names))
        assert all("__" not in n and "-" not in n for n in names)

    def test_channel_specific_shifts_are_selected(self):
        mt = {s.name for s in get_systematics(_campaign(), _channel("mt"))}
        mm = {s.name for s in get_systematics(_campaign(), _channel("mm"))}
        tau = "CMS_eff_t_DeepTau2018v2p5_VSjet_dm_DM0_pt20to40_2024"
        assert tau in mt and tau not in mm

    def test_lepton_shifts_apply_to_all_channels(self):
        for channel in ("ee", "mm", "em", "et", "mt", "tt"):
            names = {
                s.name for s in get_systematics(_campaign(), _channel(channel))
            }
            assert {
                "CMS_eff_m_id_2024",
                "CMS_eff_e_id_2024",
                "CMS_scale_e_2024",
                "CMS_trig_t_ditau_Medium_eff_2024",
            } <= names

    def test_lumi_values_are_placeholders(self):
        norms = [
            s
            for s in get_systematics(_campaign(), _channel())
            if isinstance(s, Normalization)
        ]
        assert norms and all(n.value is None for n in norms)


def test_theory_shifts_carry_their_weights():
    weights = {
        s.name: s.weight
        for s in get_systematics(_campaign(), _channel("mt"))
        if isinstance(s, NtupleShift)
    }
    assert weights["pdf"] == "pdf_weight"
    assert weights["alpha_s"] == "alphas_weight"
    assert weights["QCDscale_ren"] == "lhe_scale_weight"
    assert weights["ps_fsr"] == "ps_weight"
    assert weights["CMS_pileup_2024"] is None

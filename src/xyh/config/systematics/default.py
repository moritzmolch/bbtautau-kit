from itertools import product

from xyh.config.systematics.base import (
    Normalization,
    NtupleShift,
    resolve_template,
)

# Channels with a hadronic tau
_TAU_CHANNELS = ("et", "mt", "tt")

# Tau decay modes and kinematic regions of the DeepTau2018v2p5 corrections
_DECAY_MODES = ("DM0", "DM1", "DM10", "DM11")
_TAU_PT_BINS = ("pt20to40", "pt40to60", "pt60toInf")
_ELECTRON_REGIONS = ("barrel", "endcap")
_MUON_WHEELS = tuple(f"wheel{i}" for i in range(1, 6))


def _shifts(stems: list[str], **kwargs) -> list[NtupleShift]:
    """Create shifts whose name equals the branch suffix."""

    return [NtupleShift(name=s, shift=s, **kwargs) for s in stems]


def _jet_shifts() -> list[NtupleShift]:
    # Jet energy scale sources that are correlated between the years, the
    # ones with year postfix are uncorrelated
    correlated = ["Absolute", "BBEC1", "EC2", "FlavorQCD", "HF", "RelativeBal"]
    uncorrelated = ["Absolute", "BBEC1", "EC2", "HF", "RelativeSample"]
    stems = [f"CMS_scale_j_{s}" for s in correlated]
    stems += [f"CMS_scale_j_{s}_{{year}}" for s in uncorrelated]
    stems += ["CMS_res_j_{year}"]
    return _shifts(stems)


def _met_shifts() -> list[NtupleShift]:
    return _shifts(
        [
            "CMS_res_met_RecoilCalibration_{year}",
            "CMS_scale_met_RecoilCalibration_{year}",
            "CMS_scale_met_unclustered_energy_{year}",
        ]
    )


def _tau_shifts() -> list[NtupleShift]:
    # Tau energy scale for genuine taus, electrons and muons faking taus
    scale = [
        f"CMS_scale_t_DeepTau2018v2p5_{dm}_{pt}_genTau_{{year}}"
        for dm, pt in product(_DECAY_MODES, _TAU_PT_BINS)
    ]
    scale += [
        f"CMS_scale_t_DeepTau2018v2p5_{dm}_genElectron_{region}_{{year}}"
        for dm, region in product(_DECAY_MODES, _ELECTRON_REGIONS)
    ]
    scale += [
        f"CMS_scale_t_DeepTau2018v2p5_genMuon_{w}_{{year}}"
        for w in _MUON_WHEELS
    ]

    # Tau identification efficiency against jets and fake rates against
    # electrons and muons
    ident = [
        f"CMS_eff_t_DeepTau2018v2p5_VSjet_dm_{dm}_{pt}_{{year}}"
        for dm, pt in product(_DECAY_MODES, _TAU_PT_BINS)
    ]
    ident += [
        f"CMS_fake_t_DeepTau2018v2p5_VSe_{dm}_{region}_{{year}}"
        for dm, region in product(_DECAY_MODES, _ELECTRON_REGIONS)
    ]
    ident += [
        f"CMS_fake_t_DeepTau2018v2p5_VSmu_{w}_{{year}}" for w in _MUON_WHEELS
    ]
    return _shifts(scale + ident, channels=_TAU_CHANNELS)


def _lepton_shifts() -> list[NtupleShift]:
    # The shifts are not restricted to channels: the ntuples of a channel only
    # contain the shifts that apply to it (checked on the 2024 DY files of all
    # channels), and shifts that are missing in the files or do not change a
    # context are skipped. Lepton energy scale and resolution shifts exist in
    # all channels, since they enter the extra lepton vetoes.
    muon = _shifts(
        [
            "CMS_eff_m_id_{year}",
            "CMS_eff_m_iso_{year}",
            "CMS_eff_m_trigger_{year}",
            "CMS_res_m_stat_{year}",
            "CMS_res_m_syst",
            "CMS_scale_m_stat_{year}",
            "CMS_scale_m_syst",
        ],
    )
    electron = _shifts(
        [
            "CMS_eff_e_id_{year}",
            "CMS_eff_e_reco_{year}",
            "CMS_eff_e_trigger_{year}",
            "CMS_res_e_{year}",
            "CMS_scale_e_{year}",
        ],
    )

    # Tau legs of the cross triggers and the ditau trigger
    trigger = _shifts(
        [
            "CMS_trig_t_etau_Medium_eff_{year}",
            "CMS_trig_t_mutau_Medium_eff_{year}",
            "CMS_trig_t_ditau_Medium_eff_{year}",
        ],
    )
    return muon + electron + trigger


def _weight_shifts() -> list[NtupleShift]:
    return _shifts(
        [
            "CMS_pileup_{year}",
            "CMS_btag_fixedWP_bc_correlated",
            "CMS_btag_fixedWP_bc_uncorrelated_{year}",
            "CMS_btag_fixedWP_lf_correlated",
            "CMS_btag_fixedWP_lf_uncorrelated_{year}",
        ]
    )


def _theory_shifts() -> list[NtupleShift]:
    # The theory weights are one in the nominal case and not part of the
    # nominal weights, so the shifts add them. The shifted weights are not
    # normalized to the inclusive cross section, since the ntuples do not
    # contain the sums of the shifted weights before the selection.
    # TODO Normalize to acceptance and shape effects once these sums exist
    weights = {
        "pdf": "pdf_weight",
        "alpha_s": "alphas_weight",
        "QCDscale_fac": "lhe_scale_weight",
        "QCDscale_ren": "lhe_scale_weight",
        "ps_isr": "ps_weight",
        "ps_fsr": "ps_weight",
    }
    return [
        NtupleShift(name=name, shift=name, weight=weight)
        for name, weight in weights.items()
    ]


def _normalizations() -> list[Normalization]:
    # TODO Fill in the luminosity uncertainties. The values are not known
    # here, so they are placeholders that the fit stage must not use.
    return [
        Normalization(name="lumi_13p6TeV_correlated", value=None),
        Normalization(name="lumi_13p6TeV_{year}", value=None),
    ]


def get_systematics(
    campaign_inst,
    channel_inst,
) -> list[NtupleShift | Normalization]:
    """
    Get the default systematics of a campaign and channel.

    The shifts are the ones found in the 2024 ntuples with systematics.
    Stems without year are correlated between the years. Templates are
    resolved for the campaign. Shifts that are not available in the files of a
    dataset are ignored with a warning when the specs are created.

    Parameters
    ----------
    campaign_inst : order.Campaign
        The campaign.

    channel_inst : order.Channel
        The channel.

    Returns
    -------
    list[NtupleShift | Normalization]
        The systematics that apply to the campaign and channel, with
        resolved names.
    """

    shifts = (
        _jet_shifts()
        + _met_shifts()
        + _tau_shifts()
        + _lepton_shifts()
        + _weight_shifts()
        + _theory_shifts()
    )

    # Resolve the templates and select the shifts of this campaign and channel
    resolved: list[NtupleShift | Normalization] = [
        s.resolve(campaign_inst)
        for s in shifts
        if (s.campaigns is None or campaign_inst.name in s.campaigns)
        and (s.channels is None or channel_inst.name in s.channels)
    ]
    for norm in _normalizations():
        resolved.append(
            Normalization(
                name=resolve_template(norm.name, campaign_inst),
                value=norm.value,
                processes=norm.processes,
                channels=norm.channels,
                campaigns=norm.campaigns,
            )
        )
    return resolved

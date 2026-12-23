"""
Channels of the analysis.
"""

from order import Channel

from xyh.config.channels._categories_base import (
    add_base_category,
    add_ff_presel_category,
)
from xyh.config.channels._categories_clf import (
    add_clf_categories,
    add_clf_high_score_categories,
)
from xyh.config.channels._categories_jets import add_jet_categories

# Channel for electron+hadronic tau final state
ch_et = Channel(
    name="et",
    id="+",
    label=r"$\text{e}\tau_{\text{h}}$",
    aux={
        "tau": {
            "id_vs_jet_wp": "Medium",
            "antiid_vs_jet_wp": "VVVLoose",
            "id_vs_e_wp": "Tight",
            "id_vs_mu_wp": "VLoose",
        },
    },
)


# Channel for muon+hadronic tau final state
ch_mt = Channel(
    name="mt",
    id="+",
    label=r"$\mu\tau_{\text{h}}$",
    aux={
        "tau": {
            "id_vs_jet_wp": "Medium",
            "antiid_vs_jet_wp": "VVVLoose",
            "id_vs_e_wp": "VVLoose",
            "id_vs_mu_wp": "Tight",
        },
    },
)


# Channel for hadronic tau+hadronic tau final state
ch_tt = Channel(
    name="tt",
    id="+",
    label=r"$\tau_{\text{h}}\tau_{\text{h}}$",
    aux={
        "tau": {
            "id_vs_jet_wp": "Medium",
            "antiid_vs_jet_wp": "VVVLoose",
            "id_vs_e_wp": "VVLoose",
            "id_vs_mu_wp": "VLoose",
        },
    },
)


# Channel for electron+muon final state (control channel for tt)
ch_em = Channel(
    name="em",
    id="+",
    label=r"$\text{e}\mu$",
)


# Channel for electron+electron final state (control channel for Z production)
ch_ee = Channel(
    name="ee",
    id="+",
    label=r"$\text{e}\text{e}$",
)


# Channel for electron+muon final state (control channel for Z production)
ch_mm = Channel(
    name="mm",
    id="+",
    label=r"$\mu\mu$",
)


for channel_inst in [ch_et, ch_mt, ch_tt, ch_em, ch_ee, ch_mm]:
    # Add base category to each channel
    add_base_category(channel_inst)

    # Add the loose fake factor preselection category to each channel
    add_ff_presel_category(channel_inst)

    # Add jet-splitted categories to each channel
    add_jet_categories(channel_inst)

    # Add classifier categories to each channel
    add_clf_categories(channel_inst)

    # Add fixed high classifier score categories (channels with NN friends)
    if channel_inst.name in ("et", "mt", "tt"):
        add_clf_high_score_categories(channel_inst)

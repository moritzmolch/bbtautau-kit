from functools import partial

from order import Category, Channel, Process

from xyh.config.profiles import get_profile

# Classifier output classes as (name, label), in the order of the class index
CLF_OUTPUT_CLASSES = [
    ("xyh", r"$\text{X} \to \text{H}\text{Y}$"),
    ("t_tt", r"$\text{t}+\text{t}\bar{\text{t}}$"),
    ("z2tau", r"$\text{Z}(\tau\tau)$"),
    ("jetfakes", r"$\text{j} \to \tau_{\text{h}}$"),
]

# Fixed (profile-independent) selections on the classifier output as
# (output class, m_x, m_y, y decay mode, h decay mode, min. max. score,
# min. number of medium b-tagged jets or None)
CLF_HIGH_SCORE_SELECTIONS = [
    ("jetfakes", 1000, 150, "y2b", "h2tau", 0.8, None),
    ("t_tt", 1000, 150, "y2b", "h2tau", 0.8, None),
    ("jetfakes", 1000, 150, "y2b", "h2tau", 0.8, 2),
    ("t_tt", 1000, 150, "y2b", "h2tau", 0.6, 2),
]


def _skip_signal_process(category_inst: Category, process_inst: Process):
    """
    Skip signal processes which do not match the hypothesis of the category.
    """
    return process_inst.has_tag("signal") and not (
        process_inst.x.y_decay_mode == category_inst.x.y_decay_mode
        and process_inst.x.h_decay_mode == category_inst.x.h_decay_mode
        and process_inst.x.m_x == category_inst.x.m_x
        and process_inst.x.m_y == category_inst.x.m_y
    )


def add_clf_categories(channel_inst: Channel):
    # Classification category, containing events after categorization/classification
    for (y_decay_mode, h_decay_mode), (
        m_x,
        m_y,
    ) in get_profile().iterate_signal_parameters():
        for i, (name, label) in enumerate(CLF_OUTPUT_CLASSES):
            # Create the classifier category
            category_inst = channel_inst.add_category(
                name=f"{channel_inst.name}_clf_{name}_xyh_{y_decay_mode}_{h_decay_mode}_mx{m_x}_my{m_y}",
                id="+",
                label=f"{channel_inst.label} channel, {label} class",
                label_short=f"{channel_inst.label}, {label}",
                tags={"clf"} | ({"blinded"} if name == "xyh" else set()),
            )

            # Add process filter and metadata
            category_inst.aux = {
                "skip_process_inst": partial(
                    _skip_signal_process, category_inst
                ),
                "output_class": name,
                "output_class_index": i,
                "m_x": m_x,
                "m_y": m_y,
                "y_decay_mode": y_decay_mode,
                "h_decay_mode": h_decay_mode,
            }


def add_clf_high_score_categories(channel_inst: Channel):
    """
    Add categories selecting a classifier output class with a high score.

    The categories are independent of the profile and are defined by
    `CLF_HIGH_SCORE_SELECTIONS`. Events are selected if they are assigned to
    the output class and the maximum score exceeds the given threshold.

    Parameters
    ----------
    channel_inst : Channel
        Channel to which the categories are added.
    """

    # Look up the class labels and indices by name
    class_labels = dict(CLF_OUTPUT_CLASSES)
    class_indices = {name: i for i, (name, _) in enumerate(CLF_OUTPUT_CLASSES)}

    for (
        name,
        m_x,
        m_y,
        y_decay_mode,
        h_decay_mode,
        min_max_score,
        min_n_bjets,
    ) in CLF_HIGH_SCORE_SELECTIONS:
        # Fail explicitly on unknown output classes
        if name not in class_indices:
            raise ValueError(
                f"Unknown classifier output class '{name}', "
                f"expected one of {list(class_indices)}"
            )
        label = class_labels[name]

        # Suffix and labels for the optional b-tag requirement
        nb_suffix = "" if min_n_bjets is None else f"_nb{min_n_bjets}"
        nb_label = (
            "" if min_n_bjets is None else f", $n_{{b}} \\geq {min_n_bjets}$"
        )

        # Create the high score classifier category
        category_inst = channel_inst.add_category(
            name=(
                f"{channel_inst.name}_clfhs_{name}_xyh_"
                f"{y_decay_mode}_{h_decay_mode}_mx{m_x}_my{m_y}{nb_suffix}"
            ),
            id="+",
            label=(
                f"{channel_inst.label} channel, {label} class, "
                f"max. score > {min_max_score}{nb_label}"
            ),
            label_short=(
                f"{channel_inst.label}, {label}, score > {min_max_score}"
                f"{nb_label}"
            ),
            tags={"clf", "clf_high_score"}
            | ({"blinded"} if name == "xyh" else set()),
        )

        # Add process filter and metadata
        category_inst.aux = {
            "skip_process_inst": partial(_skip_signal_process, category_inst),
            "output_class": name,
            "output_class_index": class_indices[name],
            "m_x": m_x,
            "m_y": m_y,
            "y_decay_mode": y_decay_mode,
            "h_decay_mode": h_decay_mode,
            "min_max_score": min_max_score,
        }
        if min_n_bjets is not None:
            category_inst.aux["min_n_bjets"] = min_n_bjets

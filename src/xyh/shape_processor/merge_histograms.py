from pathlib import Path

from omegaconf import DictConfig

from xyh.config.systematics import SystematicsConfig
from xyh.core.cli import hydra_cli
from xyh.core.histograms.merging import merge_histograms


@hydra_cli("merge_histograms")
def main(cfg: DictConfig):
    # Run graph processing and production of output files
    merge_histograms(
        inventory_factory_fn_path=cfg["inventory"]["factory_fn"],
        inventory_factory_kwargs=cfg["inventory"]["factory_fn_kwargs"],
        campaigns=cfg["inventory"]["campaigns"],
        channels=cfg["inventory"]["channels"],
        categories=cfg["inventory"]["categories"],
        variables=cfg["inventory"]["variables"],
        histograms_dir=Path(cfg["histograms_dir"]),
        output_file=Path(cfg["merged_histograms_file"]),
        systematics_cfg=SystematicsConfig.from_cfg(cfg.get("systematics")),
        systematics_fn_path=cfg["inventory"].get("systematics_fn"),
    )


if __name__ == "__main__":
    main()

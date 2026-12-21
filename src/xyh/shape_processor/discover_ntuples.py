import logging
from pathlib import Path

from omegaconf import DictConfig

from xyh.config.systematics import SystematicsConfig
from xyh.core.cli import hydra_cli
from xyh.core.specs.ntuple_index import discover_ntuples

logger = logging.getLogger(__name__)


@hydra_cli("discover_ntuples")
def main(cfg: DictConfig):
    # Set the logging level
    logging.basicConfig(level=cfg["log_level"])

    # Discover the ntuple files and, with systematics, the shifted columns
    # and store them in the index of the ntuple tag
    systematics_cfg = SystematicsConfig.from_cfg(cfg.get("systematics"))
    discovery = discover_ntuples(
        inventory_factory_fn_path=cfg["inventory"]["factory_fn"],
        inventory_factory_kwargs=cfg["inventory"]["factory_fn_kwargs"],
        campaigns=cfg["inventory"]["campaigns"],
        channels=cfg["inventory"]["channels"],
        xrootd_server=cfg["ntuples"]["xrootd_server"],
        ntuple_base_dir=Path(cfg["ntuples"]["base_dir"]),
        ntuple_tag=cfg["tags"]["ntuple_tag"],
        ntuple_friends=cfg["ntuples"]["friends"],
        index_dir=Path(cfg["ntuple_index_dir"]),
        query_shifts=systematics_cfg.enabled,
        refresh=bool(cfg["ntuples"].get("refresh_index", False)),
        num_workers=cfg["graph_processing"]["num_workers"],
    )
    logger.info(
        f"Discovered the ntuples of {len(discovery.dataset_specs)} datasets"
    )


if __name__ == "__main__":
    main()

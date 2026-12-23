import gzip
import json

import pytest

from xyh.core.specs import inputs


@pytest.fixture
def specs_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(inputs, "ROOT_DIR", tmp_path)
    path = tmp_path / "data" / "output" / "tag" / "specs"
    path.mkdir(parents=True)
    return path


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt") as f:
        json.dump(data, f)


class TestLoadSpecs:
    def test_channel_file_of_campaign_and_channel_is_read(self, specs_dir):
        _write(specs_dir / "graphs" / "c__mm.json.gz", {"nodes": ["mm"]})
        _write(specs_dir / "graphs" / "c__tt.json.gz", {"nodes": ["tt"]})
        assert inputs.load_specs("tag", "graphs", "c", "tt") == {
            "nodes": ["tt"]
        }

    def test_filters_and_weights_channel_file_is_a_list(self, specs_dir):
        _write(specs_dir / "filters_and_weights" / "c__mm.json.gz", [{"a": 1}])
        assert inputs.load_specs("tag", "filters_and_weights", "c", "mm") == [
            {"a": 1}
        ]

    def test_single_file_of_earlier_productions_is_the_fallback(
        self, specs_dir
    ):
        _write(specs_dir / "graphs.json.gz", {"nodes": ["all"]})
        assert inputs.load_specs("tag", "graphs", "c", "mm") == {
            "nodes": ["all"]
        }

    def test_channel_file_takes_precedence_over_the_single_file(
        self, specs_dir
    ):
        _write(specs_dir / "graphs.json.gz", {"nodes": ["all"]})
        _write(specs_dir / "graphs" / "c__mm.json.gz", {"nodes": ["mm"]})
        assert inputs.load_specs("tag", "graphs", "c", "mm") == {
            "nodes": ["mm"]
        }

    def test_other_channel_does_not_fall_back_to_a_missing_channel_file(
        self, specs_dir
    ):
        _write(specs_dir / "graphs" / "c__mm.json.gz", {"nodes": ["mm"]})
        with pytest.raises(ValueError, match="does not exist"):
            inputs.load_specs("tag", "graphs", "c", "tt")

    def test_missing_files_raise_an_error_naming_both_paths(self, specs_dir):
        with pytest.raises(ValueError, match="c__mm.json.gz.*graphs.json.gz"):
            inputs.load_specs("tag", "graphs", "c", "mm")

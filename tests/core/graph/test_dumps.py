import gzip
import json
from pathlib import Path

from xyh.core.graph import dumps
from xyh.core.graph.fragments import write_fragment, write_fragment_text
from xyh.core.graph.job import GraphJob, JobResult
from xyh.core.specs.specs import Dataset


def _load(path):
    with gzip.open(path, "rt") as f:
        return json.load(f)


def _job(index, channel="ch", campaign="c"):
    dataset = Dataset(
        campaign=campaign,
        channel=channel,
        dataset=f"d{index}",
        files={"main": ["a"]},
    )
    return GraphJob(
        index=index,
        dataset_spec=dataset,
        shift_columns=None,
        write_specs=True,
        cost=1,
    )


def _result(tmp_path, job):
    name = f"{job.index}"
    nodes = [{"id": f"n{job.index}"}]
    edges = [{"source": f"n{job.index}", "target": f"m{job.index}"}]
    return JobResult(
        index=job.index,
        nodes_fragment=str(write_fragment(tmp_path / f"n{name}.gz", nodes)),
        edges_fragment=str(write_fragment(tmp_path / f"e{name}.gz", edges)),
        specs_fragment=str(
            write_fragment(tmp_path / f"s{name}.gz", [{"spec": job.index}])
        ),
    )


def _dumper(jobs, tmp_path):
    return dumps.ChannelDumper(jobs, tmp_path / "graphs", tmp_path / "specs")


def test_channel_file_name_joins_campaign_and_channel():
    assert dumps.channel_file_name("2024", "mm") == "2024__mm.json.gz"


class TestChannelDumper:
    def test_channel_is_joined_when_its_last_job_is_added(self, tmp_path):
        jobs = [_job(0), _job(1)]
        dumper = _dumper(jobs, tmp_path)
        dumper.add(jobs[0], _result(tmp_path, jobs[0]))
        assert not (tmp_path / "graphs" / "c__ch.json.gz").exists()
        dumper.add(jobs[1], _result(tmp_path, jobs[1]))
        assert (tmp_path / "graphs" / "c__ch.json.gz").exists()
        assert (tmp_path / "specs" / "c__ch.json.gz").exists()
        assert dumper.incomplete == []

    def test_fragments_are_joined_in_job_order(self, tmp_path):
        jobs = [_job(0), _job(1), _job(2)]
        dumper = _dumper(jobs, tmp_path)
        for job in (jobs[2], jobs[0], jobs[1]):
            dumper.add(job, _result(tmp_path, job))
        graph = _load(tmp_path / "graphs" / "c__ch.json.gz")
        assert [n["id"] for n in graph["nodes"]] == ["n0", "n1", "n2"]
        assert [e["source"] for e in graph["edges"]] == ["n0", "n1", "n2"]
        specs = _load(tmp_path / "specs" / "c__ch.json.gz")
        assert specs == [{"spec": 0}, {"spec": 1}, {"spec": 2}]

    def test_each_campaign_and_channel_gets_its_own_files(self, tmp_path):
        jobs = [_job(0, "mm"), _job(1, "tt")]
        dumper = _dumper(jobs, tmp_path)
        dumper.add(jobs[0], _result(tmp_path, jobs[0]))
        assert (tmp_path / "graphs" / "c__mm.json.gz").exists()
        assert not (tmp_path / "graphs" / "c__tt.json.gz").exists()
        assert dumper.incomplete == [("c", "tt")]
        dumper.add(jobs[1], _result(tmp_path, jobs[1]))
        assert _load(tmp_path / "graphs" / "c__tt.json.gz")["nodes"] == [
            {"id": "n1"}
        ]

    def test_jobs_without_fragments_give_empty_dumps(self, tmp_path):
        (job,) = [_job(0)]
        dumper = _dumper([job], tmp_path)
        dumper.add(job, JobResult(index=0))
        assert _load(tmp_path / "graphs" / "c__ch.json.gz")["nodes"] == []
        assert _load(tmp_path / "specs" / "c__ch.json.gz") == []

    def test_rerun_replaces_the_old_files(self, tmp_path):
        old = tmp_path / "graphs" / "c__ch.json.gz"
        old.parent.mkdir()
        old.write_bytes(b"old")
        job = _job(0)
        _dumper([job], tmp_path).add(job, _result(tmp_path, job))
        assert _load(old)["nodes"] == [{"id": "n0"}]


class TestJoinHistogramKeys:
    def test_files_are_sorted_by_name_across_jobs(self, tmp_path):
        def result(index, entries):
            return JobResult(
                index=index,
                keys_fragments=[
                    (
                        name,
                        str(
                            write_fragment_text(
                                tmp_path / f"{name}.gz",
                                f"{json.dumps(name)}: {json.dumps(keys)}",
                            )
                        ),
                    )
                    for name, keys in entries
                ],
            )

        results = [
            result(0, [("h_b.root", ["k2", "k3"])]),
            result(1, [("h_a.root", ["k1"])]),
            JobResult(index=2),
        ]
        out = tmp_path / "histogram_keys.json.gz"
        dumps.join_histogram_keys(out, results)
        loaded = _load(out)
        assert loaded == {"h_a.root": ["k1"], "h_b.root": ["k2", "k3"]}
        assert list(loaded) == ["h_a.root", "h_b.root"]

    def test_no_results_give_an_empty_object(self, tmp_path):
        out = Path(tmp_path / "keys.json.gz")
        dumps.join_histogram_keys(out, [])
        assert _load(out) == {}


"""Gate tests for the manual SC perf jobs on a 1/1/1 cluster with LeaseGuard, with and without `preferred_rack`.

Each job is resolved offline the way `sct.py lint-pipelines` resolves it.
"""

import functools
import socket

import pytest

from sdcm.utils.common import get_sct_root_path
from sdcm.utils.lint.env_builder import build_env
from sdcm.utils.lint.jenkins_parser import parse_jenkinsfile
from sdcm.utils.lint.validator import resolve_pipeline_config

PERF_DIR = get_sct_root_path() / "jenkins-pipelines/performance/branch-perf-v17/scylla-enterprise/perf-regression"
# (workload, variant): (throttled rate, throttled threads, n_loaders)
JOBS = {
    ("write", "leaseguard"): ("200000", 1500, 6),
    ("write", "leaseguard-preferred-rack"): ("180000", 1500, 6),
    ("read", "leaseguard"): ("750000", 620, 6),
    ("read", "leaseguard-preferred-rack"): ("340000", 620, 6),
    ("mixed", "leaseguard"): ("550000", 1900, 6),
    ("mixed", "leaseguard-preferred-rack"): ("320000", 1900, 6),
}


@pytest.fixture(autouse=True)
def refuse_remote_connections(monkeypatch):
    real_connect = socket.socket.connect

    def connect(self, address, *args, **kwargs):
        if isinstance(address, tuple) and address and address[0] not in ("127.0.0.1", "::1", "localhost", ""):
            raise RuntimeError(f"tried to connect to {address!r}")
        return real_connect(self, address, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)


@functools.cache
def resolve(workload, variant):
    path = PERF_DIR / (
        f"scylla-enterprise-perf-regression-predefined-throughput-steps-cql-stress-{workload}"
        f"-i8g-tablets-sc-1-1-1-{variant}.jenkinsfile"
    )
    return resolve_pipeline_config(build_env(parse_jenkinsfile(path)))


@pytest.mark.parametrize(("workload", "variant"), JOBS)
def test_job_resolves_to_its_1_1_1_setup(workload, variant):
    rate, threads, n_loaders = JOBS[workload, variant]
    config = resolve(workload, variant)
    keyspace = config.get("pre_create_keyspace")[0]

    assert config.get("n_db_nodes") == [3]
    assert config.get("simulated_racks") == 3
    assert config.get("n_loaders") == [n_loaders]
    assert config.get("perf_gradual_throttle_steps")[workload] == [
        {"rate": rate, "threads": threads},
        {"rate": "unthrottled", "threads": 450},
        {"rate": "unthrottled", "threads": 500},
        {"rate": "unthrottled", "threads": 600},
    ]
    assert {
        key: config.get("append_scylla_yaml").get(key)
        for key in ("strong_consistency_enable_leases", "strong_consistency_lease_clock_source")
    } == {
        "strong_consistency_enable_leases": True,
        "strong_consistency_lease_clock_source": "clockbound",
    }
    assert "consistency = 'global'" in keyspace
    if variant.endswith("preferred-rack"):
        assert config.get("n_db_nodes_per_rack") == [1, 1, 1]
        assert "'us-east-1': ['RACK0', 'RACK1', 'RACK2']" in keyspace
        assert "preferred_rack = {'us-east-1': 'RACK0'}" in keyspace
    else:
        assert "preferred_rack" not in keyspace
    # 256 tablets in every job, and cql-stress creates the table
    assert "tablets = {'enabled': true, 'initial': 256}" in keyspace
    assert config.get("pre_create_keyspace")[1].startswith("CREATE TABLE IF NOT EXISTS keyspace1.standard1 ")

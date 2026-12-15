"""Gate tests for the manual EC jobs that send every request to RACK0, the EC counterparts of the SC
preferred_rack jobs (1/1/1 and 3/1/1). Each job is resolved offline the way `sct.py lint-pipelines` resolves it.
"""

import functools
import socket

import pytest

from sdcm.utils.common import get_sct_root_path
from sdcm.utils.lint.env_builder import build_env
from sdcm.utils.lint.jenkins_parser import parse_jenkinsfile
from sdcm.utils.lint.validator import resolve_pipeline_config

PERF_DIR = get_sct_root_path() / "jenkins-pipelines/performance/branch-perf-v17/scylla-enterprise/perf-regression"
PREFIX = "scylla-enterprise-perf-regression-predefined-throughput-steps-cql-stress-"
# EC job tag: the SC preferred_rack job it mirrors
TOPOLOGIES = {
    "ec-1-1-1-rack0": "sc-1-1-1-leaseguard-preferred-rack",
    "ec-asymmetric-rack0": "sc-asymmetric-preferred-rack",
}
JOBS = [(workload, ec, sc) for workload in ("write", "read", "mixed") for ec, sc in TOPOLOGIES.items()]


@pytest.fixture(autouse=True)
def refuse_remote_connections(monkeypatch):
    real_connect = socket.socket.connect

    def connect(self, address, *args, **kwargs):
        if isinstance(address, tuple) and address and address[0] not in ("127.0.0.1", "::1", "localhost", ""):
            raise RuntimeError(f"tried to connect to {address!r}")
        return real_connect(self, address, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)


@functools.cache
def resolve(workload, tag):
    path = PERF_DIR / f"{PREFIX}{workload}-i8g-tablets-{tag}.jenkinsfile"
    return resolve_pipeline_config(build_env(parse_jenkinsfile(path)))


@pytest.mark.parametrize(("workload", "ec", "sc"), JOBS)
def test_ec_job_sends_every_request_to_rack0(workload, ec, sc):
    config = resolve(workload, ec)
    keyspace = config.get("pre_create_keyspace")[0]

    assert config.get("rack_aware_loader") is True
    assert config.get("loaders_rack") == 0
    assert "'us-east-1': ['RACK0', 'RACK1', 'RACK2']" in keyspace
    assert "consistency" not in keyspace
    assert "preferred_rack" not in keyspace
    assert "strong_consistency_enable_leases" not in (config.get("append_scylla_yaml") or {})
    assert "strongly-consistent-tables" not in (config.get("experimental_features") or [])


@pytest.mark.parametrize(("workload", "ec", "sc"), JOBS)
def test_ec_job_matches_its_sc_job_but_for_consistency(workload, ec, sc):
    ec_config, sc_config = resolve(workload, ec), resolve(workload, sc)
    same = (
        "n_db_nodes",
        "n_db_nodes_per_rack",
        "n_loaders",
        "perf_gradual_throttle_steps",
        "perf_gradual_threads",
        "perf_gradual_step_duration",
        "stress_image",
        "instance_type_db",
        "instance_type_loader",
    )

    assert {key: ec_config.get(key) for key in same} == {key: sc_config.get(key) for key in same}
    assert ec_config.get(f"stress_cmd_{workload[0]}") == sc_config.get(f"stress_cmd_{workload[0]}")
    ec_ks, sc_ks = ec_config.get("pre_create_keyspace"), sc_config.get("pre_create_keyspace")
    assert len(ec_ks) == len(sc_ks)
    assert ("'initial': 45" in ec_ks[0]) == ("'initial': 45" in sc_ks[0])

"""Tests for the nemesis and the replicators of cdc_replication_test."""

import threading
from unittest.mock import MagicMock

from cdc_replication_test import CDC_REPLICATION_NEMESIS_WEIGHTS, JavaReplicator
from sdcm.nemesis.monkey.runners import CategoricalMonkey
from unit_tests.unit.nemesis.fake_cluster import FakeTester


def test_cdc_replication_nemesis_weights_build_a_categorical_monkey():
    """Each nemesis in the weights is a registered disruption, and keeps its weight."""
    nemesis = CategoricalMonkey(FakeTester(), threading.Event(), CDC_REPLICATION_NEMESIS_WEIGHTS, default_weight=0)

    population, weights = nemesis.disruption_distribution
    assert {member.__class__.__name__: weight for member, weight in zip(population, weights)} == (
        CDC_REPLICATION_NEMESIS_WEIGHTS
    )


def test_replicator_script_runs_the_start_cmd_in_tmux():
    """The script pipes the replicator output to its log, and ends the heredoc at the start of a line."""
    loader = MagicMock()

    JavaReplicator().start(loader, "ks1", "table1", "10.0.0.1", "10.0.0.2")

    script = loader.remoter.run.call_args.args[0]
    assert "tmux new-session -d -s 'replicator' ./runreplicator.sh) <<'EOF'\n" in script
    assert (
        "\njava -cp replicator.jar com.scylladb.cdc.replicator.Main -k ks1 -t table1 -s 10.0.0.1 -d 10.0.0.2"
        " -cl one -m delta 2>&1 | tee cdc-replicator.log\nEOF\n"
    ) in script

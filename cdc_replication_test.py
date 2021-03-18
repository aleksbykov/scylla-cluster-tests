#!/usr/bin/env python

# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation; either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.
#
# See LICENSE for more details.
#
# Copyright (c) 2020 ScyllaDB

import logging
import os
import random
import shutil
import sys
import time
from abc import ABC, abstractmethod
from enum import Enum
from textwrap import dedent
from typing import ClassVar, Tuple

from cassandra import ConsistencyLevel
from cassandra.query import SimpleStatement

from sdcm.cluster import BaseNode
from sdcm.gemini_thread import GeminiStressThread
from sdcm.nemesis.monkey.runners import CategoricalMonkey
from sdcm.remote.local_cmd_runner import LocalCmdRunner
from sdcm.sct_events import Severity
from sdcm.sct_events.system import InfoEvent
from sdcm.stress_thread import get_timeout_from_stress_cmd
from sdcm.tester import ClusterTester
from sdcm.utils.curl import curl_with_retry

LOGGER = logging.getLogger(__name__)


class Mode(Enum):
    DELTA = 1
    PREIMAGE = 2
    POSTIMAGE = 3


def mode_str(mode: Mode) -> str:
    return {Mode.DELTA: "delta", Mode.PREIMAGE: "preimage", Mode.POSTIMAGE: "postimage"}[mode]


def print_file_to_stdout(path: str) -> None:
    with open(path, encoding="utf-8") as file:
        shutil.copyfileobj(file, sys.stdout)


def write_cql_result(res, path: str):
    """Write a CQL select result to a file.

    :param res: cql results
    :type res: ResultSet
    :param path: path to file
    :type path: str
    """
    with open(path, "w", encoding="utf-8") as file:
        for row in res:
            file.write(str(row) + "\n")
        file.flush()
        os.fsync(file.fileno())


SCYLLA_MIGRATE_URL = "https://kbr-scylla.s3-eu-west-1.amazonaws.com/scylla-migrate"
# No release of scylla-cdc-java, scylla-cdc-rust or scylla-cdc-go publishes a replicator build, so the test downloads
# these builds.
REPLICATOR_URL_JAVA = (
    "https://mlitvk.s3.eu-north-1.amazonaws.com/scylla-cdc-replicator-1.3.8-SNAPSHOT-jar-with-dependencies.jar"
)
REPLICATOR_URL_RUST = "https://abykov.s3.eu-north-1.amazonaws.com/scylla-cdc-replicator"
REPLICATOR_URL_GOLANG = "https://abykov.s3.eu-north-1.amazonaws.com/replicator"

# Time the replicator gets to apply the changes left in the CDC log after the load and the nemesis stop.
REPLICATOR_CATCH_UP_TIME = 900

# The nemesis that disrupt the master cluster, and their weights. CategoricalMonkey gives every other nemesis
# the weight 0, so no other nemesis runs.
CDC_REPLICATION_NEMESIS_WEIGHTS = {
    "DecommissionMonkey": 5,
    "NodeTerminateAndReplace": 5,
    "GrowShrinkClusterNemesis": 5,
    "TerminateAndRemoveNodeMonkey": 5,
    "DecommissionStreamingErrMonkey": 5,
    "DrainerMonkey": 5,
    "RandomInterruptionNetworkMonkey": 4,
    "StopWaitStartMonkey": 1,
    "StopStartMonkey": 1,
    "RestartThenRepairNodeMonkey": 1,
    "HardRebootNodeMonkey": 1,
    "MultipleHardRebootNodeMonkey": 1,
    "SoftRebootNodeMonkey": 1,
    "NodeRestartWithResharding": 1,
    "CorruptThenRepairMonkey": 1,
    "CorruptThenRebuildMonkey": 1,
    "ScyllaKillMonkey": 1,
    "NoCorruptRepairMonkey": 1,
    "MajorCompactionMonkey": 1,
    "RefreshMonkey": 1,
    "AbortRepairMonkey": 1,
    "SnapshotOperations": 1,
    "RepairStreamingErrMonkey": 1,
    "RebuildStreamingErrMonkey": 1,
}


class Replicator(ABC):
    """A CDC replicator: it reads the CDC log of a table on one cluster and writes the changes to another cluster.

    The replicator runs on a loader node, from the home directory, in a detached tmux session. The test goes on
    while it replicates. The output of the replicator goes to ``cdc-replicator.log``.
    """

    #: Where to download the replicator from.
    url: ClassVar[str]
    #: The name of the downloaded replicator in the home directory of the loader.
    file_name: ClassVar[str]

    @abstractmethod
    def get_start_cmd(self, ks: str, table: str, source: str, destination: str, mode: Mode) -> str:
        """Return the shell command that runs the replicator in the foreground.

        Args:
            ks: The keyspace of the replicated table.
            table: The replicated table.
            source: The address of a node of the cluster to read the CDC log from.
            destination: The address of a node of the cluster to write the changes to.
            mode: The CDC mode to read the changes in.

        Returns:
            The command, to run from the home directory of the loader.
        """

    def setup(self, loader_node: BaseNode) -> None:
        """Download the replicator to the home directory of the loader.

        Args:
            loader_node: The loader that runs the replicator.
        """
        LOGGER.info("Downloading the replicator from %s to %s", self.url, loader_node.name)
        download = curl_with_retry(self.url, output=self.file_name, silent=True, fail_early=True)
        loader_node.remoter.run(f"{download} && chmod +x {self.file_name}")

    def start(
        self, loader_node: BaseNode, ks: str, table: str, source: str, destination: str, mode: Mode = Mode.DELTA
    ) -> None:
        """Start the replicator in a detached tmux session on the loader, and return at once.

        Args:
            loader_node: The loader that runs the replicator. ``setup`` must have run on it.
            ks: The keyspace of the replicated table.
            table: The replicated table.
            source: The address of a node of the cluster to read the CDC log from.
            destination: The address of a node of the cluster to write the changes to.
            mode: The CDC mode to read the changes in.
        """
        replicator_script = dedent(
            f"""
            (cat >runreplicator.sh && chmod +x runreplicator.sh && tmux new-session -d -s 'replicator' ./runreplicator.sh) <<'EOF'
            #!/bin/bash
            set -o pipefail

            {self.get_start_cmd(ks, table, source, destination, mode)} 2>&1 | tee cdc-replicator.log
            EOF
        """
        )
        LOGGER.info("Starting the replicator with the script:\n%s", replicator_script)
        loader_node.remoter.run(replicator_script)


class JavaReplicator(Replicator):
    """The replicator of scylla-cdc-java. It supports the delta, preimage and postimage modes."""

    url = REPLICATOR_URL_JAVA
    file_name = "replicator.jar"

    def get_start_cmd(self, ks: str, table: str, source: str, destination: str, mode: Mode) -> str:
        """Return the command that runs the replicator with consistency level ONE."""
        return (
            f"java -cp {self.file_name} com.scylladb.cdc.replicator.Main"
            f" -k {ks} -t {table} -s {source} -d {destination} -cl one -m {mode_str(mode)}"
        )


class RustReplicator(Replicator):
    """The replicator of scylla-cdc-rust. It takes no CDC mode, so it ignores ``mode``."""

    url = REPLICATOR_URL_RUST
    file_name = "cdc-replicator"

    def get_start_cmd(self, ks: str, table: str, source: str, destination: str, mode: Mode) -> str:
        """Return the command that runs the replicator."""
        return f"./{self.file_name} --keyspace {ks} --table {table} --source {source} --destination {destination}"


class GolangReplicator(Replicator):
    """The replicator of scylla-cdc-go. It takes no CDC mode, so it ignores ``mode``."""

    url = REPLICATOR_URL_GOLANG
    file_name = "cdc-replicator"

    def get_start_cmd(self, ks: str, table: str, source: str, destination: str, mode: Mode) -> str:
        """Return the command that runs the replicator with consistency level QUORUM."""
        return (
            f"./{self.file_name} -keyspace {ks} -table {table} -source {source} -destination {destination}"
            " -write-consistency quorum -read-consistency quorum"
        )


class CDCReplicationTest(ClusterTester):
    """Checks that a CDC replicator copies every change of a table from one cluster to another.

    The stress tool writes to ``ks1.table1`` on the test cluster, the master, with CDC on. The test creates the same
    table, without CDC, on the oracle cluster, the replica. A replicator reads the CDC log of the master and writes
    the changes to the replica while a nemesis disrupts the master. When the load and the nemesis stop, the test
    compares the two tables.

    The test needs one loader node, and uses the first one: the replicator and scylla-migrate run there. The
    replicator and scylla-migrate connect to the first node of each cluster, so the test keeps the nemesis off
    these two nodes.

    The nemesis is a CategoricalMonkey with the weights of ``CDC_REPLICATION_NEMESIS_WEIGHTS``. The configuration
    cannot hold the weights, so the test builds the nemesis itself, and the test cases set
    ``nemesis_class_name: CategoricalMonkey`` to tell which nemesis runs.
    """

    KS_NAME = "ks1"
    TABLE_NAME = "table1"

    def setUp(self) -> None:
        super().setUp()
        self.setup_tools(self.loader_node)
        self.log.info("CDC Replication Test setup complete.")

    @property
    def loader_node(self) -> BaseNode:
        """The loader that runs the replicator and scylla-migrate."""
        return self.loaders.nodes[0]

    def add_replication_nemesis(self) -> None:
        """Add a CategoricalMonkey with ``CDC_REPLICATION_NEMESIS_WEIGHTS`` to the master cluster."""
        self.db_cluster.nemesis.append(
            CategoricalMonkey(
                tester_obj=self,
                termination_event=self.db_cluster.nemesis_termination_event,
                dist=CDC_REPLICATION_NEMESIS_WEIGHTS,
                default_weight=0,
            )
        )
        self.db_cluster.nemesis_count = 1

    def keep_nemesis_off(self, *nodes: BaseNode) -> None:
        """Mark the nodes that the replicator and scylla-migrate connect to as busy, so no nemesis picks them."""
        for node in nodes:
            self.nemesis_allocator.set_running_nemesis(node, "replication_check")

    def collect_data_for_analysis(self, master_node: BaseNode, replica_node: BaseNode) -> None:
        with self.db_cluster.cql_connection_patient(node=master_node) as sess:
            self.log.info("Fetching master table...")
            res = sess.execute(
                SimpleStatement(
                    f"select * from {self.KS_NAME}.{self.TABLE_NAME}",
                    consistency_level=ConsistencyLevel.QUORUM,
                    fetch_size=1000,
                )
            )
            write_cql_result(res, os.path.join(self.logdir, "master-table"))

        with self.cs_db_cluster.cql_connection_patient(node=replica_node) as sess:
            self.log.info("Fetching replica table...")
            res = sess.execute(
                SimpleStatement(
                    f"select * from {self.KS_NAME}.{self.TABLE_NAME}",
                    consistency_level=ConsistencyLevel.QUORUM,
                    fetch_size=1000,
                )
            )
            write_cql_result(res, os.path.join(self.logdir, "replica-table"))

    def test_replication_cs(self) -> None:
        self.log.info("Using cassandra-stress to generate workload.")
        self.test_replication(False, Mode.DELTA, replicator=JavaReplicator())

    def test_replication_gemini(self, mode: Mode, replicator: Replicator) -> None:
        self.log.info("Using gemini to generate workload. Mode: %s", mode.name)
        self.test_replication(True, mode, replicator)

    def test_replication_gemini_delta(self) -> None:
        self.test_replication_gemini(Mode.DELTA, replicator=JavaReplicator())

    def test_replication_gemini_preimage(self) -> None:
        self.test_replication_gemini(Mode.PREIMAGE, replicator=JavaReplicator())

    def test_replication_gemini_postimage(self) -> None:
        self.test_replication_gemini(Mode.POSTIMAGE, replicator=JavaReplicator())

    def test_replication_gemini_rust_replicator(self) -> None:
        self.log.info("Using gemini to generate workload with the Rust CDC replicator.")
        self.test_replication_gemini(Mode.DELTA, replicator=RustReplicator())

    def test_replication_gemini_golang_replicator(self) -> None:
        self.log.info("Using gemini to generate workload with the Go CDC replicator.")
        self.test_replication_gemini(Mode.DELTA, replicator=GolangReplicator())

    def test_replication_longevity(self) -> None:
        """Run ``cdc_replication_rounds_num`` rounds of gemini load and nemesis, and compare the tables after each.

        One replicator runs through all the rounds. Between two rounds the test truncates the table on both
        clusters. The test stops at the first round that finds a difference.
        """
        master_node = self.db_cluster.nodes[0]
        replica_node = self.cs_db_cluster.nodes[0]
        self.keep_nemesis_off(master_node, replica_node)

        # Every round runs gemini with the same seed, so it uses the same schema and the tables of the earlier
        # rounds stay. The cluster then stores more data, which puts more strain on it, as with compactions.
        if not self.params.get("gemini_seed"):
            self.params.update({"gemini_seed": random.randint(1, 1000)})

        self.log.info("Starting gemini.")
        stress_thread = self.start_gemini()

        # Wait for gemini to create keyspaces/tables/UTs
        self.log.info("Let gemini run for a while...")
        time.sleep(20)

        self.copy_master_schema_to_replica()
        self.log.info("Let gemini run for a while...")
        time.sleep(20)
        replicator = JavaReplicator()
        replicator.setup(self.loader_node)
        replicator.start(
            self.loader_node, self.KS_NAME, self.TABLE_NAME, master_node.ip_address, replica_node.ip_address
        )

        self.add_replication_nemesis()

        rounds = self.params.get("cdc_replication_rounds_num")
        for rnd in range(rounds):
            self.log.info("Starting round %s of %s", rnd + 1, rounds)

            self.log.info("Starting nemesis")
            self.db_cluster.start_nemesis()

            self.log.info("Waiting for workload generation to finish...")
            stress_results = self.verify_gemini_results(queue=stress_thread)
            self.log.info("gemini results: %s", stress_results)

            self.log.info("Stopping nemesis...")
            self.db_cluster.stop_nemesis(timeout=1800)
            self.log.info("Nemesis stopped.")

            self.wait_for_replicator()
            migrate_ok, tables_equal = self.check_consistency(
                master_node, replica_node, os.path.join(self.logdir, "scylla-migrate.log"), compare_timestamps=False
            )
            if not (tables_equal and migrate_ok):
                break

            if rnd != rounds - 1:
                self.log.info("Truncating master cluster base table.")
                with self.db_cluster.cql_connection_patient(node=self.db_cluster.nodes[0]) as sess:
                    sess.execute(f"truncate table {self.KS_NAME}.{self.TABLE_NAME}")

                self.log.info("Truncating replica cluster base table.")
                with self.cs_db_cluster.cql_connection_patient(node=self.cs_db_cluster.nodes[0]) as sess:
                    sess.execute(f"truncate table {self.KS_NAME}.{self.TABLE_NAME}")

                self.log.info("Starting gemini.")
                stress_thread = self.start_gemini()

        if tables_equal and migrate_ok:
            self.log.info("Consistency check successful.")
        else:
            # check_consistency saved both tables to the log directory, as master-table and replica-table.
            self.fail("Consistency check failed.")

    def test_replication(self, is_gemini_test: bool, mode: Mode, replicator: Replicator) -> None:
        """Replicate one stress run while a nemesis runs and a node joins the master, then compare the tables.

        Args:
            is_gemini_test: Run ``gemini_cmd`` when True, and ``stress_cmd`` (cassandra-stress) when False.
            mode: The CDC mode of the replicator. cassandra-stress supports the delta mode only.
            replicator: The replicator to test.
        """
        assert is_gemini_test or (mode == Mode.DELTA), "cassandra-stress doesn't work with preimage/postimage modes"
        replicator.setup(self.loader_node)
        master_node = self.db_cluster.nodes[0]
        replica_node = self.cs_db_cluster.nodes[0]
        self.keep_nemesis_off(master_node, replica_node)

        if is_gemini_test:
            self.log.info("Starting gemini.")
            stress_thread = self.start_gemini()
        else:
            self.log.info("Starting cassandra-stress.")
            stress_thread = self.run_stress_cassandra_thread(stress_cmd=self.params.get("stress_cmd"))

        self.log.info("Let stressor run for a while...")
        # Wait for gemini/C-S to create keyspaces/tables/UTs
        time.sleep(30)

        self.copy_master_schema_to_replica()
        # Wait for gemini/C-S to create keyspaces/tables/UTs
        time.sleep(30)
        replicator.start(
            self.loader_node, self.KS_NAME, self.TABLE_NAME, master_node.ip_address, replica_node.ip_address, mode
        )

        self.log.info("Starting nemesis.")
        self.add_replication_nemesis()
        self.db_cluster.start_nemesis()

        self.log.info("Let stressor run for a while...")
        time.sleep(300)

        self.log.info("Stopping nemesis before bootstrapping a new node.")
        self.db_cluster.stop_nemesis(timeout=600)

        self.log.info("Let stressor run for a while...")
        time.sleep(300)

        self.log.info("Bootstrapping a new node...")
        new_node = self.db_cluster.add_nodes(count=1, enable_auto_bootstrap=True)[0]
        self.log.info("Waiting for new node to finish initializing...")
        self.db_cluster.wait_for_init(node_list=[new_node])
        self.monitors.reconfigure_scylla_monitoring()

        self.log.info("Bootstrapped, restarting nemesis.")
        self.db_cluster.start_nemesis()

        self.log.info("Waiting for stressor to finish...")
        if is_gemini_test:
            stress_results = self.verify_gemini_results(queue=stress_thread)
            self.log.info("gemini results: %s", stress_results)
        else:
            stress_results = stress_thread.get_results()
            self.log.info("cassandra-stress results: %s", list(stress_results))

        self.log.info("Stopping nemesis.")
        self.db_cluster.stop_nemesis(timeout=600)

        replicator_log_path = self.wait_for_replicator()
        # The replicator logs what it finds itself. Only the comparison of the tables below decides the result.
        with open(replicator_log_path, encoding="utf-8") as file:
            replicator_consistent = "Inconsistency detected.\n" not in file
        InfoEvent(
            f"CDC Replicator consistency check result: {'OK' if replicator_consistent else 'FAILED'}",
            severity=Severity.NORMAL if replicator_consistent else Severity.WARNING,
        ).publish()

        migrate_ok, tables_equal = self.check_consistency(
            master_node, replica_node, os.path.join(self.logdir, "scylla-migrate.log"), compare_timestamps=False
        )
        if not tables_equal:
            InfoEvent("Inconsistency detected.", severity=Severity.ERROR).publish()
        if tables_equal and migrate_ok:
            self.log.info("Consistency check successful.")
            InfoEvent("Consistency check successful.").publish()
        else:
            self.fail("Consistency check failed.")

    def wait_for_replicator(self) -> str:
        """Give the replicator ``REPLICATOR_CATCH_UP_TIME`` seconds to catch up, then fetch its log.

        Returns:
            The local path of the replicator log.
        """
        self.log.info("Waiting for replicator to finish (sleeping %ss)...", REPLICATOR_CATCH_UP_TIME)
        time.sleep(REPLICATOR_CATCH_UP_TIME)

        self.log.info("Fetching replicator logs.")
        replicator_log_path = os.path.join(self.logdir, "cdc-replicator.log")
        self.loader_node.remoter.receive_files(src="cdc-replicator.log", dst=replicator_log_path)
        return replicator_log_path

    def check_consistency(
        self, master_node: BaseNode, replica_node: BaseNode, migrate_log_dst_path: str, compare_timestamps: bool = True
    ) -> Tuple[bool, bool]:
        """Compare the table on the master and on the replica.

        scylla-migrate compares the tables first, and the test logs its result. Then the test saves both tables to
        ``master-table`` and ``replica-table`` in the log directory and compares the files. The comparison of the
        files tells whether the tables are equal.

        Args:
            master_node: The node of the master cluster to read from.
            replica_node: The node of the replica cluster to read from.
            migrate_log_dst_path: The local path to save the scylla-migrate log to.
            compare_timestamps: Make scylla-migrate compare the write timestamps too.

        Returns:
            Whether scylla-migrate ran without an error, and whether the tables are equal.
        """
        self.log.info("Comparing table contents using scylla-migrate...")
        res = self.loader_node.remoter.run(
            cmd="set -o pipefail; ./scylla-migrate check --master-address {} --replica-address {}"
            " --ignore-schema-difference {} {}.{} 2>&1 | tee scylla-migrate.log".format(
                master_node.ip_address,
                replica_node.ip_address,
                "" if compare_timestamps else "--no-writetime",
                self.KS_NAME,
                self.TABLE_NAME,
            ),
            ignore_status=True,
        )
        self.loader_node.remoter.receive_files(src="scylla-migrate.log", dst=migrate_log_dst_path)

        migrate_ok = res.ok
        if not migrate_ok:
            self.log.error("scylla-migrate command returned status %s", res.exit_status)

        with open(migrate_log_dst_path, encoding="utf-8") as file:
            if "Consistency check OK.\n" not in file:
                self.log.error("Consistency check failed according to scylla-migrate log.")

        self.collect_data_for_analysis(master_node, replica_node)
        result = LocalCmdRunner().run(
            f"diff -sqd --speed-large-files {os.path.join(self.logdir, 'master-table')} {os.path.join(self.logdir, 'replica-table')}",
            ignore_status=True,
        )
        tables_equal = result.ok
        if not tables_equal:
            self.log.error("Tables differ according to diff command.")

        return migrate_ok, tables_equal

    def copy_master_schema_to_replica(self) -> None:
        self.log.info("Fetching schema definitions from master cluster.")
        with self.db_cluster.cql_connection_patient(node=self.db_cluster.nodes[0]) as sess:
            sess.cluster.refresh_schema_metadata()
            # For some reason, `refresh_schema_metadata` doesn't refresh immediatelly...
            time.sleep(10)
            ks = sess.cluster.metadata.keyspaces[self.KS_NAME]
            ut_ddls = [t[1].as_cql_query() for t in ks.user_types.items()]
            table_ddls = []
            for name, table in ks.tables.items():
                if name.endswith("_scylla_cdc_log"):
                    continue
                # Don't enable CDC on the replica cluster
                if "cdc" in table.extensions:
                    del table.extensions["cdc"]
                table_ddls.append(table.as_cql_query())

        if ut_ddls:
            self.log.info("User types:\n{}".format("\n".join(ut_ddls)))
        self.log.info("Table definitions:\n{}".format("\n".join(table_ddls)))

        self.log.info("Creating schema on replica cluster.")
        replica_node = self.cs_db_cluster.nodes[0]
        with self.cs_db_cluster.cql_connection_patient(node=replica_node) as sess:
            sess.execute(
                f"create keyspace if not exists {self.KS_NAME}"
                " with replication = {'class': 'NetworkTopologyStrategy', 'replication_factor': 3}"
            )
            for stmt in ut_ddls + table_ddls:
                sess.execute(stmt)

    def start_gemini(self) -> GeminiStressThread:
        stress_cmd = self.params.get("gemini_cmd")
        return GeminiStressThread(
            test_cluster=self.db_cluster,
            oracle_cluster=None,
            loaders=self.loaders,
            stress_cmd=stress_cmd,
            # Parse duration from gemini CLI command, fallback to test_duration if parsing fails
            timeout=get_timeout_from_stress_cmd(stress_cmd) or self.get_duration(None),
            params=self.params,
        ).run()

    def setup_tools(self, loader_node: BaseNode) -> None:
        """Install tmux and Java on the loader, and download scylla-migrate.

        tmux runs the replicator in the background. scylla-migrate is a Java program, so each test needs Java,
        whichever replicator it runs.

        Args:
            loader_node: The loader that runs the replicator and scylla-migrate.
        """
        self.log.info("Installing tmux and Java on loader node.")
        loader_node.install_package("tmux")
        loader_node.install_package("openjdk-17-jre")

        self.log.info("Getting scylla-migrate on loader node.")
        download = curl_with_retry(SCYLLA_MIGRATE_URL, output="scylla-migrate", silent=True, fail_early=True)
        loader_node.remoter.run(f"{download} && chmod +x scylla-migrate")

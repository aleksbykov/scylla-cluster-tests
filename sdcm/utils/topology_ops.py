import logging
import traceback
from typing import TypeVar
from uuid import UUID

from sdcm.exceptions import KillNemesis
from sdcm.utils.raft import get_node_status_from_system_by
from sdcm.wait import wait_for

LOGGER = logging.getLogger(__name__)
BaseNode = TypeVar("BaseNode")
BaseScyllaCluster = TypeVar("BaseScyllaCluster")


class FailedDecommissionOperationMonitoring:
    """Monitor status of decommission operation after the command ends

    If decommission process is still running in raft topology (the command failed,
    or the node was rebooted meanwhile), wait while it be finished.
    If the command failed, also check operation status.
    On KillNemesis, do neither: the exception goes through at once.
    """

    def __init__(self, target_node: "BaseNode", verification_node: "BaseNode", timeout: int | float = 7200):
        self.timeout = timeout
        self.target_node = target_node
        self.db_cluster: "BaseScyllaCluster" = target_node.parent_cluster
        self.verification_node = verification_node
        # Taken while the node is still up and known to gossip
        host_id = (
            target_node.host_id
            or get_node_status_from_system_by(verification_node, ip_address=target_node.ip_address).host_id
        )
        if not host_id:
            raise ValueError(f"Failed to get host id of {target_node.name}")
        self.target_host_id = UUID(host_id)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type is KillNemesis:
            # The test is stopping the nemeses: let KillNemesis through at once, without reading the
            # topology, waiting up to the cap, or adding a node after the nemesis was stopped
            return None
        if exc_type:
            LOGGER.warning("Decommission failed with error: %s", traceback.format_exception(exc_type, exc_val, exc_tb))
        # The node could be rebooted meanwhile, or nodetool could time out: the coordinator keeps the
        # request and finishes (or rolls back) it later. Let the topology settle.
        if self.is_node_decommissioning():
            self._wait_decommission_is_finished()
        if not exc_type:
            # The caller checks the result
            return None
        self.db_cluster.verify_decommission(self.target_node)
        return True

    def _wait_decommission_is_finished(self):
        LOGGER.debug("Wait decommission to be done...")
        wait_for(
            func=lambda: not self.is_node_decommissioning(),
            step=15,
            timeout=self.timeout,
            text=f"Waiting decommission is finished for {self.target_node.name}...",
        )

    def is_node_decommissioning(self) -> bool:
        """Whether the raft topology still has a pending or running decommission of the target node.

        Read system.topology rather than system.cluster_status: the latter reports a rebooted node as
        'shutdown' until gossip sees it again, although the coordinator is going to resume the decommission.
        The table is local, so read it from the verification node only, never from the rebooted target.
        A group0 read barrier first makes the node apply the committed `leave` request, so it can't report
        the old `normal` row. A failed barrier is only logged and the read goes ahead.
        """
        self.verification_node.raft.call_read_barrier()
        with self.db_cluster.cql_connection_patient_exclusive(node=self.verification_node) as session:
            session.default_timeout = 300
            row = session.execute(
                "SELECT node_state, topology_request FROM system.topology WHERE key = 'topology' AND host_id = %s",
                (self.target_host_id,),
            ).one()
        LOGGER.debug("The node %s raft topology state: %s", self.target_node.name, row)
        return bool(row) and (row.node_state == "decommissioning" or row.topology_request == "leave")

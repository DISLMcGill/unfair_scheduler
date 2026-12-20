"""Tagged backend placement for the two --same-prio script variants."""
import os
import unittest
from unittest.mock import call, patch

from benchmark import server


class SharedPriorityTests(unittest.TestCase):
    def setUp(self):
        self.clients = {11, 12}
        self.workers = {20}
        self.cpus = {0, 2}
        self.all_pids = self.clients | self.workers

    def test_shared_hw_and_mixed_groups(self):
        with patch.object(server, "assign") as assign:
            server.assign_workload(self.clients, self.workers, self.cpus, 0, True)
            assign.assert_called_once_with("hw", self.all_pids, self.cpus)
            assign.reset_mock()
            server.assign_workload(self.clients, self.workers, self.cpus, 0, False)
            self.assertEqual(assign.call_args_list, [
                call("hw", self.clients, self.cpus), call("lw", self.workers, self.cpus)])

    def test_rr_prioritizes_only_the_selected_roles(self):
        for shared in (False, True):
            with self.subTest(shared=shared), patch.object(server, "assign") as assign, \
                    patch.object(os, "sched_setaffinity") as affinity, \
                    patch.object(os, "sched_setscheduler") as schedule:
                server.assign_workload(self.clients, self.workers, self.cpus, 90, shared)
                selected = sorted(self.all_pids if shared else self.clients)
                self.assertEqual(affinity.call_args_list, [call(p, self.cpus) for p in selected])
                self.assertEqual(schedule.call_args_list, [
                    call(p, os.SCHED_RR, os.sched_param(90)) for p in selected])
                if shared:
                    assign.assert_not_called()
                else:
                    assign.assert_called_once_with("lw", self.workers, self.cpus)

    def test_reject_overlapping_roles_before_assignment(self):
        with patch.object(server, "assign") as assign, self.assertRaisesRegex(RuntimeError, "overlap"):
            server.assign_workload(self.clients, {12}, self.cpus, 0, True)
        assign.assert_not_called()

    def test_client_disconnect_is_independent_of_q17_liveness(self):
        for priority in (0, 90):
            with self.subTest(priority=priority):
                current = {"hw": set(), "lw": set()}
                with patch.object(server, "members", side_effect=current.__getitem__), \
                        patch.object(server, "live_backends") as live:
                    for remaining in (self.clients, {12}, set()):
                        live.return_value = remaining | self.workers
                        if not priority:
                            current["hw"] = live.return_value
                        self.assertEqual(server.shared_clients(
                            self.clients, self.workers, self.cpus, priority), remaining)
                        live.assert_called_with(self.all_pids, self.cpus, priority)
                    live.return_value = set()
                    with self.assertRaisesRegex(RuntimeError, "UDF worker lost"):
                        server.shared_clients(self.clients, self.workers, self.cpus, priority)

    def test_wrong_group_or_untagged_tasks_invalidate_a_trial(self):
        for priority, hw, lw in ((0, self.clients, set()), (0, self.all_pids, {21}),
                                 (0, self.all_pids | {21}, set()), (90, {11}, set())):
            with self.subTest(priority=priority, hw=hw, lw=lw), \
                    patch.object(server, "members", side_effect={"hw": hw, "lw": lw}.__getitem__), \
                    patch.object(server, "live_backends", return_value=self.all_pids), \
                    self.assertRaises(RuntimeError):
                server.shared_clients(self.clients, self.workers, self.cpus, priority)

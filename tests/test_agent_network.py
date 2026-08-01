import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest import mock


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AGENT = os.path.join(ROOT, "agent")
if AGENT not in sys.path:
    sys.path.insert(0, AGENT)

try:
    import psutil  # noqa: F401
except ModuleNotFoundError:
    psutil_stub = ModuleType("psutil")
    psutil_stub.net_io_counters = lambda **kwargs: {}
    psutil_stub.net_if_stats = lambda: {}
    sys.modules["psutil"] = psutil_stub

import resources  # noqa: E402


def counter(rx, tx):
    return SimpleNamespace(bytes_recv=rx, bytes_sent=tx)


def state(isup):
    return SimpleNamespace(isup=isup)


class HardwareInterfaceSelectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.sys_class_net = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _interface(self, name, hardware=False):
        root = self.sys_class_net / name
        root.mkdir()
        if hardware:
            (root / "device").mkdir()

    def test_bridge_tap_veth_and_docker_are_excluded(self):
        self._interface("enp216s0", hardware=True)
        self._interface("viifbr0")
        self._interface("viifv1005")
        self._interface("veth1234")
        self._interface("docker0")
        self._interface("lo")
        counters = {name: counter(0, 0) for name in (
            "enp216s0", "viifbr0", "viifv1005", "veth1234", "docker0", "lo"
        )}
        stats = {name: state(True) for name in counters}

        selected = resources._up_hardware_interface_names(
            counters, stats, str(self.sys_class_net)
        )

        self.assertEqual(selected, ("enp216s0",))

    def test_all_up_hardware_interfaces_are_selected_and_down_nics_are_not(self):
        for name in ("eno1", "eno2", "eno3"):
            self._interface(name, hardware=True)
        counters = {name: counter(0, 0) for name in ("eno1", "eno2", "eno3")}
        stats = {"eno1": state(True), "eno2": state(True), "eno3": state(False)}

        selected = resources._up_hardware_interface_names(
            counters, stats, str(self.sys_class_net)
        )

        self.assertEqual(selected, ("eno1", "eno2"))

    def test_bond_master_is_excluded_but_hardware_members_are_aggregated(self):
        self._interface("bond0")
        self._interface("enp1s0", hardware=True)
        self._interface("enp2s0", hardware=True)
        before = {
            "enp1s0": counter(100, 200),
            "enp2s0": counter(300, 400),
        }
        after = {
            "enp1s0": counter(1100, 2200),
            "enp2s0": counter(2300, 3400),
        }
        counters = {"bond0": counter(400, 600), **before}
        stats = {name: state(True) for name in counters}

        selected = resources._up_hardware_interface_names(
            counters, stats, str(self.sys_class_net)
        )
        net_in, net_out, names = resources._network_rate_from_snapshots(before, after, 1)

        self.assertEqual(selected, ("enp1s0", "enp2s0"))
        self.assertEqual(names, ("enp1s0", "enp2s0"))
        self.assertAlmostEqual(net_in, 3000 / (1024 * 1024))
        self.assertAlmostEqual(net_out, 5000 / (1024 * 1024))

    def test_vm_virtio_device_is_selected(self):
        self._interface("eth0", hardware=True)
        self._interface("docker0")
        counters = {"eth0": counter(1, 2), "docker0": counter(3, 4)}
        stats = {"eth0": state(True), "docker0": state(False)}

        selected = resources._up_hardware_interface_names(
            counters, stats, str(self.sys_class_net)
        )

        self.assertEqual(selected, ("eth0",))

    def test_snapshot_requests_per_interface_counters_without_aggregate_fallback(self):
        self._interface("eth0", hardware=True)
        pernic = {"eth0": counter(100, 200), "lo": counter(300, 400)}
        stats = {"eth0": state(True), "lo": state(True)}

        with mock.patch.object(resources.psutil, "net_io_counters", return_value=pernic) as io:
            with mock.patch.object(resources.psutil, "net_if_stats", return_value=stats):
                snapshot = resources._network_snapshot(str(self.sys_class_net))

        io.assert_called_once_with(pernic=True, nowrap=False)
        self.assertEqual(snapshot, {"eth0": pernic["eth0"]})

    def test_no_hardware_candidate_fails_closed(self):
        self._interface("br0")
        self._interface("veth0")
        counters = {"br0": counter(100, 100), "veth0": counter(100, 100)}
        stats = {name: state(True) for name in counters}

        selected = resources._up_hardware_interface_names(
            counters, stats, str(self.sys_class_net)
        )
        net_in, net_out, names = resources._network_rate_from_snapshots({}, {}, 1)

        self.assertEqual(selected, ())
        self.assertIsNone(net_in)
        self.assertIsNone(net_out)
        self.assertEqual(names, ())

    def test_hotplug_fails_closed_when_interface_set_changes(self):
        before = {"eno1": counter(100, 200), "eno2": counter(500, 600)}
        after = {"eno1": counter(1100, 2200), "eno3": counter(700, 800)}

        net_in, net_out, names = resources._network_rate_from_snapshots(before, after, 1)

        self.assertEqual(names, ("eno1", "eno3"))
        self.assertIsNone(net_in)
        self.assertIsNone(net_out)

    def test_counter_rollback_fails_closed(self):
        before = {"eno1": counter(1000, 2000)}
        after = {"eno1": counter(900, 3000)}

        net_in, net_out, names = resources._network_rate_from_snapshots(before, after, 1)

        self.assertEqual(names, ("eno1",))
        self.assertIsNone(net_in)
        self.assertIsNone(net_out)


if __name__ == "__main__":
    unittest.main()

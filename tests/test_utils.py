import ipaddress
import threading
import time
import unittest
from unittest.mock import patch

from api.constants import DEVICE_MAC
from api.utils import _get_local_network, _normalize_mac, find_ip_by_mac


NETWORK = ipaddress.IPv4Network("192.168.1.0/24")


class FindIpTests(unittest.TestCase):
    def find(self, table, answered=(), mac=DEVICE_MAC):
        with patch("api.utils._get_local_network", return_value=NETWORK), patch(
            "api.utils._ping", side_effect=lambda ip: ip in answered
        ), patch("api.utils._read_arp", return_value=table):
            return find_ip_by_mac(mac)

    def test_arp_tables_of_all_systems(self):
        tables = {
            "macOS": "? (192.168.1.1) at 0:11:22:33:44:55 on en0 ifscope [ethernet]\n"
            "? (192.168.1.7) at (incomplete) on en0 ifscope [ethernet]\n"
            "? (192.168.1.44) at 68:9:47:9f:21:2c on en0 ifscope [ethernet]\n",
            "Linux": "? (192.168.1.1) at 00:11:22:33:44:55 [ether] on wlan0\n"
            "? (192.168.1.44) at 68:09:47:9f:21:2c [ether] on wlan0\n",
            "Windows": "Interface: 192.168.1.10 --- 0x5\n  Internet Address      Physical Address      Type\n"
            "  192.168.1.1           00-11-22-33-44-55     dynamic\n"
            "  192.168.1.44          68-09-47-9F-21-2C     dynamic\n",
        }
        for system, table in tables.items():
            with self.subTest(system=system):
                self.assertEqual(self.find(table), "192.168.1.44")
                self.assertEqual(self.find(table, mac="0:11:22:33:44:55"), "192.168.1.1")
                self.assertIsNone(self.find(table, mac="68:09:47:9f:21:2d"))

    def test_address_in_use_is_preferred_to_a_previous_one(self):
        table = "? (192.168.1.5) at 68:9:47:9f:21:2c on en0\n? (192.168.1.6) at 68:9:47:9f:21:2c on en0\n"
        self.assertEqual(self.find(table, answered={"192.168.1.6"}), "192.168.1.6")
        self.assertEqual(self.find(table), "192.168.1.5")

    def test_mac_formats_are_equivalent(self):
        for mac in ("68:09:47:9f:21:2c", "68:9:47:9F:21:2C", "68-09-47-9f-21-2c", " 6809479f212c "):
            with self.subTest(mac=mac):
                self.assertEqual(_normalize_mac(mac), "6809479f212c")

    def test_subnet_is_checked_in_parallel_with_a_limit(self):
        lock = threading.Lock()
        running, peak, addresses = 0, 0, []

        def ping(ip):
            nonlocal running, peak
            with lock:
                running += 1
                peak = max(peak, running)
                addresses.append(ip)
            time.sleep(0.02)
            with lock:
                running -= 1
            return False

        with patch("api.utils._get_local_network", return_value=NETWORK), patch(
            "api.utils._ping", side_effect=ping
        ), patch("api.utils._read_arp", return_value=""):
            started = time.monotonic()
            self.assertIsNone(find_ip_by_mac(DEVICE_MAC))
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(len(set(addresses)), 254)
        self.assertGreater(peak, 10)
        self.assertLessEqual(peak, 100)

    def test_large_networks_are_limited_to_the_neighbourhood(self):
        for mask, expected in (("255.255.255.0", "10.1.2.0/24"), ("255.0.0.0", "10.1.0.0/22")):
            output = f"   IPv4 Address. . . : 10.1.2.3\n   Subnet Mask . . . : {mask}\n"
            with self.subTest(mask=mask), patch("api.utils.platform.system", return_value="Windows"), patch(
                "api.utils.subprocess.check_output", return_value=output
            ):
                self.assertEqual(str(_get_local_network()), expected)


if __name__ == "__main__":
    unittest.main()

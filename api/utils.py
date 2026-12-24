import ipaddress
import platform
import re
import socket
import subprocess
from concurrent.futures import ThreadPoolExecutor
from typing import Optional


PING_WORKERS = 100
MAX_ADDRESSES = 1024
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # The Windows app has no console of its own.
ARP_ENTRY = re.compile(r"(\d+(?:\.\d+){3})\)?\s+(?:at\s+)?((?:[0-9a-f]{1,2}[:-]){5}[0-9a-f]{1,2})\b", re.IGNORECASE)


def import_class(path: str):
    module_name = ".".join(path.split(".")[:-1])
    class_name = path.split(".")[-1]
    module = __import__(module_name, fromlist=[class_name])
    return getattr(module, class_name)


def _normalize_mac(mac: str) -> str:
    # macOS omits leading zeros: 68:9:47:9f:21:2c.
    return "".join(octet.zfill(2) for octet in re.split(r"[^0-9a-f]+", mac.strip().lower()))


def _ping(ip: str) -> bool:
    # The timeout is in milliseconds, except on Linux.
    options = {"windows": ["-n", "1", "-w", "1000"], "darwin": ["-c", "1", "-W", "1000"]}
    command = ["ping", *options.get(platform.system().lower(), ["-c", "1", "-W", "1"]), ip]
    try:
        result = subprocess.run(
            command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, creationflags=NO_WINDOW
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _read_arp() -> str:
    system = platform.system().lower()
    cmd = ["arp", "-a"] if system == "windows" else ["arp", "-an"]
    return subprocess.check_output(cmd, text=True, encoding="utf-8", errors="ignore", creationflags=NO_WINDOW)


def _get_local_network() -> Optional[ipaddress.IPv4Network]:
    system = platform.system().lower()
    try:
        ip = None
        netmask = None
        if system == "windows":
            output = subprocess.check_output(
                ["ipconfig"], text=True, encoding="utf-8", errors="ignore", creationflags=NO_WINDOW
            )
            for line in output.splitlines():
                line = line.strip()
                if "IPv4 Address" in line or "IPv4-адрес" in line:
                    ip = line.split(":")[-1].strip()
                elif "Subnet Mask" in line or "Маска подсети" in line:
                    netmask = line.split(":")[-1].strip()
                if ip and netmask:
                    break
        else:
            # ip -4 addr
            try:
                output = subprocess.check_output(["ip", "-4", "addr"], text=True, encoding="utf-8", errors="ignore")
                for line in output.splitlines():
                    line = line.strip()
                    m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)/(\d+)", line)
                    if m and not m.group(1).startswith("127."):
                        ip = m.group(1)
                        prefix = int(m.group(2))
                        netmask = str(ipaddress.IPv4Network(f"0.0.0.0/{prefix}").netmask)
                        break
            except Exception:
                pass
            if not ip:
                # ifconfig fallback (macOS/BSD/Linux)
                try:
                    output = subprocess.check_output(["ifconfig"], text=True, encoding="utf-8", errors="ignore")
                    for line in output.splitlines():
                        m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)\s+netmask (0x[0-9a-f]+)", line, re.IGNORECASE)
                        if m and not m.group(1).startswith("127."):
                            ip = m.group(1)
                            mask_hex = int(m.group(2), 16)
                            netmask = str(ipaddress.IPv4Address(mask_hex))
                            break
                        m2 = re.search(r"inet (\d+\.\d+\.\d+\.\d+)\s+netmask (\d+\.\d+\.\d+\.\d+)", line)
                        if m2 and not m2.group(1).startswith("127."):
                            ip = m2.group(1)
                            netmask = m2.group(2)
                            break
                except Exception:
                    pass
        if not ip:
            try:
                host_ip = socket.gethostbyname(socket.gethostname())
                if host_ip and not host_ip.startswith("127."):
                    ip = host_ip
                    netmask = "255.255.255.0"
            except Exception:
                pass
        if not ip or not netmask:
            return None
        network = ipaddress.IPv4Network(f"{ip}/{netmask}", strict=False)
        if network.num_addresses > MAX_ADDRESSES:  # Only the neighbourhood of this computer.
            network = ipaddress.IPv4Network(f"{ip}/22", strict=False)
        return network
    except Exception:
        return None


def find_ip_by_mac(target_mac: str) -> Optional[str]:
    """
    Определяет подсеть (ip/mask), делает ping sweep, читает ARP и ищет MAC.
    """
    target = _normalize_mac(target_mac)
    net = _get_local_network()
    if not net:
        return None

    hosts = [str(ip) for ip in net.hosts()]
    with ThreadPoolExecutor(max_workers=PING_WORKERS) as pool:
        answered = {ip for ip, alive in zip(hosts, pool.map(_ping, hosts)) if alive}

    found = [ip for ip, mac in ARP_ENTRY.findall(_read_arp()) if _normalize_mac(mac) == target]
    # The table can still hold a previous address of the device.
    return next((ip for ip in found if ip in answered), found[0] if found else None)

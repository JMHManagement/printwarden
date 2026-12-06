"""Finding a Bambu Lab printer on the home network, for first-run setup.

Two ways, used together because each fails somewhere:

- **Announcements.** Bambu printers announce themselves on the local network (SSDP, UDP multicast
  to 239.255.255.250:1990) with their address, serial number, name, model and firmware. Fast and
  rich, but multicast doesn't cross a Docker bridge network or some Wi-Fi routers.
- **A scan of the local /24.** Any host with port 8883 open (the printer's MQTT-over-TLS port) is a
  candidate; its TLS certificate's common name is the printer's serial number. Needs no multicast,
  but only sees the container's or computer's own /24 and only the address and serial.

Only private (home network) addresses are ever accepted or scanned.
"""
import ipaddress
import re
import socket
import ssl
import struct
import time
from concurrent.futures import ThreadPoolExecutor

MQTT_PORT = 8883
SSDP_GROUP, SSDP_PORT = "239.255.255.250", 1990
SERIAL = re.compile(r"^[0-9A-Za-z]{12,20}$")


def _lan(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return a.version == 4 and a.is_private and not a.is_loopback and not a.is_link_local


def parse_ssdp(packet: bytes) -> dict | None:
    """A Bambu printer's announcement or search reply as {ip, serial, name, model, firmware}, or None
    for anything else (another device, nonsense, an address outside the home network)."""
    try:
        lines = packet.decode("utf-8", "replace").splitlines()
    except Exception:
        return None
    headers = {}
    for line in lines[1:]:
        key, sep, value = line.partition(":")
        if sep:
            headers[key.strip().lower()] = value.strip()
    kind = headers.get("nt") or headers.get("st") or ""
    if "bambulab-com:device:3dprinter" not in kind:
        return None
    ip = headers.get("location", "").removeprefix("http://").split("/")[0].split(":")[0]
    if not _lan(ip):
        return None
    return {"ip": ip, "serial": headers.get("usn", ""), "name": headers.get("devname.bambu.com", ""),
            "model": headers.get("devmodel.bambu.com", ""), "firmware": headers.get("devversion.bambu.com", ""),
            "found": "announcement"}


def listen_ssdp(seconds: float = 3.0) -> list:
    """Ask for printers and listen for announcements for `seconds`."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("", SSDP_PORT))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                        struct.pack("4sl", socket.inet_aton(SSDP_GROUP), socket.INADDR_ANY))
        search = ("M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1990\r\nMAN: \"ssdp:discover\"\r\nMX: 2\r\n"
                  "ST: urn:bambulab-com:device:3dprinter:1\r\n\r\n")
        sock.sendto(search.encode(), (SSDP_GROUP, SSDP_PORT))
        found: dict = {}
        end = time.time() + seconds
        while time.time() < end:
            sock.settimeout(max(0.05, end - time.time()))
            try:
                data, _ = sock.recvfrom(65535)
            except socket.timeout:
                break
            except OSError:
                continue            # one bad packet (Windows reports an oversize or reset datagram as an error)
            printer = parse_ssdp(data)
            if printer:
                found[printer["ip"]] = printer
        return list(found.values())
    finally:
        sock.close()


def local_ip() -> str | None:
    """This machine's address on the network (no packet is sent)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            return s.getsockname()[0]
    except OSError:
        return None


def can_connect(ip: str, port: int, timeout: float = 0.8) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def cert_serial(ip: str, timeout: float = 2.0) -> str | None:
    """The serial number in the printer's TLS certificate (its common name), if readable."""
    try:
        pem = ssl.get_server_certificate((ip, MQTT_PORT), timeout=timeout)
        from cryptography import x509
        from cryptography.x509.oid import NameOID
        cn = x509.load_pem_x509_certificate(pem.encode()).subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        value = cn[0].value if cn else ""
        return value if SERIAL.match(value) else None
    except Exception:
        return None


def scan_lan(local: str, connect=can_connect, serial_of=cert_serial, workers: int = 64) -> list:
    """Hosts of `local`'s /24 with the printer's MQTT port open. Nothing outside the home network."""
    if not _lan(local):
        return []
    hosts = [str(h) for h in ipaddress.ip_network(f"{local}/24", strict=False).hosts() if str(h) != local]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        open_ = [ip for ip, ok in zip(hosts, pool.map(lambda ip: connect(ip, MQTT_PORT), hosts)) if ok]
    return [{"ip": ip, "serial": serial_of(ip), "name": "", "model": "", "firmware": "", "found": "scan"}
            for ip in open_]


def find(listen=listen_ssdp, local: str | None = None, connect=can_connect, serial_of=cert_serial,
         seconds: float = 3.0) -> list:
    """Printers from announcements, then from a scan of the local /24, each address once."""
    found: dict = {}
    try:
        for printer in listen(seconds):
            if printer:
                found.setdefault(printer["ip"], printer)
    except Exception:
        pass                                  # no multicast here (a container, a firewall): the scan still works
    local = local or local_ip()
    if local:
        scanned = scan_lan(local, connect, serial_of)
        if not scanned and not found:           # a printer on Wi-Fi power-save can miss the first packets
            scanned = scan_lan(local, connect, serial_of)
        for printer in scanned:
            found.setdefault(printer["ip"], printer)
    return list(found.values())

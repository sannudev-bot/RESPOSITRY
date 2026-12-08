
import os
import socket
from pathlib import Path


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


def _lan_ipv4s() -> list[str]:
    """Return sorted unique non-loopback IPv4 addresses for LAN access."""
    ips: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("127.") and not ip.startswith("169.254."):
                ips.add(ip)
    except OSError:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            primary = sock.getsockname()[0]
            if primary and not primary.startswith("127."):
                ips.add(primary)
    except OSError:
        pass
    return sorted(ips)


load_dotenv(Path(__file__).with_name(".env"))

import server  # noqa: E402
from waitress import serve  # noqa: E402


if __name__ == "__main__":
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))
    print(f"SPX500 Bridge Server listening on {host}:{port}")
    print(f"This PC Lite  : http://127.0.0.1:{port}/lite")
    if host == "0.0.0.0":
        for ip in _lan_ipv4s():
            print(f"Other Laptop  : http://{ip}:{port}/lite")
    else:
        print(f"Lite Panel    : http://{host}:{port}/lite")
    serve(server.app, host=host, port=port, threads=8)

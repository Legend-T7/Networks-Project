"""Start NetChat and print the address the phones should open."""
import socket

import uvicorn

PORT = 8080   # different from the older LAN Chat project (8000) so both can exist side by side


def lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))  # no packet is sent; the OS just picks the Wi-Fi interface
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


if __name__ == "__main__":
    ip = lan_ip()
    print(f"\n  NetChat (open on the phones): http://{ip}:{PORT}")
    print(f"  Server dashboard:             http://{ip}:{PORT}/dashboard\n")
    # 0.0.0.0 = listen on every interface, not only localhost, so other devices can connect
    # timeout_graceful_shutdown: on Ctrl+C, force-close connections still open after 2 s
    # (long-lived WebSocket/SSE connections would otherwise block shutdown forever)
    # ws_ping_*: the server pings every WebSocket client every 5 s and drops it if no pong arrives within
    # 5 s, so a phone that vanished (airplane mode, left Wi-Fi) disappears from the connection count in ~10 s
    uvicorn.run("server.main:app", host="0.0.0.0", port=PORT, log_level="info", timeout_graceful_shutdown=2,
                ws_ping_interval=5, ws_ping_timeout=5)

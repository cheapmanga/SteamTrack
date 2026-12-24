"""WebSocket transport for the `steam` library (ValvePython 1.4.4).

Since 2026-12-15 ~23:12 UTC Steam refuses anonymous logons over raw TCP: the
connection and the encryption handshake still succeed, then the logon answers
ServiceUnavailable (20) or TryAnotherCM (48) on every CM. The same logon works
over WebSocket, which is what the official client and SteamKit2 use. The
library only speaks TCP, so this module swaps its transport and keeps the rest
(messages, jobs, PICS calls) untouched.

Over WebSocket:
  - one binary frame carries one message (no VT01 length header);
  - TLS secures the channel, so Steam sends no ChannelEncryptRequest and the
    client must consider the channel secured as soon as it is connected;
  - the server list comes from `serverlist_websockets`, never from the legacy
    TCP list or DNS.

Requires gevent monkey-patching (done by collector.py before any import), so
the blocking calls of websocket-client yield to the gevent hub.
"""

import logging

import requests
import websocket
from steam.client import SteamClient
from steam.core.connection import Connection

log = logging.getLogger("ws_transport")

CM_LIST_URL = "https://api.steampowered.com/ISteamDirectory/GetCMList/v1/"
MAX_SERVERS = 20
CONNECT_TIMEOUT = 10


class WebSocketConnection(Connection):
    """Connection that exchanges one Steam message per WebSocket frame."""

    @property
    def local_address(self):
        return self.socket.sock.getsockname()[0]

    def _new_socket(self):
        self.socket = None

    def _connect(self, server_addr):
        url = "wss://%s:%d/cmsocket/" % server_addr
        try:
            ws = websocket.create_connection(url, timeout=CONNECT_TIMEOUT)
        except Exception as exc:                          # noqa: BLE001
            log.debug("cannot connect to %s: %r", url, exc)
            # Connection.connect only treats socket errors as a failed attempt.
            raise OSError(str(exc)) from exc
        ws.settimeout(None)
        self.socket = ws

    def _writer_loop(self):
        while True:
            message = self.send_queue.get()
            try:
                self.socket.send_binary(message)
            except Exception:                             # noqa: BLE001
                log.debug("connection lost (writer)")
                self.disconnect()
                return

    def _reader_loop(self):
        while True:
            try:
                data = self.socket.recv()
            except Exception:                             # noqa: BLE001
                data = None
            if not data:
                log.debug("connection lost (reader)")
                self.disconnect()
                return
            if isinstance(data, str):
                data = data.encode("latin-1")
            self.recv_queue.put(data)

    def disconnect(self):
        if self.socket is None:
            return
        super().disconnect()


class WebSocketSteamClient(SteamClient):
    """SteamClient that reaches the Steam CMs over WebSocket."""

    def __init__(self):
        super().__init__()
        self.connection = WebSocketConnection()
        self.cm_servers.bootstrap_from_webapi = self._bootstrap
        # The DNS fallback only yields TCP servers, which refuse logons.
        self.cm_servers.bootstrap_from_dns = lambda: False

    def connect(self, *args, **kwargs):
        connected = super().connect(*args, **kwargs)
        if connected:
            # No Steam handshake over TLS: without this, _pre_login waits for
            # a ChannelEncryptRequest that never comes and gives up.
            self.channel_secured = True
            self.emit(self.EVENT_CHANNEL_SECURED)
        return connected

    def _bootstrap(self, cell_id=0):
        try:
            resp = requests.get(CM_LIST_URL,
                                params={"cellid": cell_id, "format": "json"},
                                timeout=10)
            servers = resp.json()["response"]["serverlist_websockets"]
        except Exception as exc:                          # noqa: BLE001
            log.warning("cannot fetch the Steam server list: %s", exc)
            return False
        addresses = []
        for server in servers[:MAX_SERVERS]:
            host, port = server.rsplit(":", 1)
            addresses.append((host, int(port)))
        self.cm_servers.clear()
        self.cm_servers.merge_list(addresses)
        log.info("%d Steam WebSocket servers", len(addresses))
        return bool(addresses)

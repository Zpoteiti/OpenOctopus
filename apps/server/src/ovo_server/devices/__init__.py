"""Device connectivity layer: stateless WSS gateway + NATS cross-node RPC bridge.

See ``gateway.py`` for the design iron laws this package honours.
"""

from ovo_server.devices.gateway import router as devices_ws_router

__all__ = ["devices_ws_router"]

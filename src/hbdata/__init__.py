"""HBData Python SDK. The local server is an optional dependency."""


def __getattr__(name):
    if name in {"Client", "HBDataError"}:
        from . import client

        return getattr(client, name)
    raise AttributeError(name)


__version__ = "0.2.0"
__all__ = ["Client", "HBDataError"]

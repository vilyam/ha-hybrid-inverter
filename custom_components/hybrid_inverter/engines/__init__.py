"""The device protocols this integration ships (DEVELOPING §2.4).

Each is a stateless `core.engine.Engine` subclass in its own package, which imports only the core and itself; the
composition root, `extensions.py`, registers one instance of each. A new protocol is a new package here.
"""

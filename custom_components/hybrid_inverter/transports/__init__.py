"""The ways to reach an inverter this integration ships (DEVELOPING §2.4).

Each is one stateless class that implements `core.transport.Transport` (its link, form and diagnoses) and
`shell.connect.Connector` (how it opens a port, through the `Host` the glue injects). A transport module imports
the core, the shell and the engines whose requests it maps, never Home Assistant; the composition root,
`extensions.py`, registers one instance of each. A new transport is a new module here.
"""

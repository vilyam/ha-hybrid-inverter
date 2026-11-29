"""The ways to reach an inverter this integration ships (DEVELOPING §2.4).

Each is a link (`core.transport.Link`, whose fields are its form and its entry data) and one stateless
`shell.connect.Connector` (the core's `Transport`: what it carries and how its failures read, with how it opens a
port through the `Host` the glue injects). A transport module imports the core, the shell, the engines whose requests
it maps and the libraries its rules allow (DEVELOPING INV1), never Home Assistant; the composition root,
`extensions.py`, registers one instance of each. A new transport is a new module here.
"""

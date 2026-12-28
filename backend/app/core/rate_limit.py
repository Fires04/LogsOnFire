"""Shared slowapi Limiter instance.

Lives in its own module (rather than app/main.py) so route modules like
api/routes/auth.py can import it without creating an import cycle with the
app factory that wires everything together.
"""
from __future__ import annotations

from fireauth import client_ip
from slowapi import Limiter

# Not slowapi's get_remote_address: behind a reverse proxy that is the
# proxy's own IP for everyone, i.e. one global limit shared by all clients.
limiter = Limiter(key_func=client_ip)

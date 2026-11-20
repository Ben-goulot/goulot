"""PoC (audit 2026-11, S-01): while Goulot holds 127.0.0.1:<port> only, any other local program can listen on
[::1]:<port>, which browsers try first for `localhost`. Uses a free high port, never 8742.

Run from the repository root: PYTHONPATH=. uv run python docs/audit_2026-11/poc_ipv6_squat.py
Since the fix, Goulot holds both addresses by default; this script binds 127.0.0.1 alone on purpose, as before.
"""

import socket

from goulot.server import bind_sockets

probe = socket.socket()
probe.bind(("127.0.0.1", 0))
port = probe.getsockname()[1]
probe.close()
goulot = bind_sockets(("127.0.0.1",), port)  # what `goulot start` did before the fix
squat = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
squat.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
squat.bind(("::1", port))  # an unprivileged second program
squat.listen(1)
print(f"Goulot sur 127.0.0.1:{port} ; autre programme sur [::1]:{port} : accepté")
order = [i[4][0] for i in socket.getaddrinfo("localhost", port, type=socket.SOCK_STREAM)]
print("Ordre de résolution de localhost :", order)
c = socket.create_connection(("localhost", port), timeout=2)
print("Une connexion à localhost arrive chez :", "le squatteur [::1]" if c.family == socket.AF_INET6 else "Goulot")
for s in (c, squat, *goulot):
    s.close()

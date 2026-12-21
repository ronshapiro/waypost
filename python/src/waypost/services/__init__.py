"""External-tool services (`gog`, `agy`) that actions use through `ActionContext`.

Only this package and `waypost.whatsapp` may spawn processes (see the import-boundary
test), so every subprocess call in the service lives behind a typed, fakeable interface.
"""

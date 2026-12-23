"""Apple Health sync through the PulsHealth iOS app (docs/spec/apple-health-sync.md).

- ``protocol``: Puls Sync Protocol v1 decoding and validation (no I/O).
- ``admin``: settings, connections, tokens and the pairing code (Admin › Device sync).
- ``ingest``: the device ingest service (``device-sync serve``, login ``health_device_ingest``),
  which authenticates each phone and stores its batches verbatim in ``device_sync.batches``.
- ``archive``: import of batches the proof-of-concept receiver archived as files.

Batches are not yet turned into observations.
"""

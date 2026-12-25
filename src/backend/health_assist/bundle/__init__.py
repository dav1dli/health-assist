"""Encrypted data bundles: export, verify and load (docs/reference/bundle.md).

A bundle is an AES-256 encrypted ZIP holding database tables (CSV in baseline column
order), evidence files and deployment secrets, described by manifest.json. The same
format serves backups, recovery and moves to another host.
Dependencies: stdlib, psycopg 3 and pyzipper only.
"""

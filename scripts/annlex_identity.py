"""The one User-Agent every request in this fork sends.

Set ANNLEX_USER_AGENT in the environment before running any script, e.g.
``AnnlexBot/1.0 (+https://annlex.com; contact@example.org)``. There is no
default, so nothing runs anonymously or under someone else's name.
"""
import os

ANNLEX_USER_AGENT = os.environ.get("ANNLEX_USER_AGENT", "").strip()
if not ANNLEX_USER_AGENT:
    raise RuntimeError(
        "ANNLEX_USER_AGENT is not set. Export it before running any scraper, "
        "e.g. ANNLEX_USER_AGENT='AnnlexBot/1.0 (+https://annlex.com; <contact>)'. "
        "This fork has no default user-agent."
    )

"""How provider titles are shown. Stored snapshots and raw responses are never changed."""

import re

# Some providers return inline formatting tags in titles, sometimes entity-escaped.
_FORMATTING_TAG = re.compile(r"(?:<|&lt;)/?(?:sup|sub|i|b|em|strong)\s*(?:>|&gt;)", re.IGNORECASE)


def plain_title(title: object) -> str:
    return _FORMATTING_TAG.sub("", str(title or ""))

"""One deterministic token estimator shared by the simulator and the pager.

This approximation groups up to four ASCII word characters into a token. A CJK
character or punctuation mark costs one token. Whitespace separates runs. Real
providers' reported input/output counts take precedence in billing.
"""

import re

_TOKEN = re.compile(r"[A-Za-z0-9_]{1,4}|[^\sA-Za-z0-9_]")


def count_tokens(text: str) -> int:
    return len(_TOKEN.findall(text))

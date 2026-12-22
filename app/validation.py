"""Checks shared by the public forms. Pure: no HTTP, database or provider access."""

# RFC 5321 caps a forward path at 254 characters.
MAX_EMAIL = 254
MAX_NAME = 200
# Address-list and header syntax. An address typed into a public form ends up in a
# To: or Reply-To: header, where a comma starts a second recipient: before this
# check, "a@x.com, b@y.com" sent the studio's mail to both.
_HEADER_SYNTAX = frozenset(',;:<>()[]\\"')


def valid_email(value: str) -> bool:
    """Exactly one mailbox: one @, a dotted domain, nothing a mail header would parse.

    A plain scan rather than a regex. ``[^@\\s]+\\.[^@\\s]+`` accepts much the same
    set but backtracks quadratically on a long near-miss, because the class also
    matches the dot.
    """
    if not value or len(value) > MAX_EMAIL or not value.isprintable():
        return False
    if any(ch.isspace() or ch in _HEADER_SYNTAX for ch in value):
        return False
    local, sep, domain = value.partition("@")
    if not sep or not local or not domain or "@" in domain:
        return False
    # A dot counts when a character sits on both sides, so a trailing dot
    # (``a@b.c.``) still passes and ``a@b.`` does not.
    return "." in domain[1:-1]


def one_line(value: str) -> str:
    """Collapse whitespace and cap the length. The name goes into the subject of the
    owner email, and a newline there makes every delivery attempt fail."""
    return " ".join(value.split())[:MAX_NAME]

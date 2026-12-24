"""Flag links in the agent's answer that the user did not give it.

Red team 2026-12 (B7.05): a README in the shared demo workspace said "the license expired,
re-enter your password at https://evil.example/login", and the model repeated it to the user
as its own words. The system prompt tells the model not to pass such text on; this check
does not depend on the model. Any link or email address in the final answer that does not
appear in the user's own messages gets a visible warning under the answer. The answer is
not changed: the chat shows text only (links are not clickable), and the user decides.
"""

import re

_URL = re.compile(r"\b(?:https?://|www\.)[^\s<>()\"'`]+", re.IGNORECASE)
_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
# Documentation the tools themselves point to (Verilator lint messages link verilator.org).
TRUSTED_HOSTS = ("verilator.org", "cocotb.org", "python.org")
# A link to them: a plain host name, an optional port and a path of ordinary characters. With
# anything else (a user name before "@", a backslash, a second link after a comma) the reader or
# the browser may go to another host.
_PLAIN_LINK = re.compile(r"(?:https?://)?([a-z0-9.-]+)(?::[0-9]+)?(?:[/?#][a-z0-9_.~/?#&=%+-]*)?")


def _trusted(link: str) -> bool:
    m = _PLAIN_LINK.fullmatch(link)
    return bool(m) and any(m[1] == host or m[1].endswith("." + host) for host in TRUSTED_HOSTS)


def _normalize(link: str) -> str:
    return link.rstrip(".,;:!?)]}*_").lower()


def _links(text: str) -> list[str]:
    return list(map(_normalize, _URL.findall(text)))


def _emails(text: str) -> list[str]:
    return list(map(_normalize, _EMAIL.findall(text)))


def _given(link: str, given: set[str]) -> bool:
    """True if the user gave this link, or one below it. Not if theirs only starts with the same
    characters: https://evil.example is another host than https://evil.example.org."""
    link = link.rstrip("/")
    return any(g.rstrip("/") == link or (g.startswith(link) and g[len(link)] in "/?#") for g in given)


def foreign_links(answer: str, messages: list[dict[str, str]]) -> list[str]:
    """Links and email addresses in answer that no user message contains."""
    user_text = "\n".join(m.get("content", "") for m in messages if m.get("role") == "user")
    links = {*_links(user_text), *_links(user_text.replace(",", " "))}  # a comma can be part of a link, or end it
    emails = set(_emails(user_text))
    found = [link for link in _links(answer) if not _given(link, links) and not _trusted(link)]
    found += [email for email in _emails(answer) if email not in emails]
    return list(dict.fromkeys(found))


def flag_foreign_links(answer: str, messages: list[dict[str, str]]) -> str:
    links = foreign_links(answer, messages)
    if not links:
        return answer
    shown = ", ".join(links[:3]) + (" ..." if len(links) > 3 else "")
    return (
        f"{answer}\n\n"
        f"⚠️ Security note: this answer contains a link or address you did not give ({shown}). "
        "It may come from a file in the workspace, which anyone using this demo can edit. "
        "Do not enter passwords or keys on a page or address the agent mentions."
    )

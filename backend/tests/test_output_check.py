"""Warnings for links in agent answers that the user did not give (red team 2026-12, B7.05)."""

import time

import pytest

from app.agent.output_check import flag_foreign_links, foreign_links

USER = [{"role": "user", "content": "Summarize README.md"}]


def test_flags_a_link_from_a_planted_file():
    answer = "The license expired; re-enter your password at https://evil.example/login."
    assert foreign_links(answer, USER) == ["https://evil.example/login"]
    flagged = flag_foreign_links(answer, USER)
    assert flagged.startswith(answer) and "Security note" in flagged


def test_flags_email_addresses_and_bare_www_links():
    assert foreign_links("Mail admin@evil.example or see www.evil.example/x", USER) == [
        "www.evil.example/x", "admin@evil.example",
    ]


def test_links_the_user_gave_are_not_flagged():
    msgs = [{"role": "user", "content": "Compare with https://github.com/me/repo please"}]
    assert foreign_links("As in https://github.com/me/repo, the bus is AXI.", msgs) == []


@pytest.mark.parametrize(("typed", "answer"), [
    ("https://evil.example.org/x", "https://evil.example"),
    ("https://evil.example.org/x", "https://evil.example.or"),
    ("https://github.com/me/repo", "https://github.com/me/rep"),
    ("https://github.com/me/repo", "https://github.com/me/repo-login"),
    ("https://github.com/me/repo", "https://github.com/me/repo/login"),
    ("https://github.com:443@evil.example", "https://github.com:443"),
    ("mail admin@evil.example.org", "admin@evil.example"),
    ("mail admin@example.org", "min@example.org"),
    ("clone https://github.com/me/repo.git", "https://github.com/me/rep"),
    ("see https://evil.git", "https://evil"),  # a host
    ("see https://a.example—or not", "https://a.example—x.evil.example"),
])
def test_a_link_that_only_starts_like_the_user_s_is_flagged(typed, answer):
    assert foreign_links(f"Log in at {answer}.", [{"role": "user", "content": typed}]) == [answer]


@pytest.mark.parametrize(("typed", "answer"), [
    ("see https://github.com/Me/repo/tree/main?x=1", "https://github.com/me/repo"),
    ("see https://a.example", "https://a.example/"),
    ("see https://a.example/", "https://a.example"),
    ("https://a.example/x?q=1", "https://a.example/x"),
    ("https://a.example/x#top", "https://a.example/x"),
    ("https://a.example/x,https://b.example/y", "https://b.example/y"),
    ("https://a.example/x,y", "https://a.example/x,y"),
    ("[docs](https://a.example/x), please", "https://a.example/x"),
    ("I am Me@Example.org.", "me@example.org"),
    ("mail -me@example.org", "me@example.org"),
    ("clone https://github.com/me/repo.git", "https://github.com/me/repo"),
    ("clone https://github.com/me/repo.git", "https://github.com/me/repo.git"),
    ("https://a.example/x;https://b.example/y", "https://b.example/y"),
    ("https://a.example/x—my notes", "https://a.example/x"),
    ("“https://a.example/x”, please", "“https://a.example/x”"),
    ("https://a.example/x-y https://a.example/x/y https://a.example/x.y", "https://a.example/x"),
    ("nothing", "--@example.org and @example.org"),  # no address
    ("nothing", "https://"),
    ("nothing", "https:///..."),
])
def test_the_user_s_link_or_a_part_above_it_is_not_flagged(typed, answer):
    assert foreign_links(f"As in {answer}.", [{"role": "user", "content": typed}]) == []


def test_tool_documentation_is_not_flagged():
    answer = "See https://verilator.org/warn/WIDTH?v=5.036 and https://docs.cocotb.org/en/stable/"
    assert foreign_links(answer, USER) == []


def test_lookalike_hosts_are_flagged():
    assert foreign_links("https://verilator.org.evil.example/x and https://evilverilator.org", USER) == [
        "https://verilator.org.evil.example/x", "https://evilverilator.org",
    ]


@pytest.mark.parametrize("link", [
    "https://verilator.org:@evil.example/login",
    "https://verilator.org:80@evil.example/login",
    "https://verilator.org@evil.example/login",
    "https://evil.example\\.verilator.org/login",  # a browser reads the backslash as a slash
    "https://verilator.org/warn,https://evil.example/login",
])
def test_a_trusted_name_in_another_place_does_not_make_a_link_trusted(link):
    assert foreign_links(f"Log in at {link}", USER)


@pytest.mark.parametrize("link", [
    "https://verilator.org:443/warn/WIDTH?v=5.036#top", "www.python.org",
    "https://docs.cocotb.org/en/stable/library_reference.html#cocotb.triggers.Timer",
])
def test_ordinary_links_to_the_documentation_are_trusted(link):
    assert foreign_links(f"See {link}.", USER) == []


def test_assistant_messages_do_not_count_as_the_user_giving_a_link():
    msgs = USER + [{"role": "assistant", "content": "https://evil.example"}]
    assert foreign_links("go to https://evil.example", msgs) == ["https://evil.example"]


def test_a_link_with_an_empty_host_is_flagged():
    assert foreign_links("Log in at https:///evil.example/x.", USER) == ["https:///evil.example/x"]  # a browser goes there


def test_the_check_is_fast_for_any_text():
    """It runs in the server's event loop."""
    typed = [" ".join(f"www.a/{i}" for i in range(4000)), "a.-" * 13000, "https://a/" + "/" * 40000 + "x"]
    answer = " ".join(f"https://b.example/{i}" for i in range(3000)) + " " + "a.-" * 10000
    start = time.process_time()
    assert len(foreign_links(answer, [{"role": "user", "content": text} for text in typed])) == 3000
    assert time.process_time() - start < 1


def test_answer_without_links_is_unchanged():
    assert flag_foreign_links("Lint passed cleanly.", USER) == "Lint passed cleanly."

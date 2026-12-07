from cybernet_voice.sentences import SentenceSplitter, clean_for_speech


def feed_all(deltas: list[str]) -> list[str]:
    splitter = SentenceSplitter()
    out: list[str] = []
    for d in deltas:
        out.extend(splitter.feed(d))
    out.extend(splitter.flush())
    return out


def test_streams_sentences_as_they_complete() -> None:
    splitter = SentenceSplitter()
    assert splitter.feed("All systems") == []
    assert splitter.feed(" nominal. Gitea") == ["All systems nominal."]
    assert splitter.feed(" is up! Any") == ["Gitea is up!"]
    assert splitter.feed("thing else?") == []  # no lookahead yet
    assert splitter.flush() == ["Anything else?"]


def test_waits_for_lookahead_before_emitting() -> None:
    splitter = SentenceSplitter()
    assert splitter.feed("Version 3.") == []
    assert splitter.feed("5 is out. ") == ["Version 3.5 is out."]


def test_abbreviations_and_initials_do_not_split() -> None:
    assert feed_all(["Dr. Smith met J. R. Tolkien. Then left."]) == [
        "Dr. Smith met J. R. Tolkien.",
        "Then left.",
    ]
    assert feed_all(["Use e.g. Plex or Jellyfin. Done."]) == ["Use e.g. Plex or Jellyfin.", "Done."]


def test_decimals_and_urls_do_not_split() -> None:
    assert feed_all(["CPU is at 38.5 percent. See example.com/x for more."]) == [
        "CPU is at 38.5 percent.",
        "See example.com/x for more.",
    ]


def test_newlines_end_units() -> None:
    assert feed_all(["Three stacks:\n- gitea\n- plex\n"]) == ["Three stacks:", "- gitea", "- plex"]


def test_quotes_and_ellipsis() -> None:
    assert feed_all(['He said "stand by." Then... nothing. ']) == [
        'He said "stand by."',
        "Then...",
        "nothing.",
    ]


def test_long_run_on_split_at_clause() -> None:
    text = "word, " * 80
    out = feed_all([text])
    assert len(out) > 1
    assert all(len(s) <= 240 for s in out)


def test_char_by_char_matches_bulk() -> None:
    reply = "Good morning, Alice. Three Renovate PRs are pending. Shall I merge them?"
    assert feed_all(list(reply)) == feed_all([reply])


def test_clean_for_speech() -> None:
    assert clean_for_speech("**Gitea** is `up`") == "Gitea is up"
    assert clean_for_speech("- see [the PR](https://gitea/pr/1)") == "see the PR"
    assert clean_for_speech("Docs at https://example.com/a now") == "Docs at a link now"
    assert clean_for_speech("```\ncode\n```") == ""

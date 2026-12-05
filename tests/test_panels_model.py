import pytest

from axitools.panels.model import (
    PanelError,
    check_limits,
    image_refs,
    normalise_custom,
    normalise_embed,
    parse_color,
    validate_name,
)


def test_panel_error_fields():
    err = PanelError("nope", 409, saved=True)
    assert (err.message, err.status, err.extra) == ("nope", 409, {"saved": True})
    assert str(err) == "nope"
    assert PanelError("x").status == 400


def test_validate_name():
    assert validate_name("  Rules ") == "rules"
    for bad in ["", "a" * 33, "rules!", "a b"]:
        with pytest.raises(PanelError):
            validate_name(bad)


def test_parse_color():
    assert parse_color("#F28C28") == 0xF28C28
    assert parse_color("f28c28") == 0xF28C28
    assert parse_color(15895592) == 15895592
    assert parse_color(None) is None
    with pytest.raises(PanelError):
        parse_color(0x1000000)
    with pytest.raises(PanelError):
        parse_color("#12345")


def test_normalise_embed_accepts_discord_shape():
    e = normalise_embed({"title": "T", "thumbnail": {"url": "https://x/a.png"},
                         "author": {"name": "[DEFI]", "icon_url": "https://x/i.png"},
                         "fields": [{"name": "Schedule", "value": "v"}]}, 0)
    assert e["thumbnail"] == {"url": "https://x/a.png"}
    assert e["author"] == {"name": "[DEFI]", "icon": {"url": "https://x/i.png"}}
    assert e["fields"] == [{"name": "Schedule", "value": "v", "inline": False}]


def test_normalise_embed_round_trips_stored_form():
    stored = {"title": "T", "color": 5, "image": {"asset": "0123456789abcdef0123456789abcdef.png"},
              "author": {"name": "n", "icon": {"asset": "fedcba9876543210fedcba9876543210.webp"}},
              "footer": {"text": "f"}}
    assert normalise_embed(stored, 0) == stored


def test_normalise_embed_rejects_unknown_key_and_empty():
    with pytest.raises(PanelError, match="video"):
        normalise_embed({"title": "T", "video": {}}, 0)
    with pytest.raises(PanelError, match="embed 1"):
        normalise_embed({}, 0)


def test_normalise_embed_rejects_bad_urls():
    with pytest.raises(PanelError, match="embed 2"):
        normalise_embed({"title": "T", "image": {"url": "file:///etc/passwd"}}, 1)
    with pytest.raises(PanelError):
        normalise_embed({"title": "T", "url": "ftp://x"}, 0)
    with pytest.raises(PanelError):
        normalise_embed({"title": "T", "author": {"name": "n", "url": "javascript:1"}}, 0)


def test_image_refs_are_mutable_views():
    e = normalise_embed({"title": "T", "image": {"url": "https://x/a.png"},
                         "author": {"name": "n", "icon_url": "https://x/i.png"}}, 0)
    refs = image_refs(e)
    assert len(refs) == 2
    for ref in refs:
        ref.pop("url")
        ref["asset"] = "h.png"
    assert e["image"] == {"asset": "h.png"}
    assert e["author"]["icon"] == {"asset": "h.png"}


def test_normalise_custom_requires_something():
    with pytest.raises(PanelError):
        normalise_custom({"content": "", "embeds": []})
    assert normalise_custom({"content": "hi"}) == {
        "content": "hi", "embeds": [], "last_updated_footer": True}
    out = normalise_custom({"embeds": [{"title": "T"}], "last_updated_footer": False})
    assert out["embeds"] == [{"title": "T"}]
    assert out["last_updated_footer"] is False


def test_check_limits_names_the_limit():
    with pytest.raises(PanelError, match="embed 2: description is 4097 characters; Discord allows 4096"):
        check_limits("", [{"title": "a"}, {"description": "x" * 4097}])
    with pytest.raises(PanelError, match="6000"):
        check_limits("", [{"description": "x" * 4000}, {"description": "x" * 2001}])
    with pytest.raises(PanelError, match="2000"):
        check_limits("x" * 2001, [])
    with pytest.raises(PanelError, match="10 embeds"):
        check_limits("", [{"title": "a"}] * 11)
    with pytest.raises(PanelError, match="25 fields"):
        check_limits("", [{"fields": [{"name": "n", "value": "v"}] * 26}])


def test_check_limits_other_fields_and_ok():
    with pytest.raises(PanelError, match="embed 1: title is 257"):
        check_limits(None, [{"title": "x" * 257}])
    with pytest.raises(PanelError, match="embed 1: field 1 value is 1025"):
        check_limits(None, [{"fields": [{"name": "n", "value": "x" * 1025}]}])
    with pytest.raises(PanelError, match="embed 1: footer is 2049"):
        check_limits(None, [{"footer": {"text": "x" * 2049}}])
    with pytest.raises(PanelError, match="embed 1: author name is 257"):
        check_limits(None, [{"author": {"name": "x" * 257}}])
    check_limits("x" * 2000, [{"description": "x" * 4096, "footer": {"text": "f"}}])


@pytest.mark.parametrize("bad", ["", "../x.png", "/abs.png", "abc.png",
                                 "0123456789abcdef0123456789abcdef.png\n",
                                 "../0123456789abcdef0123456789abcdef.png"])
def test_asset_names_are_restricted(bad):
    with pytest.raises(PanelError, match="embed 3: image asset"):
        normalise_embed({"title": "T", "image": {"asset": bad}}, 2)
    with pytest.raises(PanelError, match="author icon asset"):
        normalise_embed({"author": {"name": "n", "icon": {"asset": bad}}}, 0)

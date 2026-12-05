import pytest

from axitools.panels.assets import AssetStore, fetch_image, sniff_ext
from axitools.panels.model import PanelError

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32
PUBLIC = lambda h: ["93.184.216.34"]  # noqa: E731


@pytest.mark.asyncio
async def test_fetch_ok(mock_aioresponse):
    mock_aioresponse.get("https://cdn.example/a.png", body=PNG)
    assert await fetch_image("https://cdn.example/a.png", resolve=PUBLIC) == PNG


@pytest.mark.asyncio
async def test_fetch_async_resolver(mock_aioresponse):
    async def resolve(host):
        return ["93.184.216.34"]
    mock_aioresponse.get("https://cdn.example/a.png", body=PNG)
    assert await fetch_image("https://cdn.example/a.png", resolve=resolve) == PNG


@pytest.mark.asyncio
@pytest.mark.parametrize("addr", ["127.0.0.1", "10.0.0.5", "169.254.169.254", "::1", "192.168.1.2", "0.0.0.0", "224.0.0.1"])
async def test_fetch_refuses_private(addr):
    with pytest.raises(PanelError, match="not allowed") as e:
        await fetch_image("http://internal.example/a.png", resolve=lambda h: [addr])
    assert "http://internal.example/a.png" in str(e.value)


@pytest.mark.asyncio
async def test_fetch_refuses_if_any_address_private():
    with pytest.raises(PanelError, match="not allowed"):
        await fetch_image("http://x.example/a.png", resolve=lambda h: ["93.184.216.34", "127.0.0.1"])


@pytest.mark.asyncio
@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://x.example/a.png", "http:///a.png"])
async def test_fetch_refuses_scheme(url):
    with pytest.raises(PanelError):
        await fetch_image(url)


@pytest.mark.asyncio
async def test_fetch_refuses_redirect(mock_aioresponse):
    mock_aioresponse.get("https://cdn.example/a.png", status=302, headers={"Location": "http://127.0.0.1/"})
    with pytest.raises(PanelError, match="redirects"):
        await fetch_image("https://cdn.example/a.png", resolve=PUBLIC)


@pytest.mark.asyncio
async def test_fetch_refuses_http_error(mock_aioresponse):
    mock_aioresponse.get("https://cdn.example/a.png", status=404)
    with pytest.raises(PanelError, match=r"HTTP 404"):
        await fetch_image("https://cdn.example/a.png", resolve=PUBLIC)


@pytest.mark.asyncio
async def test_fetch_refuses_too_big(mock_aioresponse):
    mock_aioresponse.get("https://cdn.example/a.png", body=PNG + b"0" * (8 * 1024 * 1024))
    with pytest.raises(PanelError, match="8 MB"):
        await fetch_image("https://cdn.example/a.png", resolve=PUBLIC)


def test_sniff_rejects_html():
    with pytest.raises(PanelError):
        sniff_ext(b"<html>")


def test_sniff_types():
    assert sniff_ext(PNG) == "png"
    assert sniff_ext(b"\xff\xd8\xff\xe0" + b"0" * 8) == "jpg"
    assert sniff_ext(b"GIF87a" + b"0") == "gif"
    assert sniff_ext(b"RIFF" + b"0000" + b"WEBP" + b"0") == "webp"


def test_store_dedupes_and_gc(tmp_path):
    store = AssetStore(tmp_path)
    a = store.save(PNG)
    assert store.save(PNG) == a and a.endswith(".png")
    b = store.save(b"GIF89a" + b"1" * 10)
    assert store.size(a) == len(PNG)
    store.gc({a})
    assert store.exists(a) and not store.exists(b)


def test_store_gc_leaves_no_temp_files(tmp_path):
    store = AssetStore(tmp_path)
    store.save(PNG)
    assert [p.name for p in tmp_path.iterdir()] == [store.save(PNG)]


def test_store_gc_keeps_in_flight_temp_files(tmp_path):
    store = AssetStore(tmp_path)
    tmp = tmp_path / ".tmp-abc123"
    tmp.write_bytes(b"partial")
    stale = store.save(PNG)
    store.gc(set())
    assert tmp.exists() and not store.exists(stale)


@pytest.mark.parametrize("name", [
    "../panels.json", "a.png", "0" * 32 + ".svg", "0" * 32 + ".png\n", "0" * 31 + ".png",
    "../" + "0" * 32 + ".png", "A" * 32 + ".png",
])
def test_store_path_blocks_bad_names(tmp_path, name):
    with pytest.raises(PanelError):
        AssetStore(tmp_path).path(name)
    with pytest.raises(PanelError):
        AssetStore(tmp_path).exists(name)


@pytest.mark.asyncio
async def test_fetch_pins_connection_to_vetted_addresses(mock_aioresponse):
    import aiohttp
    seen = {}

    def factory(**kwargs):
        seen.update(kwargs)
        return aiohttp.ClientSession(**kwargs)

    mock_aioresponse.get("https://cdn.example/a.png", body=PNG)
    await fetch_image("https://cdn.example/a.png", resolve=PUBLIC, session_factory=factory)
    resolver = seen["connector"]._resolver
    found = await resolver.resolve("cdn.example", 443)
    assert [r["host"] for r in found] == ["93.184.216.34"]
    assert found[0]["hostname"] == "cdn.example"
    with pytest.raises(OSError):
        await resolver.resolve("evil.example", 443)


@pytest.mark.asyncio
async def test_pinned_resolver_never_does_its_own_lookup():
    from axitools.panels.assets import _PinnedResolver
    r = _PinnedResolver("Cdn.Example", ["93.184.216.34", "2606:2800::1", "93.184.216.34"])
    found = await r.resolve("cdn.example", 80)
    assert [x["host"] for x in found] == ["93.184.216.34", "2606:2800::1"]


@pytest.mark.asyncio
async def test_fetch_bad_url_is_panel_error():
    with pytest.raises(PanelError):
        await fetch_image("http://[::1/a.png")


@pytest.mark.parametrize("addr", ["100.64.0.1", "100.100.1.1", "::ffff:100.64.0.1"])
def test_blocked_covers_cgnat(addr):
    from axitools.panels.assets import _blocked
    assert _blocked(addr)


def test_blocked_allows_public():
    from axitools.panels.assets import _blocked
    assert not _blocked("93.184.216.34")

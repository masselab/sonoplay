from sonoplay.dlna.xml import unescape_xml


def test_unescape_lt_gt():
    assert unescape_xml(b"&lt;a&gt;") == "<a>"


def test_unescape_amp():
    assert "Tom & Jerry" == unescape_xml(b"Tom &amp; Jerry")


def test_unescape_apos():
    assert "it's" == unescape_xml(b"it&apos;s")


def test_unescape_quot():
    assert 'say "hi"' == unescape_xml(b"say &quot;hi&quot;")


def test_unescape_all_entities():
    raw = b"&lt;a href=&quot;x&quot;&gt;R&amp;D&apos;s&lt;/a&gt;"
    assert '<a href="x">R&D\'s</a>' == unescape_xml(raw)

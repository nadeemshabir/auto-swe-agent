from headers import attachment_filename, parse_header


def test_content_type():
    assert parse_header("text/plain; charset=utf-8") == ("text/plain", {"charset": "utf-8"})


def test_quoted_filename():
    assert attachment_filename('attachment; filename="report.pdf"') == "report.pdf"


def test_inline_content_has_no_filename():
    assert attachment_filename('inline; filename="logo.png"') is None

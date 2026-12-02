from songbirdapi.filenames import content_disposition


def test_the_ascii_name_cannot_break_out_of_its_quotes():
    header = content_disposition("a\uff02\uff1b x\uff1d\uff3c\uff0f\u2025.zip")
    ascii_part = header.split('filename="', 1)[1].split('"; filename*=', 1)[0]
    for bad in ('"', ";", "=", "\\", "/", ".."):
        assert bad not in ascii_part, header
    assert header.count('"') == 2

"""The merge script's pairs file."""

import pytest

from songbirdapi.scripts import merge_albums


def test_a_pair_file_line_that_is_no_pair_is_refused():
    with pytest.raises(ValueError, match="line 1"):
        merge_albums.read_pairs("only-one-id")


def test_comments_and_blank_lines_are_skipped():
    assert merge_albums.read_pairs("# x\n\na b\n") == [("a", "b")]

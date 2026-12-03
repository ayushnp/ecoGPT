import pytest

def test_acceptance():
    from more_itertools import all_equal
    assert all_equal('AaaA',key=str.casefold)
    assert not all_equal('aaab')
    assert all_equal([])
    assert all_equal([1,2,3],key=lambda x:x<10)

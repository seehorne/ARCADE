import copy

from tinydb import utils
from tinydb.utils import flatten


def test_flat_doc_unchanged():
    assert flatten({'a': 1, 'b': 'x'}) == {'a': 1, 'b': 'x'}


def test_nested():
    assert flatten({'a': {'b': 1, 'c': {'d': 2}}, 'e': 3}) == {
        'a.b': 1, 'a.c.d': 2, 'e': 3,
    }


def test_custom_sep():
    assert flatten({'a': {'b': 1}}, sep='/') == {'a/b': 1}


def test_lists_are_leaves():
    assert flatten({'a': [1, {'b': 2}], 't': (1, 2)}) == {
        'a': [1, {'b': 2}], 't': (1, 2),
    }


def test_empty():
    assert flatten({}) == {}
    assert flatten({'a': {}}) == {'a': {}}


def test_non_str_keys():
    assert flatten({1: {2: 'x'}}) == {'1.2': 'x'}


def test_order_is_depth_first():
    assert list(flatten({'z': {'y': 1, 'x': 2}, 'a': 3})) == ['z.y', 'z.x', 'a']


def test_input_not_mutated():
    doc = {'a': {'b': {'c': 1}}}
    before = copy.deepcopy(doc)
    flatten(doc)
    assert doc == before


def test_exported():
    assert 'flatten' in utils.__all__

"""The key format: pulse_key_, 8 shown and 32 secret base62 characters, then the
base62 CRC32 of everything before it."""

import hashlib
import re

from hypothesis import given
from hypothesis import strategies as st

from apikeys import keys

KEY = re.compile(r"pulse_key_[0-9A-Za-z]{46}")


def test_a_generated_key_has_the_format_and_its_own_checksum():
    key = keys.generate()

    assert KEY.fullmatch(key)
    assert key[-6:] == keys.checksum(key[:-6])
    assert keys.is_well_formed(key)


def test_the_checksum_is_the_crc32_in_base62_most_significant_digit_first():
    """Fixed values: the alphabet's order and the padding are part of the format."""
    assert keys.checksum("") == "000000"
    assert keys.checksum("pulse_key_") == "3EEfXa"
    assert keys.checksum("pulse_key_" + "A" * 40) == "0SpCTO"


BODIES = st.text(alphabet=keys.ALPHABET, min_size=40, max_size=40)


@given(BODIES, st.data())
def test_changing_any_one_character_breaks_the_key(body, data):
    key = keys.PREFIX + body + keys.checksum(keys.PREFIX + body)
    assert keys.is_well_formed(key)
    position = data.draw(st.integers(min_value=0, max_value=len(key) - 1))
    other = data.draw(
        st.sampled_from(keys.ALPHABET + "_").filter(lambda c: c != key[position])
    )
    changed = key[:position] + other + key[position + 1 :]

    assert not keys.is_well_formed(changed)


def test_other_shapes_are_not_keys():
    key = keys.generate()

    assert not keys.is_well_formed(key[:-1])
    assert not keys.is_well_formed(key + "0")
    assert not keys.is_well_formed("pulse_pat_" + key[10:])
    assert not keys.is_well_formed(" " + key)
    assert not keys.is_well_formed(key.replace(key[12], "é", 1))


def test_the_hash_is_the_hex_sha256_and_the_prefix_the_eight_shown_characters():
    key = keys.generate()

    assert keys.hash_of(key) == hashlib.sha256(key.encode()).hexdigest()
    assert keys.prefix_of(key) == key[10:18]


def test_keys_do_not_repeat():
    made = [keys.generate() for _ in range(1000)]

    assert len({keys.prefix_of(key) for key in made}) == 1000
    assert len({keys.hash_of(key) for key in made}) == 1000

"""OpenTruck - positional pattern matching shared by the VIN and PIN tables.

One implementation of the key syntax both identifier systems use: '*' any
character, '[ABC]' / '[A-C]' a character set, anything else a
literal, matched positionally over the identifier from
character 4 on. Holds no identifier data.
"""
from __future__ import annotations

def class_chars(body: str) -> set[str]:
    """Characters in a vPIC key class body, e.g. 'FWX' or 'A-C1'."""
    chars: set[str] = set()
    i = 0
    while i < len(body):
        if i + 2 < len(body) and body[i + 1] == "-":
            chars.update(chr(c) for c in range(ord(body[i].upper()),
                                               ord(body[i + 2].upper()) + 1))
            i += 3
        else:
            chars.add(body[i].upper())
            i += 1
    return chars


def keys_match(keys: str, tail: str) -> bool:
    """Does the vPIC key pattern match the VIN tail (position 4 onward)?

    Keys are positional: '*' = any character, '[ABC]' / '[A-C]' = a character
    set, anything else = a literal. (vPIC's own matcher uses the same
    syntax; e.g. key '*[FWX]75' matched the F-750 VIN 3FRPF75A...)
    """
    k = p = 0
    while k < len(keys):
        if p >= len(tail):
            return False
        ch = keys[k]
        if ch == "*":
            k += 1
            p += 1
        elif ch == "[":
            end = keys.find("]", k)
            if end < 0:
                return False
            if tail[p].upper() not in class_chars(keys[k + 1:end]):
                return False
            k = end + 1
            p += 1
        else:
            if tail[p].upper() != ch.upper():
                return False
            k += 1
            p += 1
    return True



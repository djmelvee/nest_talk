"""Minimal protobuf wire encoding for the few Google Home messages we use."""

from collections.abc import Iterator


class WireError(ValueError):
    """The message is not valid protobuf."""


def _varint(value: int) -> bytes:
    out = bytearray()
    while value > 0x7F:
        out.append(value & 0x7F | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def field(number: int, value: str | bytes | int) -> bytes:
    """Encode one field. Strings and bytes are length-delimited, ints varints."""
    if isinstance(value, int):
        return _varint(number << 3) + _varint(value)
    data = value.encode() if isinstance(value, str) else value
    return _varint(number << 3 | 2) + _varint(len(data)) + data


def _read_varint(data: bytes, pos: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        if pos >= len(data) or shift > 63:
            raise WireError("truncated varint")
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7


def _fields(data: bytes) -> Iterator[tuple[int, int | bytes]]:
    pos = 0
    while pos < len(data):
        key, pos = _read_varint(data, pos)
        number, wire_type = key >> 3, key & 7
        value: int | bytes
        if wire_type == 0:
            value, pos = _read_varint(data, pos)
        else:
            if wire_type == 2:
                size, pos = _read_varint(data, pos)
            elif wire_type == 1:
                size = 8
            elif wire_type == 5:
                size = 4
            else:
                raise WireError(f"unsupported wire type {wire_type}")
            if pos + size > len(data):
                raise WireError("truncated field")
            value = data[pos : pos + size]
            pos += size
        yield number, value


class Message:
    """Decoded message with access by field number."""

    def __init__(self, data: bytes = b"") -> None:
        """Decode the message."""
        self._values: dict[int, list[int | bytes]] = {}
        for number, value in _fields(data):
            self._values.setdefault(number, []).append(value)

    def text(self, number: int) -> str:
        """Return a string field, empty when absent."""
        value = self._values.get(number, [b""])[-1]
        return value.decode(errors="replace") if isinstance(value, bytes) else ""

    def number(self, number: int) -> int:
        """Return an integer field, 0 when absent."""
        value = self._values.get(number, [0])[-1]
        return value if isinstance(value, int) else 0

    def message(self, number: int) -> "Message":
        """Return a nested message, empty when absent."""
        value = self._values.get(number, [b""])[-1]
        return Message(value if isinstance(value, bytes) else b"")

    def messages(self, number: int) -> list["Message"]:
        """Return all values of a repeated message field."""
        return [
            Message(value)
            for value in self._values.get(number, [])
            if isinstance(value, bytes)
        ]

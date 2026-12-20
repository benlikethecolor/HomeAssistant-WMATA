"""Build small GTFS-Realtime TripUpdates feeds for tests (field numbers per the spec)."""


def _varint(number: int) -> bytes:
    out = bytearray()
    while True:
        byte, number = number & 0x7F, number >> 7
        out.append(byte | (0x80 if number else 0))
        if not number:
            return bytes(out)


def _field(number: int, value) -> bytes:
    if isinstance(value, int):
        return _varint(number << 3) + _varint(value)
    if isinstance(value, str):
        value = value.encode()
    return _varint(number << 3 | 2) + _varint(len(value)) + value


def stop(stop_id, arrival=None, departure=None, relationship=None) -> bytes:
    """A StopTimeUpdate; relationship 1 is SKIPPED and 2 is NO_DATA."""
    out = _field(4, stop_id)
    if arrival is not None:
        out += _field(2, _field(2, arrival))
    if departure is not None:
        out += _field(3, _field(2, departure))
    if relationship is not None:
        out += _field(5, relationship)
    return out


def trip(trip_id, route, stops, direction=None, vehicle=None, canceled=False):
    """A FeedEntity holding one TripUpdate."""
    descriptor = _field(1, trip_id) + _field(5, route)
    if direction is not None:
        descriptor += _field(6, direction)
    if canceled:
        descriptor += _field(4, 3)
    update = _field(1, descriptor)
    if vehicle is not None:
        update += _field(3, _field(1, vehicle))
    update += b"".join(_field(2, s) for s in stops)
    return _field(1, trip_id) + _field(3, update)


def feed(*entities: bytes) -> bytes:
    header = _field(1, _field(1, "2.0") + _field(3, 1765000000))
    return header + b"".join(_field(2, entity) for entity in entities)

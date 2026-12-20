from datetime import date

from .models import Record, Symbol


class Window(Record):
    span: int
    start: date
    points: float
    threshold: int
    hit: bool


class EventWatch(Record):
    symbol: Symbol
    benchmark: Symbol
    windows: list[Window]
    usable: int
    clues: list[str]
    up: int
    down: int
    required: int


class MoveScan(Record):
    session: date
    covered: int
    incomplete: int
    watches: list[EventWatch]

"""The map file that tools/build_assets.py writes."""

import json
import math
import re

import pytest

from app.main import STATIC_DIR

EUROPE = json.loads((STATIC_DIR / "europe.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("city", EUROPE["cities"])
def test_a_city_is_inside_its_country(city: str) -> None:
    place = EUROPE["cities"][city]
    outlines = _outlines(EUROPE["countries"][city.partition("/")[0]])
    # The coast is simplified, so a harbour can end up just off it.
    assert any(_inside(place, outline) or _distance(place, outline) < 1 for outline in outlines)


def _outlines(path: str) -> list[list[tuple[float, float]]]:
    outlines = []
    for start, steps in re.findall(r"M([^l]+)l([^z]+)z", path):
        x, y = _numbers(start)
        points = [(x, y)]
        numbers = _numbers(steps)
        for dx, dy in zip(numbers[::2], numbers[1::2], strict=True):
            x, y = x + dx, y + dy
            points.append((x, y))
        outlines.append(points)
    return outlines


def _numbers(text: str) -> list[float]:
    return [float(number) for number in re.findall(r"-?(?:\d+\.\d+|\.\d+|\d+)", text)]


def _sides(outline: list[tuple[float, float]]) -> zip:
    return zip(outline, outline[1:] + outline[:1], strict=True)


def _inside(point: list[float], outline: list[tuple[float, float]]) -> bool:
    x, y = point
    crossings = [
        (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1 for (x1, y1), (x2, y2) in _sides(outline)
    ]
    return sum(crossings) % 2 == 1


def _distance(point: list[float], outline: list[tuple[float, float]]) -> float:
    def to_side(start: tuple[float, float], end: tuple[float, float]) -> float:
        dx, dy = end[0] - start[0], end[1] - start[1]
        along = ((point[0] - start[0]) * dx + (point[1] - start[1]) * dy) / ((dx * dx + dy * dy) or 1)
        along = min(max(along, 0), 1)
        return math.dist(point, (start[0] + along * dx, start[1] + along * dy))

    return min(to_side(start, end) for start, end in _sides(outline))

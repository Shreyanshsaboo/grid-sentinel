"""Geometry helpers.

Everything here works in WGS-84 degrees but computes distances in metres using a
local equirectangular approximation. Over a single subdivision (a few km across)
the error versus proper haversine is well under 0.1%, and it is ~5x cheaper,
which matters because topology inference calls it O(n * k) times per DT.
"""

from __future__ import annotations

import math

EARTH_R = 6_371_000.0


def metres_per_degree(lat_deg: float) -> tuple[float, float]:
    """Metres per degree of latitude and longitude at a given latitude."""
    lat_rad = math.radians(lat_deg)
    m_per_deg_lat = 111_132.92 - 559.82 * math.cos(2 * lat_rad) + 1.175 * math.cos(4 * lat_rad)
    m_per_deg_lon = 111_412.84 * math.cos(lat_rad) - 93.5 * math.cos(3 * lat_rad)
    return m_per_deg_lat, m_per_deg_lon


def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Planar distance in metres. Accurate to <0.1% over a city subdivision."""
    mlat, mlon = metres_per_degree((lat1 + lat2) / 2.0)
    dy = (lat2 - lat1) * mlat
    dx = (lon2 - lon1) * mlon
    return math.hypot(dx, dy)


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Exact great-circle distance. Used only in tests to validate `distance_m`."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_R * math.asin(math.sqrt(a))


def bearing_vector(lat1: float, lon1: float, lat2: float, lon2: float) -> tuple[float, float]:
    """Unit vector from point 1 to point 2 in local metre space (east, north)."""
    mlat, mlon = metres_per_degree((lat1 + lat2) / 2.0)
    dx = (lon2 - lon1) * mlon
    dy = (lat2 - lat1) * mlat
    n = math.hypot(dx, dy)
    if n == 0:
        return (0.0, 0.0)
    return (dx / n, dy / n)


def cos_turn(prev: tuple[float, float], nxt: tuple[float, float]) -> float:
    """Cosine of the angle between two unit direction vectors. 1.0 = straight on."""
    if prev == (0.0, 0.0) or nxt == (0.0, 0.0):
        return 1.0
    return max(-1.0, min(1.0, prev[0] * nxt[0] + prev[1] * nxt[1]))


def midpoint(lat1: float, lon1: float, lat2: float, lon2: float) -> tuple[float, float]:
    return ((lat1 + lat2) / 2.0, (lon1 + lon2) / 2.0)


def centroid(points: list[tuple[float, float]]) -> tuple[float, float]:
    if not points:
        raise ValueError("centroid of empty set")
    return (
        sum(p[0] for p in points) / len(points),
        sum(p[1] for p in points) / len(points),
    )


def bbox(points: list[tuple[float, float]]) -> tuple[float, float, float, float]:
    lats = [p[0] for p in points]
    lons = [p[1] for p in points]
    return (min(lats), min(lons), max(lats), max(lons))


class SpatialGrid:
    """Uniform grid index for k-nearest-neighbour queries.

    A KD-tree would be marginally faster asymptotically, but poles in a
    subdivision are near-uniformly distributed along streets, so a grid with a
    cell size close to the typical pole spacing gives O(1) neighbour lookup with
    a fraction of the code and no dependency on scipy.
    """

    def __init__(self, points: dict[str, tuple[float, float]], cell_m: float = 120.0):
        self.points = points
        self.cell_m = cell_m
        if points:
            any_lat = next(iter(points.values()))[0]
        else:
            any_lat = 12.95
        self.mlat, self.mlon = metres_per_degree(any_lat)
        self.dlat = cell_m / self.mlat
        self.dlon = cell_m / self.mlon
        self.cells: dict[tuple[int, int], list[str]] = {}
        for pid, (lat, lon) in points.items():
            self.cells.setdefault(self._cell(lat, lon), []).append(pid)

    def _cell(self, lat: float, lon: float) -> tuple[int, int]:
        return (int(math.floor(lat / self.dlat)), int(math.floor(lon / self.dlon)))

    def neighbours(self, lat: float, lon: float, k: int = 8, max_m: float = 400.0) -> list[tuple[str, float]]:
        """Return up to k nearest point ids with their distance in metres."""
        ci, cj = self._cell(lat, lon)
        rings = max(1, int(math.ceil(max_m / self.cell_m)))
        cand: list[tuple[str, float]] = []
        for di in range(-rings, rings + 1):
            for dj in range(-rings, rings + 1):
                for pid in self.cells.get((ci + di, cj + dj), ()):
                    plat, plon = self.points[pid]
                    d = distance_m(lat, lon, plat, plon)
                    if d <= max_m:
                        cand.append((pid, d))
        cand.sort(key=lambda t: t[1])
        return cand[:k]

    def nearest(self, lat: float, lon: float, exclude: set[str] | None = None) -> tuple[str, float] | None:
        """Nearest point, expanding the search radius until something is found."""
        exclude = exclude or set()
        radius = self.cell_m
        while radius <= 20_000:
            for pid, d in self.neighbours(lat, lon, k=32, max_m=radius):
                if pid not in exclude:
                    return (pid, d)
            radius *= 3
        return None

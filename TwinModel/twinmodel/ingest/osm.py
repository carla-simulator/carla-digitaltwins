"""Overpass download (disk cached) and OSM element parsing.

``fetch_overpass(bbox_swne, cache_dir)`` returns the raw Overpass JSON (``{"elements": [...]}``),
``parse_osm(json)`` turns it into an :class:`OsmData` with plain dict/list containers so the
lane graph builder never has to touch the raw element list.
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import requests

log = logging.getLogger("twinmodel.ingest.osm")

OVERPASS_URL = "https://overpass-api.de/api/interpreter"
_USER_AGENT = "twinmodel/0.1 (carla-digitaltwins spike)"


# --------------------------------------------------------------------------- containers

@dataclass
class OsmNode:
    id: int
    lat: float
    lon: float
    tags: dict[str, str] = field(default_factory=dict)


@dataclass
class OsmWay:
    id: int
    nodes: list[int]
    tags: dict[str, str] = field(default_factory=dict)


@dataclass
class OsmMember:
    type: str  # node | way | relation
    ref: int
    role: str = ""


@dataclass
class OsmRelation:
    id: int
    members: list[OsmMember]
    tags: dict[str, str] = field(default_factory=dict)


@dataclass
class OsmData:
    nodes: dict[int, OsmNode] = field(default_factory=dict)
    ways: list[OsmWay] = field(default_factory=list)
    relations: list[OsmRelation] = field(default_factory=list)
    bbox_swne: Optional[tuple[float, float, float, float]] = None
    _way_idx: dict[int, int] = field(default_factory=dict, init=False, repr=False, compare=False)

    # -- convenience lookups
    def way(self, way_id: int) -> OsmWay:
        idx = self._way_idx.get(way_id)
        if idx is not None and idx < len(self.ways):
            w = self.ways[idx]
            if w.id == way_id:
                return w
        self._way_idx = {w.id: i for i, w in enumerate(self.ways)}
        idx = self._way_idx.get(way_id)
        if idx is not None:
            return self.ways[idx]
        raise KeyError(way_id)

    def ways_with(self, key: str) -> list[OsmWay]:
        return [w for w in self.ways if key in w.tags]

    def relations_with(self, key: str, value: Optional[str] = None) -> list[OsmRelation]:
        return [r for r in self.relations
                if key in r.tags and (value is None or r.tags[key] == value)]

    def way_coords(self, way: OsmWay) -> list[tuple[float, float]]:
        """(lon, lat) pairs for a way, skipping node refs missing from the download."""
        out = []
        for nid in way.nodes:
            n = self.nodes.get(nid)
            if n is not None:
                out.append((n.lon, n.lat))
        return out


# --------------------------------------------------------------------------- query

def overpass_query(bbox_swne: tuple[float, float, float, float]) -> str:
    """Overpass QL for everything the twin needs inside the bbox.

    Highway ways and their nodes, the point features we turn into signals/objects,
    buildings (ways + multipolygon relations), surface parking lots (``amenity=parking`` ways +
    relations, for ``parking`` surfaces), ``area:highway`` ways and turn-restriction
    relations. ``out body; >; out skel qt;`` recurses down to every referenced node.
    """
    s, w, n, e = bbox_swne
    bb = f"{s},{w},{n},{e}"
    return f"""[out:json][timeout:180];
(
  way["highway"]({bb});
  node["highway"~"^(crossing|traffic_signals|stop|give_way)$"]({bb});
  node["traffic_sign"]({bb});
  node["natural"="tree"]({bb});
  way["building"]({bb});
  relation["building"]({bb});
  way["amenity"="parking"]({bb});
  relation["amenity"="parking"]({bb});
  way["area:highway"]({bb});
  relation["type"="restriction"]({bb});
);
out body;
>;
out skel qt;
"""


def _cache_path(cache_dir: Path, bbox_swne: tuple[float, float, float, float]) -> Path:
    key = "_".join(f"{v:.5f}" for v in bbox_swne)
    digest = hashlib.sha1(overpass_query(bbox_swne).encode()).hexdigest()[:8]
    return cache_dir / f"overpass_{key}_{digest}.json"


def fetch_overpass(bbox_swne: tuple[float, float, float, float],
                   cache_dir: Path | str = "data",
                   url: str = OVERPASS_URL,
                   force: bool = False,
                   retries: int = 3) -> dict[str, Any]:
    """Download (or load from cache) the raw Overpass JSON for ``bbox_swne`` = (S, W, N, E)."""
    bbox_swne = tuple(float(v) for v in bbox_swne)  # type: ignore[assignment]
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = _cache_path(cache_dir, bbox_swne)
    if path.exists() and not force:
        log.info("overpass cache hit %s", path)
        return json.loads(path.read_text(encoding="utf-8"))

    query = overpass_query(bbox_swne)
    last_err: Optional[Exception] = None
    for attempt in range(retries):
        try:
            log.info("overpass fetch bbox=%s attempt %d", bbox_swne, attempt + 1)
            resp = requests.post(url, data={"data": query}, timeout=240,
                                 headers={"User-Agent": _USER_AGENT})
            if resp.status_code in (429, 504):
                raise RuntimeError(f"overpass busy: HTTP {resp.status_code}")
            resp.raise_for_status()
            data = resp.json()
            if "elements" not in data:
                raise RuntimeError(f"unexpected overpass payload: {list(data)[:5]}")
            data.setdefault("twinmodel", {})["bbox_swne"] = list(bbox_swne)
            path.write_text(json.dumps(data), encoding="utf-8")
            log.info("overpass: %d elements cached -> %s", len(data["elements"]), path)
            return data
        except Exception as exc:  # noqa: BLE001 - retry any transport error
            last_err = exc
            log.warning("overpass attempt %d failed: %s", attempt + 1, exc)
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"overpass fetch failed after {retries} attempts: {last_err}")


# --------------------------------------------------------------------------- parse

def parse_osm(data: dict[str, Any]) -> OsmData:
    """Raw Overpass JSON -> :class:`OsmData`.

    Elements can appear twice (once from ``out body`` with tags, once from ``out skel``);
    the tagged occurrence wins.
    """
    osm = OsmData()
    bb = (data.get("twinmodel") or {}).get("bbox_swne")
    if bb:
        osm.bbox_swne = tuple(bb)  # type: ignore[assignment]
    ways: dict[int, OsmWay] = {}
    rels: dict[int, OsmRelation] = {}
    for el in data.get("elements", []):
        t = el.get("type")
        tags = el.get("tags", {}) or {}
        if t == "node":
            prev = osm.nodes.get(el["id"])
            if prev is None or (tags and not prev.tags):
                osm.nodes[el["id"]] = OsmNode(el["id"], float(el["lat"]), float(el["lon"]), dict(tags))
        elif t == "way":
            prev = ways.get(el["id"])
            if prev is None or (tags and not prev.tags):
                ways[el["id"]] = OsmWay(el["id"], list(el.get("nodes", [])), dict(tags))
        elif t == "relation":
            prev = rels.get(el["id"])
            if prev is None or (tags and not prev.tags):
                members = [OsmMember(m["type"], int(m["ref"]), m.get("role", ""))
                           for m in el.get("members", [])]
                rels[el["id"]] = OsmRelation(el["id"], members, dict(tags))
    osm.ways = list(ways.values())
    osm.relations = list(rels.values())
    log.info("parsed osm: %d nodes, %d ways, %d relations",
             len(osm.nodes), len(osm.ways), len(osm.relations))
    return osm


def load_fixture(path: Path | str) -> OsmData:
    return parse_osm(json.loads(Path(path).read_text(encoding="utf-8")))


def read_osm_xml(path: Path | str) -> dict[str, Any]:
    """An OSM XML file -> the raw Overpass JSON shape :func:`parse_osm` reads."""
    import xml.etree.ElementTree as ET

    def tags(e) -> dict[str, str]:
        return {t.get("k"): t.get("v") for t in e.findall("tag")}

    def live(e) -> bool:
        # JOSM keeps deleted elements in a saved file as action="delete"; an OSM history or
        # change file marks them visible="false"
        return e.get("action") != "delete" and e.get("visible") != "false"

    root = ET.parse(str(path)).getroot()
    els: list[dict[str, Any]] = []
    for n in filter(live, root.findall("node")):
        els.append({"type": "node", "id": int(n.get("id")), "lat": float(n.get("lat")),
                    "lon": float(n.get("lon")), "tags": tags(n)})
    for w in filter(live, root.findall("way")):
        els.append({"type": "way", "id": int(w.get("id")), "tags": tags(w),
                    "nodes": [int(nd.get("ref")) for nd in w.findall("nd")]})
    for r in filter(live, root.findall("relation")):
        els.append({"type": "relation", "id": int(r.get("id")), "tags": tags(r),
                    "members": [{"type": m.get("type"), "ref": int(m.get("ref")),
                                 "role": m.get("role") or ""} for m in r.findall("member")]})
    return {"elements": els}


def replace_roads(raw: dict[str, Any], roads: dict[str, Any]) -> dict[str, Any]:
    """``raw`` with its ``highway=*`` and ``area:highway=*`` elements replaced by those of ``roads`` (a local
    road network, :func:`read_osm_xml`); everything else (buildings, trees, land use) is
    kept. The local elements are renumbered -1, -2, ... per element type so they cannot collide
    with OSM's (positive) ids, nor with each other: a file holding both ``5`` and ``-5`` (JOSM
    gives new elements negative ids) keeps them apart.

    A ``highway``-tagged OSM node that a kept way or relation still references (a kerb line
    through a crossing node, say) stays, without its road tags: dropping it would cut a vertex
    out of that way, and keeping its tags would put e.g. a signal on the replaced roads."""
    road_keys = {"highway", "area:highway"}

    def is_road(e) -> bool:
        return e.get("type") in ("node", "way", "relation") and bool(road_keys & set(e.get("tags") or {}))

    kept = [e for e in raw.get("elements", []) if not is_road(e)]
    used = {n for e in kept if e.get("type") == "way" for n in e.get("nodes", [])}
    used |= {m["ref"] for e in kept if e.get("type") == "relation"
             for m in e.get("members", []) if m.get("type") == "node"}
    kept += [{**e, "tags": {k: v for k, v in e["tags"].items() if k not in road_keys}}
             for e in raw.get("elements", [])
             if e.get("type") == "node" and is_road(e) and e["id"] in used]
    ids: dict[tuple[str, int], int] = {}
    counters = {"node": 0, "way": 0, "relation": 0}

    def new_id(kind: str, old: int) -> int:
        key = (kind, old)
        if key not in ids:
            counters[kind] = counters.get(kind, 0) + 1
            ids[key] = -counters[kind]
        return ids[key]

    for e in roads["elements"]:   # elements first, so their ids follow file order
        new_id(e["type"], e["id"])
    for e in roads["elements"]:
        e = {**e, "id": new_id(e["type"], e["id"])}
        if e["type"] == "way":
            e["nodes"] = [new_id("node", n) for n in e["nodes"]]
        elif e["type"] == "relation":
            e["members"] = [{**m, "ref": new_id(m["type"], m["ref"])} for m in e["members"]]
        kept.append(e)
    return {**raw, "elements": kept}


def has_highways(roads: dict[str, Any]) -> bool:
    """Whether a local road file holds any ``highway=*`` way. A Lanelet2 map as Autoware writes
    it does not (its ways are ``type=line_thin`` lane borders): it must be converted to OSM
    highways first, or ``replace_roads`` would remove OSM's roads and add none."""
    return any(e["type"] == "way" and "highway" in (e.get("tags") or {}) for e in roads["elements"])


def osm_xml_bbox(roads: dict[str, Any], margin_deg: float = 0.0002) -> tuple[float, float, float, float]:
    """(S, W, N, E) of a local road network, ``margin_deg`` (~20 m) outside its extent. The file
    is the whole network, so no road of it is clipped: a bbox inside the extent cut away every
    stretch that runs near the edge (a road bending outward lost its middle and was left as
    disconnected stubs)."""
    lat = [e["lat"] for e in roads["elements"] if e["type"] == "node"]
    lon = [e["lon"] for e in roads["elements"] if e["type"] == "node"]
    return (min(lat) - margin_deg, min(lon) - margin_deg, max(lat) + margin_deg, max(lon) + margin_deg)


# --------------------------------------------------------------------------- region helpers

COUNTRY_QUERY = ('[out:json][timeout:60];is_in({lat:.6f},{lon:.6f})->.a;'
                 'area.a["admin_level"="2"]["ISO3166-1"];out tags;')


def _country_cache_path(cache_dir: Path, lat: float, lon: float) -> Path:
    return cache_dir / f"country_{lat:.4f}_{lon:.4f}.json"


def country_for_bbox(bbox_swne: tuple[float, float, float, float],
                     cache_dir: Path | str = "data",
                     url: str = OVERPASS_URL,
                     retries: int = 2,
                     retry_sleep: float = 3.0) -> Optional[str]:
    """ISO 3166-1 alpha-2 code of the country containing the bbox centre, via Overpass
    ``is_in`` (``area["admin_level"="2"]["ISO3166-1"]``). Cached as
    ``<cache_dir>/country_<lat>_<lon>.json``; returns ``None`` (never raises) when Overpass is
    unreachable or the point is in no admin_level=2 area (open sea)."""
    s, w, n, e = (float(v) for v in bbox_swne)
    lat, lon = (s + n) / 2.0, (w + e) / 2.0
    cache_dir = Path(cache_dir)
    path = _country_cache_path(cache_dir, lat, lon)
    if path.exists():
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
            log.info("country cache hit %s -> %s", path, d.get("iso2"))
            return d.get("iso2")
        except Exception as exc:  # noqa: BLE001
            log.warning("country cache %s unreadable (%s); re-querying", path, exc)

    query = COUNTRY_QUERY.format(lat=lat, lon=lon)
    for attempt in range(max(1, retries)):
        try:
            resp = requests.post(url, data={"data": query}, timeout=90,
                                 headers={"User-Agent": _USER_AGENT})
            if resp.status_code in (429, 504):
                raise RuntimeError(f"overpass busy: HTTP {resp.status_code}")
            resp.raise_for_status()
            data = resp.json()
            iso2, name = None, None
            for el in data.get("elements", []):
                tags = el.get("tags", {}) or {}
                code = tags.get("ISO3166-1:alpha2") or tags.get("ISO3166-1")
                if code:
                    iso2, name = code.strip().upper()[:2], tags.get("name:en") or tags.get("name")
                    break
            if iso2 is None:
                log.warning("country: no admin_level=2 area contains (%.5f, %.5f)", lat, lon)
                return None
            try:
                cache_dir.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps({"iso2": iso2, "name": name, "lat": lat, "lon": lon}), encoding="utf-8")
            except Exception as exc:  # noqa: BLE001
                log.warning("country: could not write cache %s (%s)", path, exc)
            log.info("country for (%.5f, %.5f): %s (%s)", lat, lon, iso2, name)
            return iso2
        except Exception as exc:  # noqa: BLE001
            log.warning("country lookup attempt %d failed: %s", attempt + 1, exc)
            if attempt + 1 < retries and retry_sleep > 0:
                time.sleep(retry_sleep * (attempt + 1))
    log.warning("country: Overpass unreachable; region unknown")
    return None


def building_footprints(osm: OsmData, frame) -> list:
    """Shapely polygons (model space) of every ``building=*`` way and multipolygon relation
    in ``osm`` (subtracting inner courtyard rings); invalid rings are repaired; failures skipped."""
    from shapely.geometry import Polygon
    from shapely.ops import unary_union
    from shapely.validation import make_valid

    ways_by_id = {w.id: w for w in osm.ways}
    polys = []

    def way_poly(way: OsmWay):
        coords = osm.way_coords(way)
        if len(coords) < 4 or coords[0] != coords[-1]:
            if len(coords) >= 3 and coords[0] != coords[-1]:
                coords = coords + [coords[0]]
            else:
                return None
        lon, lat = zip(*coords)
        x, y = frame.to_local(lon, lat)
        try:
            p = Polygon(zip(x.tolist(), y.tolist()))
            if not p.is_valid:
                p = make_valid(p)
            return p if not p.is_empty else None
        except Exception:  # noqa: BLE001 - degenerate ring
            return None

    rel_member_ways: set[int] = set()
    for r in osm.relations:
        if "building" not in r.tags or r.tags["building"] == "no":
            continue
        outers = []
        inners = []
        for m in r.members:
            if m.type != "way":
                continue
            rel_member_ways.add(m.ref)
            w = ways_by_id.get(m.ref)
            if w is None:
                continue
            p = way_poly(w)
            if p is None:
                continue
            if m.role == "inner":
                inners.append(p)
            elif m.role in ("outer", ""):
                outers.append(p)
        if outers:
            geom = unary_union(outers)
            if inners:
                geom = geom.difference(unary_union(inners))
            if not geom.is_empty:
                polys.append(geom)
    for w in osm.ways:
        if w.id in rel_member_ways:
            continue
        if "building" in w.tags and w.tags["building"] != "no":
            p = way_poly(w)
            if p is not None:
                polys.append(p)
    return polys


def bbox_polygon(frame, bbox_swne: tuple[float, float, float, float]):
    """The WGS84 bbox as a model-space shapely polygon (4 corners projected)."""
    from shapely.geometry import Polygon
    s, w, n, e = bbox_swne
    lon = [w, e, e, w]
    lat = [s, s, n, n]
    x, y = frame.to_local(lon, lat)
    return Polygon(zip(x.tolist(), y.tolist()))


def building_coverage(osm: OsmData, frame, bbox_swne: tuple[float, float, float, float]) -> float:
    """Building footprint area / bbox area in model space (0..1), a quick shapely union of every
    building way / multipolygon outer ring clipped to the bbox. Used to pick urban vs suburban
    profiles for US bboxes (``profiles.choose_for_country``)."""
    from shapely.ops import unary_union
    clip = bbox_polygon(frame, bbox_swne)
    if clip.area <= 0:
        return 0.0
    polys = building_footprints(osm, frame)
    if not polys:
        return 0.0
    union = unary_union(polys)
    if not union.is_valid:
        union = union.buffer(0)
    cov = union.intersection(clip).area / clip.area
    log.info("building coverage: %d footprints, %.1f%% of the bbox", len(polys), 100 * cov)
    return float(min(max(cov, 0.0), 1.0))

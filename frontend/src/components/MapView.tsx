import type { Layer, PickingInfo } from "@deck.gl/core";
import { MapboxOverlay } from "@deck.gl/mapbox";
import maplibregl, { StyleSpecification } from "maplibre-gl";
import { useEffect, useRef } from "react";

// Basemap: self-hosted Mapbox Vector Tiles of every ORN road segment, served by the API from PostGIS
// (/tiles/roads/{z}/{x}/{y}.pbf) — no external dependency. An OpenStreetMap raster underlay is optional
// (off by default) because it is an external request; VITE_BASEMAP_TILES can point it at your own server.
const OSM = import.meta.env.VITE_BASEMAP_TILES ?? "https://tile.openstreetmap.org/{z}/{x}/{y}.png";
const TILES = `${location.origin}/api/tiles/roads/{z}/{x}/{y}.pbf`;

const roadLayer = (id: string, classes: string[], color: string, width: [number, number, number, number], minzoom = 0) => ({
  id, type: "line" as const, source: "orn", "source-layer": "roads", minzoom,
  filter: ["in", ["get", "road_class"], ["literal", classes]] as never,
  layout: { "line-cap": "round" as const, "line-join": "round" as const },
  paint: {
    "line-color": color,
    "line-width": ["interpolate", ["linear"], ["zoom"], width[0], width[1], width[2], width[3]] as never,
  },
});

const STYLE: StyleSpecification = {
  version: 8,
  sources: {
    osm: { type: "raster", tiles: [OSM], tileSize: 256, maxzoom: 19, attribution: "© OpenStreetMap contributors" },
    orn: { type: "vector", tiles: [TILES], minzoom: 5, maxzoom: 15, attribution: "Roads: Ontario Road Network (Open Government Licence – Ontario)" },
  },
  layers: [
    { id: "bg", type: "background", paint: { "background-color": "#0b1220" } },
    { id: "osm", type: "raster", source: "osm", layout: { visibility: "none" },
      paint: { "raster-opacity": 0.5, "raster-saturation": -0.9, "raster-brightness-max": 0.55 } },
    roadLayer("roads-local", ["Local / Street", "Local / Strata", "Local / Unknown", "Alleyway / Laneway", "Service", "Resource / Recreation"],
      "#1e293b", [12, 0.4, 16, 2.5], 12),
    roadLayer("roads-collector", ["Collector"], "#334155", [11, 0.5, 16, 3], 11),
    roadLayer("roads-arterial", ["Arterial", "Rapid Transit"], "#475569", [9, 0.5, 16, 4], 9),
    roadLayer("roads-ramp", ["Ramp"], "#64748b", [9, 0.4, 16, 3], 9),
    roadLayer("roads-highway", ["Expressway / Highway"], "#64748b", [5, 0.6, 16, 5]),
    roadLayer("roads-freeway", ["Freeway"], "#94a3b8", [5, 0.9, 16, 6]),
  ],
};

interface Props {
  layers: Layer[];
  osm: boolean;
  bounds: [number, number, number, number] | null;
  flyTo: { lon: number; lat: number; zoom: number; key: number } | null;
  getTooltip: (info: PickingInfo) => string | null;
  onView?: (v: { zoom: number; lat: number }) => void;
  onClick?: (lon: number, lat: number) => void;
}

export default function MapView({ layers, osm, bounds, flyTo, getTooltip, onView, onClick }: Props) {
  const host = useRef<HTMLDivElement>(null);
  const map = useRef<maplibregl.Map | null>(null);
  const overlay = useRef<MapboxOverlay | null>(null);
  const tipRef = useRef(getTooltip);
  tipRef.current = getTooltip;
  const viewRef = useRef(onView);
  viewRef.current = onView;
  const clickRef = useRef(onClick);
  clickRef.current = onClick;

  useEffect(() => {
    const m = new maplibregl.Map({ container: host.current!, style: STYLE, center: [-81.0, 43.1], zoom: 6.6, attributionControl: { compact: true } });
    m.addControl(new maplibregl.NavigationControl({ visualizePitch: true }), "top-right");
    m.addControl(new maplibregl.ScaleControl({ unit: "metric" }), "bottom-right");
    const o = new MapboxOverlay({
      interleaved: false,
      layers: [],
      getTooltip: (info: PickingInfo) => {
        const t = tipRef.current(info);
        return t ? { html: t, style: { background: "#0f172a", color: "#e2e8f0", fontSize: "11px", border: "1px solid #334155", borderRadius: "4px", padding: "6px" } } : null;
      },
    });
    m.addControl(o as unknown as maplibregl.IControl);
    map.current = m;
    overlay.current = o;
    // Zoom + latitude drive the ground-constant heatmap radius (metres -> pixels).
    let raf = 0;
    const report = () => {
      cancelAnimationFrame(raf);
      raf = requestAnimationFrame(() => viewRef.current?.({ zoom: m.getZoom(), lat: m.getCenter().lat }));
    };
    m.on("move", report);
    m.on("click", (e) => clickRef.current?.(e.lngLat.lng, e.lngLat.lat));
    m.once("load", report);
    // MapLibre only tracks window resizes; a container that starts at 0 px (hidden pane, late layout)
    // would otherwise keep the default 400x300 canvas. Track the container itself.
    const ro = new ResizeObserver(() => { m.resize(); report(); });
    ro.observe(host.current!);
    if (import.meta.env.DEV) Object.assign(window as object, { __map: m, __overlay: o });   // dev-only inspection hooks
    return () => { ro.disconnect(); m.remove(); };
  }, []);

  useEffect(() => {
    overlay.current?.setProps({ layers });
  }, [layers]);

  useEffect(() => {
    const m = map.current;
    if (!m) return;
    const apply = () => m.setLayoutProperty("osm", "visibility", osm ? "visible" : "none");
    if (m.isStyleLoaded()) apply();
    else m.once("load", apply);
  }, [osm]);

  useEffect(() => {
    if (bounds && map.current) map.current.fitBounds([[bounds[0], bounds[1]], [bounds[2], bounds[3]]], { padding: 40, duration: 0 });
  }, [bounds]);

  useEffect(() => {
    if (flyTo && map.current) map.current.flyTo({ center: [flyTo.lon, flyTo.lat], zoom: flyTo.zoom, speed: 1.6 });
  }, [flyTo]);

  return <div ref={host} className="absolute inset-0" data-testid="map" />;
}

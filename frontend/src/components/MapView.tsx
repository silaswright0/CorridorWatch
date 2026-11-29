import type { Layer, PickingInfo } from "@deck.gl/core";
import { MapboxOverlay } from "@deck.gl/mapbox";
import maplibregl, { StyleSpecification } from "maplibre-gl";
import { useEffect, useRef } from "react";

// Basemap: OpenStreetMap raster tiles by default (free, no key). For a fully self-hosted deployment set
// VITE_BASEMAP_TILES to your own tile server URL template, or switch the basemap off in the Layers panel.
const TILES = import.meta.env.VITE_BASEMAP_TILES ?? "https://tile.openstreetmap.org/{z}/{x}/{y}.png";

const STYLE: StyleSpecification = {
  version: 8,
  sources: {
    base: { type: "raster", tiles: [TILES], tileSize: 256, maxzoom: 19, attribution: "© OpenStreetMap contributors" },
  },
  layers: [
    { id: "bg", type: "background", paint: { "background-color": "#0b1220" } },
    {
      id: "base", type: "raster", source: "base",
      paint: { "raster-opacity": 0.55, "raster-saturation": -0.9, "raster-brightness-max": 0.55, "raster-contrast": 0.1 },
    },
  ],
};

interface Props {
  layers: Layer[];
  basemap: boolean;
  bounds: [number, number, number, number] | null;
  flyTo: { lon: number; lat: number; zoom: number; key: number } | null;
  getTooltip: (info: PickingInfo) => string | null;
}

export default function MapView({ layers, basemap, bounds, flyTo, getTooltip }: Props) {
  const host = useRef<HTMLDivElement>(null);
  const map = useRef<maplibregl.Map | null>(null);
  const overlay = useRef<MapboxOverlay | null>(null);
  const tipRef = useRef(getTooltip);
  tipRef.current = getTooltip;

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
    if (import.meta.env.DEV) (window as unknown as { __map: maplibregl.Map }).__map = m;   // dev-only inspection hook
    return () => m.remove();
  }, []);

  useEffect(() => {
    overlay.current?.setProps({ layers });
  }, [layers]);

  useEffect(() => {
    const m = map.current;
    if (!m) return;
    const apply = () => m.setLayoutProperty("base", "visibility", basemap ? "visible" : "none");
    if (m.isStyleLoaded()) apply();
    else m.once("load", apply);
  }, [basemap]);

  useEffect(() => {
    if (bounds && map.current) map.current.fitBounds([[bounds[0], bounds[1]], [bounds[2], bounds[3]]], { padding: 40, duration: 0 });
  }, [bounds]);

  useEffect(() => {
    if (flyTo && map.current) map.current.flyTo({ center: [flyTo.lon, flyTo.lat], zoom: flyTo.zoom, speed: 1.6 });
  }, [flyTo]);

  return <div ref={host} className="absolute inset-0" data-testid="map" />;
}

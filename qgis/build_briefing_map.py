#!/usr/bin/env python3
"""
Headless QGIS 3.40 tactical briefing map (runs inside qgis/qgis:3.40, PyQGIS offscreen).

Layers (all read live from PostGIS as the supervisor-scoped `cw_briefing` login):
  NRCan MRDEM hillshade · ORN roads (freeway / highway / arterial) · routed Hwy 401/6/403 ·
  QGIS kernel-density heatmap of TPS auto thefts · Timing Advance arcs of the briefing devices ·
  their serving cell sites · ALPR hits of the associated plate · correlated 911 CAD calls · municipalities
Outputs in docs/briefing_maps/: <name>.pdf (A3, 200 dpi), <name>.png preview, <name>.qgz project
(datasources rewritten to localhost:5434 so the project opens in desktop QGIS).
"""
from __future__ import annotations

import argparse
import json
import os
import zipfile
from datetime import datetime, timezone
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import psycopg2  # noqa: E402
from qgis.core import (QgsApplication, QgsCategorizedSymbolRenderer, QgsColorRampShader, QgsCoordinateReferenceSystem, QgsCoordinateTransform,  # noqa: E402
                       QgsDataSourceUri, QgsFillSymbol, QgsGradientColorRamp, QgsHeatmapRenderer, QgsLayoutExporter,
                       QgsLayoutItemLabel, QgsLayoutItemLegend, QgsLayoutItemMap, QgsLayoutItemPicture,
                       QgsLayoutItemScaleBar, QgsLayoutPoint, QgsLayoutSize, QgsLineSymbol, QgsMarkerSymbol,
                       QgsPalLayerSettings, QgsPrintLayout, QgsProject, QgsRasterLayer, QgsRectangle,
                       QgsRendererCategory, QgsTextFormat, QgsUnitTypes, QgsVectorLayer, QgsVectorLayerSimpleLabeling,
                       QgsLayerTreeLayer, QgsLegendStyle, Qgis)
from qgis.PyQt.QtCore import Qt  # noqa: E402
from qgis.PyQt.QtGui import QColor, QFont  # noqa: E402

PALETTE = [(225, 29, 72), (8, 145, 178), (101, 163, 13), (217, 119, 6), (124, 58, 237), (219, 39, 119)]


def pg_layer(conn: dict, sql: str, name: str, geom="geom", key="id") -> QgsVectorLayer:
    uri = QgsDataSourceUri()
    uri.setConnection(conn["host"], str(conn["port"]), conn["dbname"], conn["user"], conn["password"])
    uri.setDataSource("", f"({sql})", geom, "", key)
    lyr = QgsVectorLayer(uri.uri(False), name, "postgres")
    if not lyr.isValid():
        raise SystemExit(f"invalid layer {name}: {sql[:120]}")
    return lyr


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--work", default="/work")
    ap.add_argument("--msisdn", action="append", required=True)
    ap.add_argument("--plate")
    ap.add_argument("--name", default="corridor_briefing")
    ap.add_argument("--host", default="cw-postgis")
    ap.add_argument("--port", default=5432, type=int)
    args = ap.parse_args()
    conn = {"host": args.host, "port": args.port, "dbname": "corridorwatch", "user": "cw_briefing", "password": "cw_briefing_dev_only"}
    work = Path(args.work)
    out = work / "docs" / "briefing_maps"
    out.mkdir(parents=True, exist_ok=True)
    ids = "ARRAY[" + ",".join(f"'{m}'" for m in args.msisdn if m.replace("+", "").isdigit()) + "]"

    # ---------------------------------------------------- facts for the text panel
    db = psycopg2.connect(host=args.host, port=args.port, dbname="corridorwatch", user="cw_briefing", password="cw_briefing_dev_only")
    cur = db.cursor()
    plate = args.plate
    if not plate:   # the plate whose gantry reads best coincide with the devices' pings (5 min, 3 km)
        cur.execute(f"""
            SELECT a.plate_number, count(DISTINCT a.read_id) FROM investigative_events.alpr_reads a
            JOIN gis_infrastructure.alpr_gantries g USING (gantry_id)
            JOIN investigative_events.cdr_pings p ON p.msisdn = ANY({ids})
             AND p.ping_utc BETWEEN a.read_utc - interval '5 minutes' AND a.read_utc + interval '5 minutes'
             AND ST_DWithin(ST_Transform(p.ta_ring_geom, 26917), ST_Transform(g.geom, 26917), 3000)
            GROUP BY 1 ORDER BY 2 DESC LIMIT 1""")
        plate = cur.fetchone()[0]
    cur.execute(f"SELECT count(*), min(ping_utc), max(ping_utc) FROM investigative_events.cdr_pings WHERE msisdn = ANY({ids})")
    n_pings, t0, t1 = cur.fetchone()
    cur.execute("SELECT count(*) FROM investigative_events.alpr_reads WHERE plate_number = %s", (plate,))
    n_reads = cur.fetchone()[0]
    cad_sql = f"""
        SELECT DISTINCT ON (c.cad_id) c.cad_id AS id, c.event_type, c.received_utc, c.reported_plate, c.geom
        FROM investigative_events.cad_events c JOIN investigative_events.cdr_pings p ON p.msisdn = ANY({ids})
         AND p.ping_utc BETWEEN c.received_utc - interval '120 minutes' AND c.received_utc + interval '120 minutes'
         AND ST_DWithin(ST_Transform(p.ta_ring_geom, 26917), ST_Transform(c.geom, 26917), 300)
        WHERE c.event_type IN ('Suspicious Vehicle', 'Suspicious Person', 'Hotel Complaint - HT Indicators')"""
    cur.execute(f"SELECT count(*) FROM ({cad_sql}) x")
    n_cad = cur.fetchone()[0]
    terrain = json.loads((out / "terrain_check.json").read_text(encoding="utf-8")) if (out / "terrain_check.json").exists() else {}
    manifest = json.loads((work / "data" / "generated" / "MANIFEST.json").read_text(encoding="utf-8"))

    # ------------------------------------------------------------------ project
    QgsApplication.setPrefixPath("/usr", True)
    app = QgsApplication([], False)
    app.initQgis()
    proj = QgsProject.instance()
    utm = QgsCoordinateReferenceSystem("EPSG:26917")
    proj.setCrs(utm)

    layers = []
    hill_path = work / "data" / "open_data" / "dem" / "hillshade_corridor_90m.tif"
    if hill_path.exists():
        hill = QgsRasterLayer(str(hill_path), "Terrain (NRCan MRDEM hillshade)")
        hill.renderer().setOpacity(0.55)
        layers.append(hill)

    roads = pg_layer(conn, """SELECT seg_id AS id, road_class, geom FROM gis_infrastructure.road_segments
                              WHERE road_class IN ('Freeway', 'Expressway / Highway', 'Arterial')""", "ORN roads", key="id")
    cats = [QgsRendererCategory(c, QgsLineSymbol.createSimple({"color": col, "width": w}), c)
            for c, col, w in (("Freeway", "#475569", "0.55"), ("Expressway / Highway", "#64748b", "0.4"), ("Arterial", "#94a3b8", "0.15"))]
    roads.setRenderer(QgsCategorizedSymbolRenderer("road_class", cats))
    layers.append(roads)

    hwy = pg_layer(conn, "SELECT road_id AS id, highway_num, geom FROM gis_infrastructure.road_network", "Hwy 401 / 6 / 403 (routed)")
    hwy.setRenderer(QgsCategorizedSymbolRenderer("highway_num", [
        QgsRendererCategory(h, QgsLineSymbol.createSimple({"color": "#1e293b", "width": "1.1"}), f"Hwy {h}") for h in ("401", "403", "6")]))
    layers.append(hwy)

    kde = pg_layer(conn, "SELECT occ_id AS id, offence_type, geom FROM investigative_events.occurrences WHERE offence_type = 'Auto Theft'",
                   "Auto-theft kernel density (TPS, 750 m)")
    heat = QgsHeatmapRenderer()
    heat.setRadius(750)
    heat.setRadiusUnit(Qgis.RenderUnit.MapUnits)
    heat.setColorRamp(QgsGradientColorRamp(QColor(255, 237, 160, 0), QColor(189, 0, 38, 230)))
    kde.setRenderer(heat)
    layers.append(kde)

    sites = pg_layer(conn, f"""SELECT DISTINCT ON (t.site_id) t.site_id AS id, t.carrier, t.site_geom AS geom
                               FROM investigative_events.cdr_pings p JOIN gis_infrastructure.cell_towers t USING (tower_id)
                               WHERE p.msisdn = ANY({ids})""", "Serving cell sites (ISED)")
    sites.setRenderer(QgsCategorizedSymbolRenderer("carrier", [
        QgsRendererCategory(c, QgsMarkerSymbol.createSimple({"name": "triangle", "color": col, "size": "1.6", "outline_width": "0.1"}), c.title())
        for c, col in (("BELL", "#0284c7"), ("ROGERS", "#dc2626"), ("TELUS", "#7c3aed"), ("VIDEOTRON", "#ca8a04"))]))
    layers.append(sites)

    rings = pg_layer(conn, f"""SELECT ping_id::text AS id, msisdn, ping_utc, ta_ring_geom AS geom
                               FROM investigative_events.cdr_pings WHERE msisdn = ANY({ids})""", "Timing Advance arcs")
    rings.setRenderer(QgsCategorizedSymbolRenderer("msisdn", [
        QgsRendererCategory(m, QgsFillSymbol.createSimple({"color": "{},{},{},60".format(*PALETTE[i % 6]),
                                                           "outline_color": "{},{},{},255".format(*PALETTE[i % 6]), "outline_width": "0.12"}), m)
        for i, m in enumerate(args.msisdn)]))
    layers.append(rings)

    alpr = pg_layer(conn, f"""SELECT a.read_id::text AS id, a.plate_number, a.read_utc, g.geom
                              FROM investigative_events.alpr_reads a JOIN gis_infrastructure.alpr_gantries g USING (gantry_id)
                              WHERE a.plate_number = '{plate.replace("'", "")}'""", f"ALPR hits — plate {plate}")
    alpr.renderer().setSymbol(QgsMarkerSymbol.createSimple({"name": "diamond", "color": "#059669", "size": "3", "outline_color": "white"}))
    layers.append(alpr)

    cad = pg_layer(conn, cad_sql, "Correlated 911 CAD calls")
    cad.renderer().setSymbol(QgsMarkerSymbol.createSimple({"name": "star", "color": "#f43f5e", "size": "4", "outline_color": "#1e293b"}))
    layers.append(cad)

    places = pg_layer(conn, "SELECT place_code AS id, place_name, geom FROM gis_infrastructure.corridor_places", "Municipalities")
    places.renderer().setSymbol(QgsMarkerSymbol.createSimple({"name": "circle", "color": "#0f172a", "size": "1.5"}))
    lab = QgsPalLayerSettings()
    lab.fieldName = "place_name"
    fmt = QgsTextFormat()
    fmt.setFont(QFont("DejaVu Sans", 9, QFont.Bold))
    fmt.setSize(9)
    lab.setFormat(fmt)
    places.setLabeling(QgsVectorLayerSimpleLabeling(lab))
    places.setLabelsEnabled(True)
    layers.append(places)

    for lyr in layers:
        proj.addMapLayer(lyr)
    root = proj.layerTreeRoot()          # draw order: last added on top
    for i, lyr in enumerate(reversed(layers)):
        node = root.findLayer(lyr.id())
        clone = node.clone()
        root.insertChildNode(i, clone)
        root.removeChildNode(node)

    # ------------------------------------------------------------------- layout
    layout = QgsPrintLayout(proj)
    layout.initializeDefaults()
    page = layout.pageCollection().page(0)
    page.setPageSize("A3", page.Orientation.Landscape)
    mm = QgsUnitTypes.LayoutMillimeters

    def label(text, x, y, w, h, size=10, bold=False, color="#0f172a", bg=None):
        it = QgsLayoutItemLabel(layout)
        it.setText(text)
        f = QgsTextFormat()
        f.setFont(QFont("DejaVu Sans", int(round(size)), QFont.Bold if bold else QFont.Normal))
        f.setSize(size)
        f.setColor(QColor(color))
        it.setTextFormat(f)
        it.attemptMove(QgsLayoutPoint(x, y, mm))
        it.attemptResize(QgsLayoutSize(w, h, mm))
        if bg:
            it.setBackgroundEnabled(True)
            it.setBackgroundColor(QColor(bg))
        layout.addLayoutItem(it)
        return it

    label("PROTECTED B — TACTICAL BRIEFING  ·  synthetic movement / CDR / ALPR / CAD over real Canadian open data", 0, 0, 420, 8,
          size=9, bold=True, color="#ffffff", bg="#7f1d1d")
    label("CorridorWatch — Hwy 401 Co-traveller Briefing", 10, 11, 280, 12, size=20, bold=True)
    label(f"Devices {', '.join(args.msisdn)}  ·  plate {plate}  ·  {t0:%Y-%m-%d} to {t1:%Y-%m-%d} UTC  ·  "
          f"{n_pings} pings, {n_reads} ALPR reads, {n_cad} correlated 911 calls", 10, 23, 300, 8, size=10, color="#334155")

    main_map = QgsLayoutItemMap(layout)
    main_map.attemptMove(QgsLayoutPoint(10, 33, mm))
    main_map.attemptResize(QgsLayoutSize(300, 200, mm))
    main_map.setCrs(utm)
    ext = QgsCoordinateTransform(rings.crs(), utm, proj).transformBoundingBox(rings.extent())   # layer CRS -> UTM metres
    ext.grow(max(ext.width(), ext.height()) * 0.06)
    main_map.setExtent(ext)
    main_map.setFrameEnabled(True)
    layout.addLayoutItem(main_map)

    inset = QgsLayoutItemMap(layout)
    inset.attemptMove(QgsLayoutPoint(318, 33, mm))
    inset.attemptResize(QgsLayoutSize(94, 72, mm))
    inset.setCrs(utm)
    inset.setExtent(QgsRectangle(612000, 4830000, 645000, 4855000))      # Toronto (UTM 17N)
    inset.setFrameEnabled(True)
    layout.addLayoutItem(inset)
    label("Inset: Toronto — auto-theft KDE with device arcs", 318, 106, 94, 6, size=8, color="#334155")

    legend = QgsLayoutItemLegend(layout)
    legend.setTitle("Legend")
    legend.setLinkedMap(main_map)
    layout.addLayoutItem(legend)
    legend.setAutoUpdateModel(False)
    lroot = legend.model().rootGroup()
    for node in list(lroot.children()):
        if node.name().startswith("Terrain") or node.name() == "Municipalities":
            lroot.removeChildNode(node)
    legend.setColumnCount(2)
    legend.setSplitLayer(False)
    legend.setStyleFont(QgsLegendStyle.Title, QFont("DejaVu Sans", 9, QFont.Bold))
    legend.setStyleFont(QgsLegendStyle.Subgroup, QFont("DejaVu Sans", 7, QFont.Bold))
    legend.setStyleFont(QgsLegendStyle.SymbolLabel, QFont("DejaVu Sans", 6))
    legend.setSymbolHeight(3)
    legend.setSymbolWidth(5)
    legend.setResizeToContents(True)
    legend.attemptMove(QgsLayoutPoint(318, 114, mm))
    legend.adjustBoxSize()

    bar = QgsLayoutItemScaleBar(layout)
    bar.setStyle("Single Box")
    bar.setLinkedMap(main_map)
    bar.setUnits(QgsUnitTypes.DistanceKilometers)
    bar.setUnitLabel("km")
    bar.setNumberOfSegments(4)
    bar.setNumberOfSegmentsLeft(0)
    bar.setUnitsPerSegment(25)
    bar.setHeight(2)
    bar.attemptMove(QgsLayoutPoint(14, 222, mm))
    layout.addLayoutItem(bar)

    arrow_svg = "/usr/share/qgis/svg/arrows/NorthArrow_02.svg"
    if Path(arrow_svg).exists():
        arrow = QgsLayoutItemPicture(layout)
        arrow.setPicturePath(arrow_svg)
        arrow.attemptMove(QgsLayoutPoint(296, 36, mm))
        arrow.attemptResize(QgsLayoutSize(10, 14, mm))
        layout.addLayoutItem(arrow)

    tc = terrain.get("conclusion", "Terrain check not run.")
    notes = (
        f"Terrain (NRCan MRDEM 90 m): {terrain.get('briefing_sectors_checked', '?')} serving sectors checked; "
        f"{len(terrain.get('sectors_with_terrain_obstruction', []))} with terrain > 3 m above the antenna-to-handset line "
        f"(worst {terrain.get('worst_terrain_above_line_of_sight_m', '?')} m). {tc}\n"
        f"Hwy 401 ground elevation {terrain.get('hwy401_profile', {}).get('min_m', '?')}–{terrain.get('hwy401_profile', {}).get('max_m', '?')} m.\n\n"
        "Sources: ISED Terrestrial Spectrum Licence Site Data Extract · Ontario Road Network Composite · "
        "Toronto Police MCI open data · NRCan MRDEM (OGL-Canada / OGL-Ontario / TPS terms).\n"
        f"Dataset SHA-256 (movement/CDR/ALPR): {manifest.get('dataset_sha256', '')[:32]}…\n"
        f"Generated {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC by QGIS {Qgis.version()} (headless) · CRS EPSG:26917.\n"
        "Pings and plate reads are shown under supervisor scope; production use requires the matching "
        "s. 487.016 / 487.017 orders.")
    label(notes, 10, 236, 300, 55, size=7.5, color="#1e293b")

    layout.refresh()
    exporter = QgsLayoutExporter(layout)
    pdf = out / f"{args.name}.pdf"
    ps = QgsLayoutExporter.PdfExportSettings()
    ps.dpi = 200
    ps.rasterizeWholeImage = False
    res = exporter.exportToPdf(str(pdf), ps)
    img = QgsLayoutExporter.ImageExportSettings()
    img.dpi = 110
    res2 = exporter.exportToImage(str(out / f"{args.name}.png"), img)
    proj.layoutManager().addLayout(layout)
    qgz = out / f"{args.name}.qgz"
    proj.write(str(qgz))
    app.exitQgis()

    # Desktop copy: point the PostGIS datasources at the published port.
    tmp = qgz.with_suffix(".tmp")
    with zipfile.ZipFile(qgz) as zin, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename.endswith(".qgs"):
                data = data.replace(f"host={args.host} port={args.port}".encode(), b"host=localhost port=5434")
                data = data.replace(f"host='{args.host}' port={args.port}".encode(), b"host='localhost' port=5434")
            zout.writestr(item, data)
    tmp.replace(qgz)
    print(json.dumps({"pdf": str(pdf.relative_to(work)), "pdf_ok": res == QgsLayoutExporter.Success, "png_ok": res2 == QgsLayoutExporter.Success,
                      "plate": plate, "pings": n_pings, "alpr_reads": n_reads, "cad": n_cad}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

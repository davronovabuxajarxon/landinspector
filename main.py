"""LandInspector: read-only demo API for the existing PostGIS database."""
import os
import logging
import json
from contextlib import contextmanager
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
import psycopg
from psycopg.rows import dict_row

app = FastAPI(title="LandInspector API", version="0.2.0")
app.add_middleware(CORSMiddleware, allow_origins=["https://davronovabuxajarxon.github.io"], allow_methods=["GET"], allow_headers=["Accept"], allow_credentials=False)
log = logging.getLogger(__name__)

@contextmanager
def db():
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise HTTPException(503, "Database connection not configured")
    try:
        with psycopg.connect(url, connect_timeout=8, sslmode="require", row_factory=dict_row, options="-c statement_timeout=10000 -c default_transaction_read_only=on", prepare_threshold=None) as conn:
            yield conn
    except psycopg.Error as exc:
        log.warning("Database query failed: %s", type(exc).__name__)
        raise HTTPException(503, "Database temporarily unavailable") from None

@app.get("/")
def root():
    return {"name": "LandInspector API", "version": "0.2.0", "demo": True, "docs": "/docs"}

@app.get("/health")
def health():
    return {"status": "ok"}

@app.get("/api/db-health")
def db_health():
    with db() as conn:
        row = conn.execute("SELECT count(*) AS plots FROM public.land_plots").fetchone()
    return {"status": "ok", **row}

@app.get("/api/districts")
def districts():
    with db() as conn:
        return conn.execute("SELECT id, name, latitude, longitude FROM public.districts ORDER BY id").fetchall()

@app.get("/api/crops")
def crops():
    with db() as conn:
        return conn.execute("SELECT id, name, color FROM public.crops ORDER BY id").fetchall()

@app.get("/api/plots")
def plots(district_id: int | None = None, crop_id: int | None = None):
    sql = """SELECT p.id, p.cadastral_number, p.district_id, p.crop_id,
        d.name AS district, f.name AS farmer, c.name AS crop, c.color,
        round((extensions.ST_Area(p.geom::extensions.geography)/10000)::numeric, 2) AS area_ha,
        extensions.ST_AsGeoJSON(p.geom) AS geometry
        FROM public.land_plots p JOIN public.districts d ON d.id=p.district_id
        JOIN public.farmers f ON f.id=p.farmer_id JOIN public.crops c ON c.id=p.crop_id
        WHERE p.is_demo = true"""
    args = []
    if district_id is not None:
        sql += " AND p.district_id=%s"
        args.append(district_id)
    if crop_id is not None:
        sql += " AND p.crop_id=%s"
        args.append(crop_id)
    with db() as conn:
        rows = conn.execute(sql + " ORDER BY p.id LIMIT 1000", args).fetchall()
    features = []
    for row in rows:
        geometry = json.loads(row.pop("geometry"))
        row["area_ha"] = float(row["area_ha"])
        features.append({"type":"Feature", "id":row["id"], "geometry":geometry, "properties":row})
    return {"type":"FeatureCollection", "features":features}

@app.get("/api/plots/{plot_id}")
def plot_detail(plot_id: str):
    with db() as conn:
        plot = conn.execute("""SELECT p.id,p.cadastral_number,d.name AS district,
          f.name AS farmer,c.name AS crop,
          round((extensions.ST_Area(p.geom::extensions.geography)/10000)::numeric,2) AS area_ha
          FROM public.land_plots p JOIN public.districts d ON d.id=p.district_id
          JOIN public.farmers f ON f.id=p.farmer_id JOIN public.crops c ON c.id=p.crop_id
          WHERE p.id=%s AND p.is_demo=true""", (plot_id,)).fetchone()
        if not plot:
            raise HTTPException(404, "Demo plot not found")
        plot["crop_history"] = conn.execute("SELECT h.year,c.name AS crop,h.yield_value FROM public.crop_history h JOIN public.crops c ON c.id=h.crop_id WHERE h.plot_id=%s ORDER BY h.year", (plot_id,)).fetchall()
        for table, column in [("soil_analysis","analysis_date"),("irrigation","irrigation_date"),("agro_tasks","task_date")]:
            # Identifiers are fixed constants, never user input.
            plot[table] = conn.execute(f"SELECT * FROM public.{table} WHERE plot_id=%s ORDER BY {column}", (plot_id,)).fetchall()
    return plot

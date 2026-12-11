"""LandInspector: demo API with protected plot management for the existing PostGIS database."""
import os
import logging
import json
import secrets
import uuid
from contextlib import contextmanager
from fastapi import FastAPI, HTTPException, Depends
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel, Field, model_validator
from fastapi.middleware.cors import CORSMiddleware
import psycopg
from psycopg.rows import dict_row

app = FastAPI(title="LandInspector API", version="0.3.0")
app.add_middleware(CORSMiddleware, allow_origins=["https://davronovabuxajarxon.github.io"], allow_methods=["GET", "POST", "PUT", "DELETE"], allow_headers=["Accept", "Authorization", "Content-Type"], allow_credentials=False)
log = logging.getLogger(__name__)

@contextmanager
def db(write=False):
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise HTTPException(503, "Database connection not configured")
    try:
        with psycopg.connect(url, connect_timeout=8, sslmode="require", row_factory=dict_row, options="-c statement_timeout=10000 -c default_transaction_read_only=" + ("off" if write else "on"), prepare_threshold=None) as conn:
            yield conn
    except psycopg.errors.ForeignKeyViolation:
        raise HTTPException(409, "Related records exist or selected reference is invalid") from None
    except psycopg.Error as exc:
        log.warning("Database query failed: %s", type(exc).__name__)
        raise HTTPException(503, "Database temporarily unavailable") from None

@app.get("/")
def root():
    return {"name": "LandInspector API", "version": "0.3.0", "demo": True, "docs": "/docs"}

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
    sql = """SELECT p.id, p.cadastral_number, p.district_id, p.crop_id, p.farmer_id,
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

# All changes require a server-side secret. Never include it in GitHub or HTML.
admin_bearer = HTTPBearer(auto_error=False)

def require_admin(credentials: HTTPAuthorizationCredentials | None = Depends(admin_bearer)):
    expected = os.environ.get("ADMIN_TOKEN", "")
    if len(expected) < 32:
        raise HTTPException(503, "Admin access not configured")
    if not credentials or not secrets.compare_digest(credentials.credentials.encode(), expected.encode()):
        raise HTTPException(401, "Invalid admin credential", headers={"WWW-Authenticate": "Bearer"})

@app.get("/api/admin/verify", dependencies=[Depends(require_admin)])
def verify_admin():
    return {"status": "ok", "role": "admin"}

@app.get("/api/farmers")
def farmers(district_id: int | None = None):
    with db() as conn:
        if district_id is None:
            return conn.execute("SELECT id, district_id, name FROM public.farmers ORDER BY id").fetchall()
        return conn.execute("SELECT id, district_id, name FROM public.farmers WHERE district_id=%s ORDER BY id", (district_id,)).fetchall()

class PlotInput(BaseModel):
    district_id: int = Field(ge=1)
    farmer_id: int = Field(ge=1)
    crop_id: int = Field(ge=1)
    # Single closed GeoJSON ring: longitude, latitude. Demo bounding region only.
    coordinates: list[tuple[float, float]] = Field(min_length=4, max_length=501)

    @model_validator(mode="after")
    def validate_ring(self):
        if self.coordinates[0] != self.coordinates[-1]:
            raise ValueError("Polygon ring must be closed")
        if len(set(self.coordinates[:-1])) < 3:
            raise ValueError("At least three distinct vertices required")
        if any(not (71.4 <= x <= 73.2 and 40.3 <= y <= 41.2) for x, y in self.coordinates):
            raise ValueError("Coordinates outside the demo region")
        return self

def validate_plot(conn, data):
    if not conn.execute("SELECT 1 FROM public.farmers WHERE id=%s AND district_id=%s", (data.farmer_id, data.district_id)).fetchone():
        raise HTTPException(422, "Farmer must belong to selected district")
    if not conn.execute("SELECT 1 FROM public.crops WHERE id=%s", (data.crop_id,)).fetchone():
        raise HTTPException(422, "Unknown crop")
    geo = json.dumps({"type":"Polygon", "coordinates":[data.coordinates]})
    row = conn.execute("""WITH g AS (SELECT extensions.ST_SetSRID(extensions.ST_GeomFromGeoJSON(%s),4326) AS geom)
        SELECT extensions.ST_IsValid(geom) AS valid,
        CASE WHEN extensions.ST_IsValid(geom) THEN extensions.ST_Area(geom::extensions.geography)/10000 ELSE 0 END AS area_ha FROM g""", (geo,)).fetchone()
    if not row["valid"] or not 0.001 <= row["area_ha"] <= 10000:
        raise HTTPException(422, "Invalid polygon or area outside demo limits")
    return geo, round(float(row["area_ha"]), 2)

@app.post("/api/plots", status_code=201, dependencies=[Depends(require_admin)])
def create_plot(data: PlotInput):
    plot_id = "NEW-" + uuid.uuid4().hex[:12].upper()
    with db(write=True) as conn:
        geo, area = validate_plot(conn, data)
        conn.execute("""INSERT INTO public.land_plots
            (id,district_id,farmer_id,crop_id,cadastral_number,geom,is_demo)
            VALUES (%s,%s,%s,%s,%s,extensions.ST_SetSRID(extensions.ST_GeomFromGeoJSON(%s),4326),true)""",
            (plot_id,data.district_id,data.farmer_id,data.crop_id,"DEMO-"+plot_id,geo))
    return {"id":plot_id,"area_ha":area,"status":"created"}

@app.put("/api/plots/{plot_id}", dependencies=[Depends(require_admin)])
def update_plot(plot_id: str, data: PlotInput):
    with db(write=True) as conn:
        geo, area = validate_plot(conn, data)
        row = conn.execute("""UPDATE public.land_plots SET district_id=%s,farmer_id=%s,crop_id=%s,
            geom=extensions.ST_SetSRID(extensions.ST_GeomFromGeoJSON(%s),4326)
            WHERE id=%s AND is_demo=true RETURNING id""", (data.district_id,data.farmer_id,data.crop_id,geo,plot_id)).fetchone()
        if not row:
            raise HTTPException(404, "Demo plot not found")
    return {"id":plot_id,"area_ha":area,"status":"updated"}

@app.delete("/api/plots/{plot_id}", dependencies=[Depends(require_admin)])
def delete_plot(plot_id: str):
    # Preserve the 70 original demo records and their related historical data.
    if not plot_id.startswith("NEW-"):
        raise HTTPException(409, "Original demo plots are protected from deletion")
    with db(write=True) as conn:
        row = conn.execute("DELETE FROM public.land_plots WHERE id=%s AND is_demo=true RETURNING id", (plot_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Demo plot not found")
    return {"id":plot_id,"status":"deleted"}

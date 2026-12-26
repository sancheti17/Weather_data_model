"""Download and normalize current geoBoundaries Open ADM1/ADM2 boundaries.

Generated files are reproducible external inputs. The manifest records source
metadata and SHA-256 hashes; geoBoundaries identifiers are not LGD identifiers.
"""
from __future__ import annotations
import argparse, hashlib, json, re
from datetime import datetime, timezone
from pathlib import Path
import geopandas as gpd
import requests
from shapely.geometry import shape
from india_weather.config import DEFAULT_CONFIG_PATH, load_settings

API = "https://www.geoboundaries.org/api/current/gbOpen/IND/{level}/"

def _metadata(level, session):
    response=session.get(API.format(level=level),timeout=60); response.raise_for_status()
    payload=response.json()
    if isinstance(payload,list):
        if not payload: raise RuntimeError(f"No {level} metadata returned")
        payload=payload[0]
    url=payload.get("gjDownloadURL") or payload.get("staticDownloadLink")
    if not url: raise RuntimeError(f"No GeoJSON URL in {level} metadata")
    return payload,url

def _geojson(url,session):
    response=session.get(url,timeout=180); response.raise_for_status()
    features=response.json().get("features",[])
    rows=[{**(f.get("properties") or {}),"geometry":shape(f["geometry"])}
          for f in features if f.get("geometry")]
    if not rows: raise RuntimeError(f"No usable features from {url}")
    return gpd.GeoDataFrame(rows,geometry="geometry",crs="EPSG:4326")

def _field(frame,*candidates):
    lookup={str(c).lower():c for c in frame.columns}
    for candidate in candidates:
        if candidate.lower() in lookup: return lookup[candidate.lower()]
    raise RuntimeError(f"Missing fields {candidates}; available={list(frame.columns)}")

def _norm(value): return re.sub(r"[^a-z]","",str(value).lower())

def build(config_path=str(DEFAULT_CONFIG_PATH),output_dir="data/external"):
    settings=load_settings(config_path); out=Path(output_dir); out.mkdir(parents=True,exist_ok=True)
    session=requests.Session(); session.headers["User-Agent"]="india-weather-data-product/0.2"
    sm,surl=_metadata("ADM1",session); dm,durl=_metadata("ADM2",session)
    states_raw=_geojson(surl,session); districts_raw=_geojson(durl,session)
    sn=_field(states_raw,"shapeName","shape_name","name")
    si=_field(states_raw,"shapeID","shapeId","shapeISO","id")
    dn=_field(districts_raw,"shapeName","shape_name","name")
    di=_field(districts_raw,"shapeID","shapeId","shapeISO","id")
    configured={_norm(s["name"]):s for s in settings.states}
    state_rows=[]
    for _,r in states_raw.iterrows():
        cfg=configured.get(_norm(r[sn]))
        if cfg: state_rows.append({"state_code":cfg["code"],"state_name":cfg["name"],
                                   "boundary_id":str(r[si]),"geometry":r.geometry})
    state_frame=gpd.GeoDataFrame(state_rows,geometry="geometry",crs=states_raw.crs).to_crs("EPSG:4326")
    missing=sorted(s["name"] for s in settings.states if s["name"] not in set(state_frame.state_name))
    if missing: raise RuntimeError(f"Configured states missing from ADM1: {missing}")
    d=districts_raw[districts_raw.geometry.notna() & ~districts_raw.geometry.is_empty].copy().to_crs("EPSG:6933")
    sp=state_frame.to_crs("EPSG:6933"); assigned=[]
    for _,r in d.iterrows():
        pt=r.geometry.representative_point(); hit=sp[sp.geometry.intersects(pt)]
        assigned.append(None if hit.empty else hit.iloc[0].state_code)
    d["state_code"]=assigned; d=d[d.state_code.notna()].copy()
    names={s["code"]:s["name"] for s in settings.states}
    d["state_name"]=d.state_code.map(names); d["district_id"]=d[di].astype(str)
    d["district_name"]=d[dn].astype(str)
    d=d[["district_id","district_name","state_code","state_name","geometry"]].to_crs("EPSG:4326")
    if d.empty: raise RuntimeError("No districts mapped to configured states")
    states_path=out/"india_states.geojson"; districts_path=out/"india_districts.geojson"
    state_frame.to_file(states_path,driver="GeoJSON"); d.to_file(districts_path,driver="GeoJSON")
    def sha(path):
        h=hashlib.sha256()
        with path.open("rb") as f:
            for chunk in iter(lambda:f.read(1024*1024),b""): h.update(chunk)
        return h.hexdigest()
    manifest={"provider":"geoBoundaries gbOpen","api":"https://www.geoboundaries.org/",
      "acquired_at_utc":datetime.now(timezone.utc).isoformat(),"license":"CC BY 4.0",
      "attribution":"geoBoundaries / William & Mary geoLab","crs":"EPSG:4326",
      "scope":[s["name"] for s in settings.states],
      "adm1":{k:sm.get(k) for k in ("boundaryID","boundaryYearRepresented","boundarySource","boundaryLicense","buildDate")},
      "adm2":{k:dm.get(k) for k in ("boundaryID","boundaryYearRepresented","boundarySource","boundaryLicense","buildDate")},
      "download_urls":{"adm1":surl,"adm2":durl},
      "files":{states_path.name:{"sha256":sha(states_path),"features":len(state_frame)},
               districts_path.name:{"sha256":sha(districts_path),"features":len(d)}},
      "note":"District-to-state mapping uses representative-point containment. district_id is a geoBoundaries ID, not an LGD code."}
    (out/"boundaries_manifest.json").write_text(json.dumps(manifest,indent=2),encoding="utf-8")
    return manifest

def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__); p.add_argument("--config",default=str(DEFAULT_CONFIG_PATH))
    p.add_argument("--output-dir",default="data/external"); a=p.parse_args(argv)
    print(json.dumps(build(a.config,a.output_dir),indent=2))
if __name__=="__main__": main()

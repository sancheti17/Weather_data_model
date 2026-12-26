import geopandas as gpd
from shapely.geometry import box
from india_weather.geo.boundaries import load_district_boundaries, load_state_boundaries


def test_geoboundaries_normalized_fields_are_accepted(tmp_path):
    states = [{"name": "Maharashtra", "code": "MH", "lgd_state_code": "27"}]
    state_path = tmp_path / "states.geojson"
    district_path = tmp_path / "districts.geojson"
    gpd.GeoDataFrame(
        [{"state_code": "MH", "state_name": "Maharashtra", "boundary_id": "IND-ADM1-MH"}],
        geometry=[box(72, 15, 81, 22)], crs="EPSG:4326"
    ).to_file(state_path, driver="GeoJSON")
    gpd.GeoDataFrame(
        [{"district_id": "IND-ADM2-D1", "district_name": "Example", "state_code": "MH", "state_name": "Maharashtra"}],
        geometry=[box(73, 16, 74, 17)], crs="EPSG:4326"
    ).to_file(district_path, driver="GeoJSON")
    config = {"source": "geoBoundaries_gbOpen", "id_field": "district_id",
              "name_field": "district_name", "state_id_field": "state_code",
              "state_name_field": "state_name"}
    districts = load_district_boundaries(district_path, states=states, geo_config=config)
    state_frame = load_state_boundaries(state_path, states=states, geo_config=config)
    assert districts.iloc[0].geo_id == "IND-ADM2-D1"
    assert districts.iloc[0].state_code == "MH"
    assert state_frame.iloc[0].geo_id == "MH"

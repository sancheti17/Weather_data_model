# External boundary inputs

Run `python scripts/download_boundaries.py` from the repository root to create
`india_districts.geojson`, `india_states.geojson`, and
`boundaries_manifest.json` from geoBoundaries gbOpen.

The generated files are ignored by Git because they are reproducible external
inputs. The manifest records provider version, licence, acquisition time,
feature counts and SHA-256 checksums. Review district-to-state assignment and
confirm administrative vintage before official district reporting.

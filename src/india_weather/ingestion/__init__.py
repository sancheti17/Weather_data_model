"""Source ingestion modules (ERA5, GFS).

Each ingestor is responsible for downloading raw source data into `data/raw/`
in an idempotent, auditable way. No transformation/aggregation lives here.
"""

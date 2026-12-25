# Reproducible scenario outputs

Run `python scripts/run_scenarios.py` to regenerate the CSV and JSON examples.
They demonstrate revision selection and late-arrival semantics using
deterministic **synthetic fixtures only**. They are not ERA5/GFS provider
downloads and must not be used for weather analysis.

Real provider samples require a CDS account for ERA5 and should be retained with
their Bronze metadata sidecars and manifests outside the source repository.

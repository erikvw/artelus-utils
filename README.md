# Artelus utils

## Convert Artelus HTML report to PDF (``render_pdfs``)

You generate PDFs from ``reporFinal.html``. Copy the data folders and page assets (``Reports`` folder) from the Artelus installation folder into a local folder ``html``. 

```bash
../html/Patient PDF Location
../html/Patient Images
../html/Reports
../pdf/
```

``render_pdfs`` expects the Artelus data folders to be in ``html`` and will output pdfs to ``pdf``. You can change this in the code:

```python
SOURCE_DIR = BASE_DIR / "html" / "Patient PDF Location"
OUTPUT_DIR = BASE_DIR / "pdf"
```

## Parse data into a dataframe (``report_data``)

``report_data`` will export to CSV and parquet. It reads from the above folders and outputs to ``data``:

```bash
../data/
../html/Patient PDF Location
../html/Patient Images
../html/Reports
../pdf/
```

You can change this in the code:

```python
CSV_PATH = BASE_DIR / "data" / "retinopathy_reports.csv"
PARQUET_PATH = CSV_PATH.with_suffix(".parquet")
```

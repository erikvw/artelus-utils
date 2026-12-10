"""Render each Artelus reportFinal.html under "Patient PDF Location" to a PDF.

Each report sits in its own folder (one folder per patient). The PDF is named
after the Patient ID printed in the report, e.g. 105-40-0150-6.pdf.

Patient IDs entered without dashes (10 digits, e.g. "1052003041") are converted
to NNN-NN-NNNN-N. If that subject already has a report:
  * same fundus images: the same exam saved twice, so it stays in pdf/_unmatched/
    and is marked "duplicate of ..." in the manifest;
  * different images: a second exam, filed as e.g. 105-20-0304-1_2.pdf.

Any other Patient ID that is not a well-formed subject_identifier, e.g.
"105-40-05069" or "test 6", is written to pdf/_unmatched/ under its folder name
so it can be reviewed by hand instead of guessed at.

Uses headless Google Chrome, no third-party Python packages.

Usage:
    python3 render_pdfs.py [--workers 4] [--overwrite]
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
SOURCE_DIR = BASE_DIR / "html" / "Patient PDF Location"
OUTPUT_DIR = BASE_DIR / "pdf"
UNMATCHED_DIR = OUTPUT_DIR / "_unmatched"
REPORT_NAME = "reportFinal.html"
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

SUBJECT_IDENTIFIER_RE = re.compile(r"^\d{3}-\d{2}-\d{4}-\d$")
PATIENT_ID_RE = re.compile(r"Patient ID:\s*(.*?)\s{2,}")
DASHLESS_ID_RE = re.compile(r"^(\d{3})(\d{2})(\d{4})(\d)$")
IMAGE_DATA_RE = re.compile(r"base64,\s*([^\"]+)")

# Patient IDs corrected by hand, checked against sex/age and fundus images.
CORRECTED_IDS = {
    # There is no site 48; images and sex/age match 105-40-0312-2.
    "1054803122": "105-40-0312-2",
}

# Print CSS injected into a temporary copy of each report so Chrome lays it out
# like Firefox does. Firefox shrinks the page to fit when printing, so the
# Bootstrap 4 col-md-* columns (only active at >= 768px) stay side by side.
# Chrome lays out at the paper width (< 768px), stacks the right and left eye
# vertically and spills onto a second page. Here the col-md-* widths are applied
# regardless of width and the page is zoomed down until it fits one page.
PAGE_SIZE = "letter"
PAGE_MARGIN = "0.25in"
# Zoom levels tried in order; the first that gives a single page is kept.
# 0.63 fits every report seen so far; larger values spill onto a second page.
ZOOMS = (0.63, 0.60, 0.57, 0.54)
PRINT_CSS = """
<style id="render-pdfs-print-fix">
@page {{ size: {page_size}; margin: {page_margin}; }}
body {{ zoom: {zoom}; }}
.container {{ max-width: none; }}
.col-md-12 {{ flex: 0 0 100.0000%; max-width: 100.0000%; }}
.col-md-11 {{ flex: 0 0 91.6667%; max-width: 91.6667%; }}
.col-md-10 {{ flex: 0 0 83.3333%; max-width: 83.3333%; }}
.col-md-9 {{ flex: 0 0 75.0000%; max-width: 75.0000%; }}
.col-md-8 {{ flex: 0 0 66.6667%; max-width: 66.6667%; }}
.col-md-7 {{ flex: 0 0 58.3333%; max-width: 58.3333%; }}
.col-md-6 {{ flex: 0 0 50.0000%; max-width: 50.0000%; }}
.col-md-5 {{ flex: 0 0 41.6667%; max-width: 41.6667%; }}
.col-md-4 {{ flex: 0 0 33.3333%; max-width: 33.3333%; }}
.col-md-3 {{ flex: 0 0 25.0000%; max-width: 25.0000%; }}
.col-md-2 {{ flex: 0 0 16.6667%; max-width: 16.6667%; }}
.col-md-1 {{ flex: 0 0 8.3333%; max-width: 8.3333%; }}
</style>
<script>
// Chart.js animates bars up from zero; headless Chrome can print mid-animation.
if (window.Chart) {{ Chart.defaults.animation = false; }}
// The footer logo points at a Windows path (E:\\...) that cannot load. Firefox
// shows the alt text ("Artelus") instead; do the same rather than a broken icon.
document.addEventListener("DOMContentLoaded", function () {{
  document.querySelectorAll('img[src^="E:"]').forEach(function (img) {{
    img.replaceWith(document.createTextNode(img.alt || ""));
  }});
}});
</script>
"""

# Time Chrome lets the page run (jQuery, Chart.js) before printing, in ms.
VIRTUAL_TIME_BUDGET_MS = 10_000
TIMEOUT_SECONDS = 120
PDF_PAGE_RE = re.compile(rb"/Type\s*/Page\b(?!s)")


def get_patient_id(html_path: Path) -> str | None:
    """Return the Patient ID shown in the report, or None if not found."""
    text = html_path.read_text(errors="ignore")
    text = re.sub(r"<!--.*?-->", " ", text, flags=re.DOTALL)
    text = re.sub(r"<[^>]+>", " ", text)
    match = PATIENT_ID_RE.search(text)
    return match.group(1).strip() if match else None


def get_subject_identifier(patient_id: str) -> tuple[str | None, bool]:
    """Return (subject_identifier, converted) for a Patient ID.

    converted is True when the ID had to be corrected or have dashes added.
    """
    if SUBJECT_IDENTIFIER_RE.match(patient_id):
        return patient_id, False
    if patient_id in CORRECTED_IDS:
        return CORRECTED_IDS[patient_id], True
    if match := DASHLESS_ID_RE.match(patient_id):
        return "-".join(match.groups()), True
    return None, False


def get_image_fingerprint(html_path: Path) -> str:
    """Hash of all embedded images, to tell a re-saved exam from a new one."""
    images = IMAGE_DATA_RE.findall(html_path.read_text(errors="ignore"))
    return hashlib.sha256("".join(images).encode()).hexdigest()


def plan_jobs(html_paths: list[Path]) -> list[tuple[Path, Path, str]]:
    """Decide the PDF path and status for every report.

    Well-formed IDs claim their names first, so a converted ID never takes the
    plain name from a report that was entered correctly.
    """
    planned: list[tuple[Path, str | None, bool]] = []
    for html_path in html_paths:
        subject_identifier, converted = get_subject_identifier(
            get_patient_id(html_path) or ""
        )
        planned.append((html_path, subject_identifier, converted))
    planned.sort(key=lambda x: x[2])  # well-formed (False) before converted (True)

    jobs: list[tuple[Path, Path, str]] = []
    claimed: dict[str, list[Path]] = {}  # subject_identifier -> reports filed
    for html_path, subject_identifier, converted in planned:
        unmatched = UNMATCHED_DIR / f"{html_path.parent.name}.pdf"
        if subject_identifier is None:
            jobs.append((html_path, unmatched, "unmatched"))
            continue
        filed = claimed.setdefault(subject_identifier, [])
        fingerprint = get_image_fingerprint(html_path)
        same = next((p for p in filed if get_image_fingerprint(p) == fingerprint), None)
        if same is not None:
            jobs.append((html_path, unmatched, f"duplicate of {same.parent.name}"))
            continue
        suffix = f"_{len(filed) + 1}" if filed else ""
        status = f"converted from {html_path.parent.name}" if converted else "ok"
        filed.append(html_path)
        jobs.append((html_path, OUTPUT_DIR / f"{subject_identifier}{suffix}.pdf", status))
    return sorted(jobs)


def write_patched_copy(html_path: Path, tmp_dir: Path, zoom: float) -> Path:
    """Write a copy of the report with PRINT_CSS injected.

    A <base href> pointing at the original folder keeps the relative links to
    ../../Report/... working from the temporary location. The source file is
    never modified.
    """
    html = html_path.read_text(errors="ignore")
    base = f'<base href="{html_path.parent.as_uri()}/">'
    css = PRINT_CSS.format(page_size=PAGE_SIZE, page_margin=PAGE_MARGIN, zoom=zoom)
    html = re.sub(r"<head[^>]*>", lambda m: m.group(0) + base, html, count=1, flags=re.I)
    html = re.sub(r"</head>", lambda m: css + m.group(0), html, count=1, flags=re.I)
    patched = tmp_dir / "report.html"
    patched.write_text(html)
    return patched


def count_pages(pdf_path: Path) -> int:
    return len(PDF_PAGE_RE.findall(pdf_path.read_bytes()))


def print_to_pdf(html_path: Path, pdf_path: Path, zoom: float) -> int:
    """Print one HTML file to PDF with headless Chrome, return the page count."""
    # A separate profile per call lets several Chrome processes run at once.
    with tempfile.TemporaryDirectory(prefix="chrome-pdf-") as tmp:
        profile_dir = Path(tmp) / "profile"
        patched = write_patched_copy(html_path, Path(tmp), zoom)
        cmd = [
            CHROME,
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--allow-file-access-from-files",
            f"--user-data-dir={profile_dir}",
            "--no-pdf-header-footer",
            f"--virtual-time-budget={VIRTUAL_TIME_BUDGET_MS}",
            f"--print-to-pdf={pdf_path}",
            patched.as_uri(),
        ]
        subprocess.run(  # noqa: S603
            cmd, check=True, capture_output=True, timeout=TIMEOUT_SECONDS
        )
    if not pdf_path.exists() or pdf_path.stat().st_size == 0:
        raise RuntimeError(f"Chrome produced no PDF for {html_path}")
    return count_pages(pdf_path)


def render_pdf(html_path: Path, pdf_path: Path) -> tuple[float, int]:
    """Render at the largest zoom in ZOOMS that fits on one page.

    Returns the zoom used and the page count. If nothing fits, the PDF from the
    smallest zoom is kept and its page count (> 1) is reported.
    """
    pages = 0
    for zoom in ZOOMS:
        pages = print_to_pdf(html_path, pdf_path, zoom)
        if pages == 1:
            break
    return zoom, pages


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args()

    OUTPUT_DIR.mkdir(exist_ok=True)
    UNMATCHED_DIR.mkdir(exist_ok=True)

    html_paths = sorted(SOURCE_DIR.glob(f"*/{REPORT_NAME}"))
    jobs = plan_jobs(html_paths)

    results: list[dict[str, str]] = []
    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        futures = {}
        for html_path, pdf_path, status in jobs:
            row = {"folder": html_path.parent.name,
                   "pdf": str(pdf_path.relative_to(BASE_DIR)), "status": status,
                   "zoom": "", "pages": ""}
            if pdf_path.exists() and not args.overwrite:
                row["status"] = f"{status} (skipped, exists)"
                results.append(row)
                continue
            futures[executor.submit(render_pdf, html_path, pdf_path)] = row
        for n, future in enumerate(as_completed(futures), start=1):
            row = futures[future]
            try:
                zoom, pages = future.result()
            except Exception as e:  # noqa: BLE001
                row["status"] = f"error: {e}"
            else:
                row.update(zoom=f"{zoom:.2f}", pages=str(pages))
                if pages != 1:
                    row["status"] = f"{row['status']} (does not fit one page)"
            print(f"[{n}/{len(futures)}] {row['status']:10} zoom={row['zoom']} "
                  f"pages={row['pages']} {row['pdf']}")
            results.append(row)

    manifest = OUTPUT_DIR / "manifest.csv"
    with manifest.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["folder", "pdf", "status", "zoom", "pages"])
        writer.writeheader()
        writer.writerows(sorted(results, key=lambda r: r["folder"]))
    errors = [r for r in results if r["status"].startswith("error")]
    print(f"\n{len(results)} reports, {len(errors)} errors. Manifest: {manifest}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())

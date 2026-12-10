"""Build a dataframe of the data shown on each Artelus retinopathy report.

One row per exam. A subject with one exam has one row; a subject with more than
one exam has one row per exam, told apart by exam_count (1, 2, ...).

Reports are chosen exactly as render_pdfs.py files them (same subject_identifier,
same exam numbering as the _2 suffix): only reports filed in pdf/ are included.
Duplicates, malformed IDs and test/demo records left in pdf/_unmatched/ are not.

Each report has two columns of results, the first labelled "Right eye" and the
second "Left eye". Columns are assigned to right_*/left_* by position. A few
reports carry the same label on both columns; for those, eye_label_mismatch is
True and the labels as printed are kept in right_eye_label / left_eye_label.

Patient Name and Contact No are not extracted (PII; Contact No is always empty).
Doctor Remarks are empty on every report and are not extracted either.

Usage:
    uv run --with pandas --with pyarrow python report_data.py
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

from render_pdfs import BASE_DIR, OUTPUT_DIR, SOURCE_DIR, get_patient_id, plan_jobs

CSV_PATH = BASE_DIR / "data" / "retinopathy_reports.csv"
PARQUET_PATH = CSV_PATH.with_suffix(".parquet")

CHART_LABELS = ("DR0", "DR1", "DR2", "DR3", "DR4", "Glaucoma", "AMD")
REFERRAL_BOXES = {
    "DR_Non-Referable": "Non Referable",
    "DR_Referable": "Referable",
    "DR_Urgently-Referable": "Urgently Referable",
}
EYES = ("right", "left")  # column 1, column 2

COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
TAG_RE = re.compile(r"<[^>]+>")
EYE_COLUMN_RE = re.compile(r'<div class="col-md-6">')
CHECKBOX_RE = re.compile(r'<input id="([\w-]+)" type="checkbox"[^>]*?(checked="checked")?\s*>')
CANVAS_RE = re.compile(r'<canvas id = "barChart_(\w+)"')
EYE_TEXT_RE = re.compile(r'class="newreporteyetext">([^<]*)<')
CHART_CONFIG_RE = re.compile(
    r"const config_(\w+) = \{.*?labels:\s*\[([^\]]*)\].*?data:\s*\[([^\]]*)\]", re.DOTALL
)


def to_text(html: str) -> str:
    return re.sub(r"\s+", " ", TAG_RE.sub(" ", html)).strip()


def get_field(text: str, label: str, next_labels: str) -> str | None:
    """Value printed after `label:` up to the next known label."""
    match = re.search(rf"{label}:\s*(.*?)\s*(?:{next_labels}|$)", text)
    return match.group(1).strip() or None if match else None


def get_result(text: str, name: str) -> str | None:
    """Overall result sentence, without the *KINDLY CORRELATE CLINICALLY* tag."""
    match = re.search(rf"{name} RESULT:\s*(.*?)\s*\*KINDLY CORRELATE CLINICALLY\*", text)
    return match.group(1).strip() if match else None


def get_chart_data(html: str) -> dict[str, dict[str, float]]:
    """Chart scores by chart suffix, e.g. {"DR_Level1": {"DR0": 100.0, ...}}."""
    charts = {}
    for suffix, labels, data in CHART_CONFIG_RE.findall(html):
        names = [label.strip().strip("'\"") for label in labels.split(",")]
        if tuple(names) != CHART_LABELS:
            raise ValueError(f"Unexpected chart labels {names}")
        charts[suffix] = dict(zip(names, (float(v) for v in data.split(",")), strict=True))
    return charts


def parse_eye(column_html: str, charts: dict[str, dict[str, float]]) -> dict[str, Any]:
    """Results for one eye column of the report."""
    checked = {box for box, is_checked in CHECKBOX_RE.findall(column_html) if is_checked}
    dr_grades = [int(box[2]) for box in checked if re.fullmatch(r"DR[0-4]", box)]
    referrals = [label for box, label in REFERRAL_BOXES.items() if box in checked]
    eye_text = EYE_TEXT_RE.search(column_html).group(1)
    label, status = (part.strip() for part in eye_text.split(":", 1))
    scores = charts[CANVAS_RE.search(column_html).group(1)]
    return {
        "eye_label": label,
        "status": status,
        "dr_grade": max(dr_grades) if dr_grades else None,
        "glaucoma": "Glaucoma" in checked,
        "amd": "ARMD" in checked,
        "dr_referral": "; ".join(referrals) or None,
        **{f"score_{name.lower()}": scores[name] for name in CHART_LABELS},
    }


def parse_report(html_path: Path) -> dict[str, Any]:
    """One record for one reportFinal.html."""
    html = COMMENT_RE.sub("", html_path.read_text(errors="ignore"))
    text = to_text(html)
    gender_age = get_field(text, "Gender/Age", "Contact No|Patient|DR RESULT")
    gender, _, age = (gender_age or "").partition("/")
    report_date = get_field(text, "Date", "Patient|Phone|Website")

    record: dict[str, Any] = {
        "source_folder": html_path.parent.name,
        "patient_id_as_entered": get_patient_id(html_path),
        "report_date": datetime.strptime(report_date, "%m/%d/%Y").date(),  # noqa: DTZ007
        "gender": gender or None,
        "age": int(age) if age.isdigit() else None,
        "dr_result": get_result(text, "DR"),
        "glaucoma_result": get_result(text, "Glaucoma"),
        "amd_result": get_result(text, "AMD"),
    }
    charts = get_chart_data(html)
    columns = EYE_COLUMN_RE.split(html)[1:]
    if len(columns) != len(EYES):
        raise ValueError(f"{html_path}: expected 2 eye columns, found {len(columns)}")
    for eye, column_html in zip(EYES, columns, strict=True):
        record |= {f"{eye}_{k}": v for k, v in parse_eye(column_html, charts).items()}
    return record


def get_reports() -> pd.DataFrame:
    """Dataframe of all reports filed in pdf/, one row per exam."""
    jobs = plan_jobs(sorted(SOURCE_DIR.glob("*/reportFinal.html")))
    records = [
        {
            "subject_identifier": pdf_path.stem.split("_")[0],
            "exam_count": int(pdf_path.stem.partition("_")[2] or 1),
            "pdf": pdf_path.name,
            **parse_report(html_path),
        }
        for html_path, pdf_path, _ in jobs
        if pdf_path.parent == OUTPUT_DIR
    ]
    return (
        pd.DataFrame.from_records(records)
        .assign(
            report_date=lambda df: pd.to_datetime(df["report_date"]),
            age=lambda df: df["age"].astype("Int64"),
            right_dr_grade=lambda df: df["right_dr_grade"].astype("Int64"),
            left_dr_grade=lambda df: df["left_dr_grade"].astype("Int64"),
            eye_label_mismatch=lambda df: (df["right_eye_label"] != "Right eye")
            | (df["left_eye_label"] != "Left eye"),
            exam_total=lambda df: df.groupby("subject_identifier")["exam_count"]
            .transform("max"),
        )
        .sort_values(["subject_identifier", "exam_count"])
        .reset_index(drop=True)
    )


def main() -> None:
    df = get_reports()
    CSV_PATH.parent.mkdir(exist_ok=True)
    df.to_csv(CSV_PATH, index=False)
    df.to_parquet(PARQUET_PATH, index=False)
    print(f"{len(df)} exams, {df['subject_identifier'].nunique()} subjects")
    print(f"  {CSV_PATH}\n  {PARQUET_PATH}")


if __name__ == "__main__":
    main()

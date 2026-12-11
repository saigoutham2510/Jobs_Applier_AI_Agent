"""Per-job truthful resume tailoring with Gemini + clean recruiter-standard PDF generation (fpdf2)."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

from fpdf import FPDF
from openai import AsyncOpenAI

from aihawk.database import Job
from aihawk.llm import structured

TAILOR_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "headline": {"type": "string"},
        "summary": {"type": "string"},
        "skill_groups": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "category": {"type": "string"},
                    "items": {"type": "string"},
                },
                "required": ["category", "items"],
                "additionalProperties": False,
            },
        },
        "experience": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "company": {"type": "string"},
                    "role": {"type": "string"},
                    "location": {"type": "string"},
                    "dates": {"type": "string"},
                    "bullets": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["company", "role", "location", "dates", "bullets"],
                "additionalProperties": False,
            },
        },
        "education": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["headline", "summary", "skill_groups", "experience", "education"],
    "additionalProperties": False,
}

SYSTEM_PROMPT = (
    "You are a senior technical resume writer tailoring a candidate's resume for a specific job posting. "
    "STRICT TRUTHFULNESS RULES: "
    "1) Keep ONLY the candidate's real employers, real dates, real locations, real degrees, and real accomplishments from the source CV. "
    "2) NEVER invent companies, degrees, dates, certifications, or fake skills not supported by the source CV. "
    "3) Tailor the headline, 3-sentence professional summary, skill group ordering, and bullet wording to emphasize the most relevant "
    "experience and keywords for the target company and role. "
    "4) Keep concise and impactful so the PDF fits cleanly on 1 to 2 pages (4-5 skill groups, 3-5 bullets for recent roles, 1-2 bullets for older roles)."
)


def _clean_latin1(text: str) -> str:
    """Replace Unicode punctuation with clean Latin-1 equivalents for standard PDF fonts."""
    replacements = {
        "\u2013": "-",
        "\u2014": " - ",
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u2022": "-",
        "\u2026": "...",
        "\u00a0": " ",
    }
    for src, dst in replacements.items():
        text = text.replace(src, dst)
    return text.encode("latin-1", "replace").decode("latin-1")


def _slug(company: str, job_id: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "_", (company or "company").lower()).strip("_")[:28] or "job"
    short_hash = hashlib.sha1((job_id or company).encode("utf-8")).hexdigest()[:8]
    return f"{base}_{short_hash}"


def _render_pdf(data: dict[str, Any], out_path: Path) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    pdf = FPDF(format="Letter")
    pdf.set_auto_page_break(auto=True, margin=12)
    pdf.set_margins(13, 11, 13)
    pdf.add_page()

    # Header
    pdf.set_x(pdf.l_margin)
    pdf.set_font("Helvetica", "B", 16)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(0, 7, "SAI GOUTHAM GOUREDDY", align="C", new_x="LMARGIN", new_y="NEXT")

    pdf.set_x(pdf.l_margin)
    pdf.set_font("Helvetica", "B", 9.5)
    pdf.set_text_color(30, 58, 138)
    pdf.multi_cell(0, 4.5, _clean_latin1(data.get("headline") or "Senior Software Engineer"), align="C", new_x="LMARGIN", new_y="NEXT")

    pdf.set_x(pdf.l_margin)
    pdf.set_font("Helvetica", "", 8.5)
    pdf.set_text_color(71, 85, 105)
    pdf.multi_cell(0, 4.5, "gsaigouthamreddy@gmail.com | 816-548-0093 | Parsippany, NJ, USA | linkedin.com/in/saigouthamreddy", align="C", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(2)

    def section(title: str) -> None:
        pdf.ln(1.5)
        pdf.set_font("Helvetica", "B", 10)
        pdf.set_text_color(15, 23, 42)
        pdf.cell(0, 5, title.upper(), new_x="LMARGIN", new_y="NEXT")
        y = pdf.get_y()
        pdf.set_draw_color(30, 58, 138)
        pdf.set_line_width(0.4)
        pdf.line(pdf.l_margin, y, pdf.w - pdf.r_margin, y)
        pdf.ln(2)

    # Summary
    section("Professional Summary")
    pdf.set_font("Helvetica", "", 9.2)
    pdf.set_text_color(17, 24, 39)
    pdf.set_x(pdf.l_margin)
    pdf.multi_cell(0, 4.3, _clean_latin1(data.get("summary") or ""), new_x="LMARGIN", new_y="NEXT")

    # Skills
    section("Core Technical Skills")
    for grp in data.get("skill_groups") or []:
        cat = _clean_latin1(grp.get("category") or "")
        items = _clean_latin1(grp.get("items") or "")
        pdf.set_x(pdf.l_margin)
        pdf.set_font("Helvetica", "", 9)
        pdf.multi_cell(0, 4.3, f"**{cat}:** {items}", markdown=True, new_x="LMARGIN", new_y="NEXT")

    # Experience
    section("Professional Experience")
    for exp in data.get("experience") or []:
        company = _clean_latin1(exp.get("company") or "")
        role = _clean_latin1(exp.get("role") or "")
        loc = _clean_latin1(exp.get("location") or "")
        dates = _clean_latin1(exp.get("dates") or "")
        pdf.ln(1)
        pdf.set_font("Helvetica", "B", 9.5)
        pdf.set_text_color(15, 23, 42)
        left = f"{company} | {role}" if role else company
        right = f"{loc} | {dates}" if loc and dates else (dates or loc)
        pdf.cell(125, 4.8, left[:85])
        pdf.set_font("Helvetica", "", 8.5)
        pdf.set_text_color(71, 85, 105)
        pdf.cell(0, 4.8, right, align="R", new_x="LMARGIN", new_y="NEXT")

        pdf.set_font("Helvetica", "", 9)
        pdf.set_text_color(17, 24, 39)
        for bullet in exp.get("bullets") or []:
            pdf.set_x(pdf.l_margin + 3)
            pdf.multi_cell(pdf.w - pdf.l_margin - pdf.r_margin - 3, 4.1, "- " + _clean_latin1(bullet), new_x="LMARGIN", new_y="NEXT")

    # Education
    section("Education")
    pdf.set_font("Helvetica", "", 9)
    pdf.set_text_color(17, 24, 39)
    for edu in data.get("education") or []:
        pdf.set_x(pdf.l_margin)
        pdf.multi_cell(0, 4.3, _clean_latin1(edu), new_x="LMARGIN", new_y="NEXT")

    pdf.output(str(out_path))
    return out_path


async def tailor_resume_for_job(
    client: AsyncOpenAI,
    model: str,
    base_cv_text: str,
    job: Job,
    profile_dir: Path,
) -> tuple[Path, str]:
    """Generate a tailored recruiter-named PDF for `job`. Returns (absolute_pdf_path, relative_key_under_profile_dir)."""
    user_prompt = (
        f"TARGET JOB:\n"
        f"Company: {job.company}\n"
        f"Title: {job.title}\n"
        f"Location: {job.location}\n"
        f"Description:\n{(job.description or '(No full description provided; tailor to company and title.)')[:6000]}\n\n"
        f"CANDIDATE SOURCE CV:\n{base_cv_text[:10000]}"
    )
    tailored = await structured(client, model, SYSTEM_PROMPT, user_prompt, "tailored_resume", TAILOR_SCHEMA)
    folder = _slug(job.company, job.id)
    rel_key = f"tailored/{folder}/Sai_Goutham_Goureddy_Resume.pdf"
    out_path = (profile_dir / rel_key).resolve()
    _render_pdf(tailored, out_path)
    return out_path, rel_key

#!/usr/bin/env python3
"""Build report.pdf and the ZIP that is handed in with it.

    python3 docs/report/package.py

Writes docs/report/report.pdf and docs/report/dist/<ZIP_NAME>. The ZIP keeps the repository's relative paths
(report/, presentation/) so every script in it still runs, and adds a stand-alone PDF and PNG of each figure under
figures/. Needs xelatex, latexmk, bibtex, pdftoppm and rsvg-convert.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
DOCS, ROOT = HERE.parent, HERE.parents[1]
ZIP_NAME = "IoT-final-report_R14922195_R14942090.zip"
PNG_DPI = 400  # the course asks for at least 300
DIAGRAMS = ("overview", "endpoint", "network", "backend", "logic")
TEX_FIGURES = {  # figure file -> width it is drawn for
    "fig-photo": "240pt", "fig-compare": "499pt", "fig-forecast": "240pt", "fig-pages": "499pt",
    "chart-timeline": "499pt", "chart-gantt": "240pt",
}
REPORT_SOURCES = ("main.tex", "references.bib", "README.md", "package.py")
PRESENTATION_SOURCES = ("architecture.py", "assets/rpi-demo.jpg", "assets/rpi-demo-slide.jpg")
EVIDENCE = {
    "evidence/rhr-forecast/PROTOCOL.md": "track-b/rhr_distribution_short/PROTOCOL.md",
    "evidence/rhr-forecast/PROTOCOL-base.md": "track-b/rhr_distribution/PROTOCOL.md",
    "evidence/rhr-forecast/PROTOCOL_ENV.md": "track-b/rhr_distribution_short/PROTOCOL_ENV.md",
    "evidence/rhr-forecast/PROTOCOL_ENV-base.md": "track-b/rhr_distribution_env/PROTOCOL.md",
    "evidence/rhr-forecast/README.md": "track-b/rhr_distribution_short/README.md",
    "model/risk_distribution_model.synthetic.json": "track-a/cloud/tests/fixtures/risk_distribution_model.json",
    "model/risk-distribution-format.md": "docs/track-a/risk-distribution.md",
}
WRAPPER = r"""\documentclass[border=3pt]{standalone}
\usepackage{xeCJK,graphicx,pgfplots}
\pgfplotsset{compat=1.18}
\usetikzlibrary{calc}
\setCJKmainfont{PingFang TC}
\setCJKmonofont{PingFang TC}
\xeCJKDeclareCharClass{CJK}{"2460->"2473}
\input{figures/chart-style.tex}
\setlength{\textwidth}{%(width)s}\setlength{\columnwidth}{%(width)s}
\begin{document}\input{figures/%(name)s.tex}\end{document}
"""


def run(*command: str, cwd: Path) -> None:
    result = subprocess.run(command, cwd=cwd, capture_output=True, text=True, errors="replace")
    if result.returncode:
        sys.exit(f"{' '.join(command)} failed:\n{result.stdout[-3000:]}{result.stderr[-1000:]}")


def png(pdf: Path) -> Path:
    run("pdftoppm", "-r", str(PNG_DPI), "-png", "-singlefile", str(pdf), str(pdf.with_suffix("")), cwd=pdf.parent)
    return pdf.with_suffix(".png")


def build_report(work: Path) -> Path:
    run("latexmk", "-xelatex", "-interaction=nonstopmode", "-halt-on-error", f"-outdir={work}", "main.tex", cwd=HERE)
    return Path(shutil.copyfile(work / "main.pdf", HERE / "report.pdf"))


def standalone_figures(work: Path) -> list[Path]:
    files: list[Path] = []
    for name, width in TEX_FIGURES.items():
        (work / f"{name}.tex").write_text(WRAPPER % {"name": name, "width": width}, encoding="utf-8")
        run("xelatex", "-interaction=nonstopmode", "-halt-on-error", f"-output-directory={work}", str(work / f"{name}.tex"), cwd=HERE)
        files += [work / f"{name}.pdf", png(work / f"{name}.pdf")]
    for name in DIAGRAMS:
        pdf = Path(shutil.copyfile(HERE / "figures" / f"diagram-{name}.pdf", work / f"diagram-{name}.pdf"))
        files += [pdf, png(pdf), HERE / "figures" / f"diagram-{name}.svg"]
    return files


def main() -> None:
    with tempfile.TemporaryDirectory() as folder:
        work = Path(folder)
        entries: dict[str, Path] = {"report.pdf": build_report(work), "MANIFEST.md": HERE / "MANIFEST.md"}
        entries |= {f"figures/{file.name}": file for file in standalone_figures(work)}
        entries |= {f"originals/{file.name}": file for file in (
            DOCS / "presentation/assets/rpi-demo.jpg", HERE / "figures/captures/compare-2026-12-22.png",
            HERE / "figures/captures/forecast-2026-12-24.png")}
        entries |= {f"report/{name}": HERE / name for name in REPORT_SOURCES}
        entries |= {f"report/{file.relative_to(HERE)}": file for part in ("data", "figures", "figures/captures")
                    for file in sorted((HERE / part).iterdir()) if file.is_file()}
        entries |= {f"presentation/{name}": DOCS / "presentation" / name for name in PRESENTATION_SOURCES}
        entries |= {f"presentation/icons/{file.name}": file for file in sorted((DOCS / "presentation/icons").iterdir())}
        entries |= {name: ROOT / source for name, source in EVIDENCE.items()}
        target = HERE / "dist" / ZIP_NAME
        target.parent.mkdir(exist_ok=True)
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, source in sorted(entries.items()):
                archive.write(source, name)
        print(f"wrote {HERE / 'report.pdf'}\nwrote {target} ({target.stat().st_size / 1e6:.1f} MB, {len(entries)} files)")


if __name__ == "__main__":
    main()

"""Run the real pipeline entry points against synthetic external responses."""

import csv
import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from openpyxl import load_workbook


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).with_name("fixtures")


class PipelineAcceptanceTest(unittest.TestCase):
    def test_clean_run_from_study_to_dossier(self):
        with TemporaryDirectory(prefix="radar-acceptance-") as temp:
            sandbox = Path(temp).resolve()
            project = sandbox / "radar_full_run"
            project.mkdir()
            for name in ("pipeline", "trial_discovery", "patient_stats"):
                shutil.copytree(ROOT / name, project / name, ignore=shutil.ignore_patterns("__pycache__"))
            for name in ("src", "config", "certs"):
                relative = Path("competitor_collector") / name
                shutil.copytree(ROOT / relative, project / relative, ignore=shutil.ignore_patterns("__pycache__"))
            for name in ("arca_pack_calculator.py", "drug_card.py", "gigachat_client.py", "pipeline_metrics.py"):
                shutil.copy2(ROOT / name, project / name)
            fixtures = sandbox / "fixtures"
            shutil.copytree(FIXTURES, fixtures, ignore=shutil.ignore_patterns("__pycache__"))

            work = sandbox / "run"
            env = {key: value for key, value in os.environ.items()
                   if not key.startswith(("GIGACHAT_", "PYTHON"))}
            env.update(PYTHONPATH=os.pathsep.join(map(str, (fixtures, project))),
                       PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8",
                       GIGACHAT_AUTHORIZATION_KEY="fixture-key", GIGACHAT_API_BASE="https://fixture.invalid")

            def run_python(*arguments):
                result = subprocess.run([sys.executable, "-X", "utf8", *arguments],
                                        cwd=project, env=env, stdin=subprocess.DEVNULL, encoding="utf-8",
                                        capture_output=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

            run_python("-c", "import sys; assert 'sitecustomize' in sys.modules; "
                             "import arca_pack_calculator as arca; "
                             "assert arca.query_arca.__module__ == 'sitecustomize'")
            self.assertFalse(work.exists())
            common = ("pipeline/main.py", "--work-dir", str(work), "--top", "1")
            run_python(*common, "--prepare-only", "--months", "1")
            self.assertTrue((work / "radar.db").is_file())
            self.assertTrue((work / "radar_snapshot.xlsx").is_file())

            cohort_map = work / "cohort_map.csv"
            with cohort_map.open(encoding="utf-8-sig", newline="") as handle:
                reader = csv.DictReader(handle, delimiter=";")
                columns = reader.fieldnames
                rows = list(reader)
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertEqual((row["molecule"], row["cohort_id"], row["status"], row["evidence_ids"]),
                             ("Radarexib", "mcrpc", "hypothesis", "NCT99999999"))
            row.update(status="confirmed", reviewer="Acceptance fixture", reviewed_at="2026-12-04")
            with cohort_map.open("w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.DictWriter(handle, columns, delimiter=";")
                writer.writeheader()
                writer.writerows(rows)

            run_python(*common, "--resume-after-review", "--patient-method", "llm", "--patient-year", "2025",
                       "--pack-days", "365")
            with (work / "cohort_patients.csv").open(encoding="utf-8-sig", newline="") as handle:
                estimate, = csv.DictReader(handle, delimiter=";")
            self.assertEqual((estimate["status"], estimate["patients"]), ("estimate", "120"))

            competitor_run, = (work / "competitor_runs").glob("run_*")
            competitors = json.loads((competitor_run / "competitors.json").read_text(encoding="utf-8"))
            self.assertEqual((competitors["molId"], competitors["cohortId"]), (row["mol_id"], "mcrpc"))
            self.assertEqual(competitors["counts"]["grlsRecords"], 2)
            self.assertEqual(competitors["counts"]["priceRecords"], 1)
            self.assertTrue((competitor_run / "report.html").is_file())

            pack_file = work / "pack_calculations" / f"{row['mol_id']}__mcrpc.json"
            calculation = json.loads(pack_file.read_text(encoding="utf-8"))
            self.assertEqual(calculation["status"], "calculated_from_extracted_regimen")
            self.assertEqual(calculation["presentations"][0]["packs"], 25)

            dossier = work / "dossiers" / f"{row['mol_id']}.xlsx"
            workbook = load_workbook(dossier)
            try:
                self.assertEqual(workbook["Когорты"]["B2"].value, "confirmed")
                self.assertEqual(workbook["Когорты"]["H2"].value, 120)
                self.assertEqual(workbook["Конкуренты"]["C2"].value, "Энзалутамид")
                self.assertEqual(workbook["Упаковки"]["K2"].value, 25)
                inputs = workbook["Вводные"]
                packs_row = next(cell.row for cell in inputs["B"]
                                 if "Упаковок на пациента в год" in str(cell.value))
                self.assertEqual(inputs.cell(packs_row, 3).value, 25)
                self.assertEqual(inputs.cell(packs_row, 8).value, "условное допущение")
                link = workbook["Упаковки"]["N2"].hyperlink.target
                self.assertEqual((dossier.parent / link).resolve(), pack_file)
            finally:
                workbook.close()

            metrics = load_workbook(work / "pipeline_metrics.xlsx", read_only=True)
            try:
                values = {(stage, metric): value for stage, metric, value, _, _ in
                          metrics["Pipeline metrics"].iter_rows(min_row=2, values_only=True)}
                for key in (("Stage 1", "Studies in latest snapshot"), ("Cohort map", "Confirmed rows"),
                            ("Patient estimates", "gigachat: estimate"), ("Competitors", "GRLS records"),
                            ("Pack calculations", "Calculated pairs"),
                            ("Pack calculations", "Calculated presentations"), ("Dossiers", "Draft workbooks")):
                    self.assertEqual(values[key], 2 if key == ("Competitors", "GRLS records") else 1, key)
                self.assertEqual(values[("Pack calculations", "Source errors")], 0)
            finally:
                metrics.close()
            env["RADAR_TEST_NONINTERACTIVE"] = "1"
            run_python(*common, "--competitors-only", "--pair", row["mol_id"], row["cohort_id"],
                       "--accept-candidates", "--active-grls")
            report, = [
                path for path in (work / "competitor_runs").glob("run_*/report.html")
                if path.parent != competitor_run
            ]
            filtered = json.loads(report.with_name("competitors.json").read_text(encoding="utf-8"))
            self.assertEqual([item["registryFileStatus"] for item in filtered["grlsProducts"]],
                             ["registry-Действующий"])
            self.assertEqual(filtered["counts"]["priceRecords"], 1)
            self.assertFalse((project / "runs").exists())


if __name__ == "__main__":
    unittest.main()

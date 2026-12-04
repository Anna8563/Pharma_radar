"""Generate, review, and collect competitor candidates in a separate run directory."""

import argparse
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from collect import DEFAULT_CONFIG, normalize
from report import render_report


SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR.parents[1]))
from pipeline_metrics import DEFAULT_RUN_DIR, update_metrics

DEFAULT_RUNS = DEFAULT_RUN_DIR / "competitor_runs"


def write_json(path, value):
    with path.open("x", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def read_names(path):
    names = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(names, list) or any(
        not isinstance(name, str) or not normalize(name) for name in names
    ):
        raise ValueError(f"{path.name} должен содержать JSON-массив названий.")
    return [name.strip() for name in names]


def normalize_candidates(names, profile):
    aliases = {}
    for medicine in profile.get("medicines", []):
        inn = medicine["inn"]
        for term in [inn, *medicine.get("aliases", [])]:
            aliases.setdefault(normalize(term), set()).add(inn)

    candidates = {}
    for name in names:
        matches = aliases.get(normalize(name), set())
        canonical = next(iter(matches)) if len(matches) == 1 else name
        candidates.setdefault(normalize(canonical), canonical)
    return list(candidates.values())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("drug", help="Исходный препарат для отчёта и запроса GigaChat")
    parser.add_argument("--mol-id")
    parser.add_argument("--cohort-id")
    parser.add_argument("--cohort", help="Когорта для метаданных запуска")
    parser.add_argument("--metrics-dir", type=Path, help="Каталог pipeline_metrics.xlsx")
    parser.add_argument("--query", help="Свой текст запроса к GigaChat")
    parser.add_argument("--config", type=Path, help="Профиль сбора с заданным направлением")
    parser.add_argument("--indication", help="Показание для запроса GigaChat и отчёта")
    parser.add_argument("--names", type=Path, help="Готовый JSON для повторного сбора без запроса GigaChat")
    parser.add_argument("--accept-candidates", action="store_true",
                        help="Подтвердить список кандидатов без запроса в консоли")
    parser.add_argument("--active-grls", action="store_true",
                        help="Читать только файл «Действующий» в архиве ГРЛС")
    parser.add_argument("--runs-dir", type=Path, default=DEFAULT_RUNS, help="Каталог запусков с LLM")
    args = parser.parse_args()
    drug = args.drug.strip()
    if not drug or (args.query is not None and not args.query.strip()):
        parser.error("Укажите исходный препарат и непустой текст запроса.")
    if args.names and args.query is not None:
        parser.error("--names и --query используются в разных режимах.")

    if args.indication is not None and not args.indication.strip():
        parser.error("--indication не должен быть пустым.")

    try:
        profile_path = args.config or DEFAULT_CONFIG
        profile = json.loads(profile_path.read_text(encoding="utf-8-sig"))
        profile_indication = profile["indication"]
        indication = args.indication.strip() if args.indication else (
            profile_indication if args.config else None
        )
        profile["indication"] = indication or f"Конкуренты препарата {drug}"
        if not indication or normalize(indication) != normalize(profile_indication):
            profile.pop("indicationCode", None)
            profile.pop("cohorts", None)
            for medicine in profile.get("medicines", []):
                medicine.pop("cohorts", None)
        args.runs_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        run_dir = args.runs_dir.resolve() / f"run_{stamp}_{uuid4().hex[:8]}"
        run_dir.mkdir()
        print(f"Папка запуска: {run_dir}", flush=True)

        draft = run_dir / "candidates_review.json"
        metadata = {"inputDrug": drug, "indication": indication, "candidateSource": "file"}
        if args.mol_id and args.cohort_id:
            metadata.update(molId=args.mol_id, cohortId=args.cohort_id)
        if args.cohort:
            metadata["cohort"] = args.cohort
        if args.names:
            write_json(draft, normalize_candidates(read_names(args.names), profile))
        else:
            query = args.query or (
                f"Определи конкурентные препараты в РФ для {drug}. "
                + (f"Показание: {indication}. " if indication else "")
                + "Выведи список МНН."
            )
            metadata.update(candidateSource="GigaChat", query=query)
            write_json(run_dir / "request.json", metadata)
            raw = run_dir / "candidates_raw.json"
            command = [sys.executable, str(SCRIPT_DIR / "suggest_competitors.py"),
                       query, "--output", str(raw)]
            print("GigaChat: запрашиваю список кандидатов…", flush=True)
            subprocess.run(command, check=True)
            write_json(draft, normalize_candidates(read_names(raw), profile))

        if args.names:
            write_json(run_dir / "request.json", metadata)
        print(f"Кандидаты: {json.dumps(read_names(draft), ensure_ascii=False)}")
        if not args.accept_candidates:
            print(f"При необходимости измените и сохраните файл {draft}")
        while not args.accept_candidates:
            answer = input("Продолжить сбор? [да/нет]: ").strip().casefold()
            if answer == "нет":
                print("Сбор не запущен. Список сохранён.")
                return 0
            if answer != "да":
                print("Введите «да» или «нет».")
                continue
            try:
                names = normalize_candidates(read_names(draft), profile)
                if not names:
                    raise ValueError("Список пуст. Добавьте хотя бы одно МНН.")
            except (OSError, ValueError) as error:
                print(error)
                continue
            break
        else:
            names = read_names(draft)
            if not names:
                raise ValueError("Список кандидатов пуст. Укажите МНН или повторите подбор.")

        final_names = run_dir / "candidates_final.json"
        write_json(final_names, names)
        run_profile = run_dir / "collection_profile.json"
        write_json(run_profile, profile)
        source_options = ("--active-grls",) if args.active_grls else ()
        subprocess.run([
            sys.executable, str(SCRIPT_DIR / "collect_from_candidates.py"),
            "--config", str(run_profile), "--names", str(final_names), "--output", str(run_dir), *source_options,
        ], check=True)
        result_path = run_dir / "competitors.json"
        data = json.loads(result_path.read_text(encoding="utf-8"))
        data["inputDrug"] = drug
        if args.mol_id and args.cohort_id:
            data.update(molId=args.mol_id, cohortId=args.cohort_id)
        if args.cohort:
            data["inputCohort"] = args.cohort
        staged_result = run_dir / "competitors.tmp"
        write_json(staged_result, data)
        staged_result.replace(result_path)
        report = run_dir / "report.html"
        with report.open("x", encoding="utf-8") as handle:
            handle.write(render_report(data))
        if args.metrics_dir:
            source = f"{run_dir.name}/{result_path.name}"
            counts = data["counts"]
            update_metrics(args.metrics_dir, "Competitors", [
                ("Input drug", drug, source),
                ("Selected cohort", args.cohort, source),
                ("Candidate medicines", counts["configuredMedicines"], source),
                ("GRLS records", counts["grlsRecords"], source),
                ("Price records", counts["priceRecords"], source),
                ("Purchase contracts", counts["purchaseContracts"], source),
            ])
        print(f"Отчёт: {report}")
        return 0
    except (OSError, ValueError, KeyError, TypeError, EOFError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Сценарий остановлен: {error}\n")


if __name__ == "__main__":
    sys.exit(main())

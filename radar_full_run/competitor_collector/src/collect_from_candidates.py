"""Run the standard collector using a saved list of candidate INNs."""

import argparse
import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from collect import DEFAULT_CONFIG, normalize


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--names", type=Path, required=True, help="JSON-массив МНН")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="Исходный профиль сбора")
    parser.add_argument("--output", type=Path, required=True, help="Папка результатов")
    parser.add_argument("--only-eis", action="store_true", help="Собрать только ЕИС")
    parser.add_argument("--active-grls", action="store_true", help="Читать только файл «Действующий» в архиве ГРЛС")
    args = parser.parse_args()

    try:
        names = json.loads(args.names.read_text(encoding="utf-8-sig"))
        config = json.loads(args.config.read_text(encoding="utf-8-sig"))
        if not isinstance(names, list) or not names or any(
            not isinstance(name, str) or not normalize(name) for name in names
        ):
            raise ValueError("--names должен содержать непустой JSON-массив МНН.")
        if not isinstance(config, dict):
            raise ValueError("--config должен содержать JSON-объект.")
        unique_names = {normalize(name): name.strip() for name in names}
        profile_medicines = {normalize(item["inn"]): item for item in config.get("medicines", [])}
        config["medicines"] = [
            profile_medicines.get(canonical, {"inn": name})
            for canonical, name in unique_names.items()
        ]

        with TemporaryDirectory(prefix="pharma-candidates-") as directory:
            profile = Path(directory) / "profile.json"
            profile.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
            command = [
                sys.executable, str(Path(__file__).resolve().with_name("collect.py")),
                "--config", str(profile), "--output", str(args.output),
            ]
            if args.only_eis:
                command.append("--only-eis")
            if args.active_grls:
                command.append("--active-grls")
            return subprocess.run(command, check=False).returncode
    except (OSError, ValueError) as error:
        parser.exit(1, f"Ошибка: {error}\n")


if __name__ == "__main__":
    sys.exit(main())

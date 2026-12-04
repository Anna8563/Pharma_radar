"""Подобрать список МНН через GigaChat."""

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from gigachat_client import GigaChatError, make_client


NAMES_SCHEMA = {
    "type": "object",
    "properties": {"names": {"type": "array", "items": {"type": "string"}}},
    "required": ["names"],
    "additionalProperties": False,
}


def suggest(query, client):
    result = client.chat_json([
        {"role": "system", "content": (
            "Составь предварительный список конкурентов указанного препарата на рынке РФ. "
            "Учитывай показание, клиническую когорту и критерии из запроса. "
            "Верни объект с полем names: список отдельных МНН на русском языке "
            "без торговых названий, дозировок и исходного препарата. "
            "Если информации недостаточно, верни пустой список names."
        )},
        {"role": "user", "content": query},
    ], NAMES_SCHEMA)
    names = result.get("names")
    if not isinstance(names, list) or any(
        not isinstance(name, str) or not name.strip() for name in names
    ):
        raise ValueError("GigaChat вернул некорректный список МНН.")
    return list(dict.fromkeys(name.strip().lower() for name in names))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("query", nargs="?", help="Запрос с названием препарата и показанием")
    parser.add_argument("--output", type=Path, help="Новый JSON-файл со списком МНН")
    parser.add_argument("--check", action="store_true", help="Проверить ответ GigaChat без записи файла")
    args = parser.parse_args()
    if not args.check:
        if not args.query or not args.query.strip() or args.output is None:
            parser.error("Укажите запрос и --output либо запустите --check.")
        if args.output.exists():
            parser.error("Выходной файл уже существует. Укажите новый путь.")

    try:
        client = make_client()
        if args.check:
            suggest('Проверка подключения. Верни {"names": []}.', client)
            print(f"GigaChat: получен JSON-ответ от модели {client.model}.")
            return
        names = suggest(args.query, client)
        with args.output.open("x", encoding="utf-8") as output:
            json.dump(names, output, ensure_ascii=False, indent=2)
            output.write("\n")
    except (GigaChatError, OSError, ValueError) as error:
        parser.exit(1, f"Ошибка: {error}\n")
    print(f"МНН в списке: {len(names)}. Файл: {args.output}")


if __name__ == "__main__":
    main()

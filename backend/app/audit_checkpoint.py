"""Экспорт контрольной точки журнала и сверка с ранее сохранённой копией вне базы."""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from . import audit


def _read(path: Path) -> tuple[int, str]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or set(payload) != {"version", "last_id", "head"}:
        raise ValueError("ожидались поля version, last_id и head")
    version, last_id, head = payload["version"], payload["last_id"], payload["head"]
    if type(version) is not int or version != 1:
        raise ValueError("неподдерживаемая версия контрольной точки")
    if type(last_id) is not int or last_id < 0:
        raise ValueError("last_id должен быть целым неотрицательным числом")
    if not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{64}", head):
        raise ValueError("head должен быть 64-значным шестнадцатеричным хешем")
    if (last_id == 0) != (head == audit.EMPTY_HEAD):
        raise ValueError("контрольная точка пустого журнала должна содержать last_id 0 и пустую голову")
    return last_id, head


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Контрольная точка журнала AgentPay")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("export", help="вывести контрольную точку проверенного журнала")
    verify = commands.add_parser("verify", help="сверить журнал с ранее выгруженной точкой")
    verify.add_argument("checkpoint", type=Path)
    args = parser.parse_args(argv)

    checkpoint = None
    if args.command == "verify":
        try:
            checkpoint = _read(args.checkpoint)
        except (ValueError, OSError) as exc:
            print(f"Контрольная точка недоступна: {exc}", file=sys.stderr)
            return 2
    result = audit.verify_chain(checkpoint)
    if args.command == "export":
        if result["ok"]:
            print(json.dumps({"version": 1, "last_id": result["last_id"], "head": result["head"]}))
        else:
            print(json.dumps(result), file=sys.stderr)
    else:
        print(json.dumps(result))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

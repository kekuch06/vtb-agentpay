"""Импорт CSV/YML со списком доступных артикулов одного подключённого продавца."""
from __future__ import annotations

import argparse
import csv
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from xml.etree.ElementTree import ParseError

from defusedxml import ElementTree

from . import db

MAX_AGE = timedelta(hours=24)
MAX_BYTES = 16 * 1024 * 1024


def import_feed(merchant: str, path: Path, column: str, as_of: datetime, delimiter: str = ",") -> int:
    from .catalogs import MERCHANTS

    if merchant not in MERCHANTS or not MERCHANTS[merchant]["allowed"]:
        raise ValueError("продавец не подключён")
    now = datetime.now(timezone.utc)
    if as_of.utcoffset() is None or not now - MAX_AGE < as_of <= now:
        raise ValueError("нужна дата выгрузки с часовым поясом за последние 24 часа")
    if path.stat().st_size > MAX_BYTES:
        raise ValueError("предел выгрузки пилота — 16 МиБ")
    if path.suffix.lower() in (".xml", ".yml"):
        skus = _yml_skus(path, column)
    else:
        skus = _csv_skus(path, column, delimiter)
    stamp = as_of.astimezone(timezone.utc).isoformat(timespec="microseconds")
    payload = json.dumps(sorted(skus), ensure_ascii=False)
    with db.tx() as conn:
        old = conn.execute("SELECT as_of, skus FROM partner_feeds WHERE merchant = ?", (merchant,)).fetchone()
        if old and (old[0] > stamp or (old[0] == stamp and old[1] != payload)):
            raise ValueError("более новая или другая версия выгрузки уже загружена")
        conn.execute("INSERT INTO partner_feeds (merchant, as_of, skus) VALUES (?, ?, ?) "
                     "ON CONFLICT (merchant) DO UPDATE SET as_of = excluded.as_of, skus = excluded.skus",
                     (merchant, stamp, payload))
    return len(skus)


def _yml_skus(path: Path, column: str) -> set[str]:
    root = ElementTree.parse(path, forbid_dtd=True).getroot()
    shops = root.findall("shop")
    if root.tag != "yml_catalog" or len(shops) != 1 or shops[0].find("offers") is None:
        raise ValueError("ожидается YML одного продавца с разделом shop/offers")
    skus = set()
    for offer in shops[0].findall("offers/offer"):
        available = offer.get("available", "true").lower()
        if available not in ("true", "false", "1", "0"):
            raise ValueError("некорректный признак наличия в YML")
        if available in ("false", "0"):
            continue
        sku = (offer.get("id") if column == "id" else offer.findtext(column)) or ""
        sku = sku.strip()
        if not 1 <= len(sku) <= 60:
            raise ValueError("в предложении YML отсутствует корректный артикул продавца")
        skus.add(sku)
    return skus


def _csv_skus(path: Path, column: str, delimiter: str) -> set[str]:
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, delimiter=delimiter, strict=True)
        if (reader.fieldnames or []).count(column) != 1:
            raise ValueError("в CSV нужен один столбец с указанным артикулом продавца")
        skus = set()
        for row in reader:
            sku = (row[column] or "").strip()
            if None in row or not 1 <= len(sku) <= 60:
                raise ValueError(f"некорректная строка CSV {reader.line_num}")
            skus.add(sku)
    return skus


def selection(merchant: str) -> tuple[str | None, set[str]]:
    rows = db.query("SELECT as_of, skus FROM partner_feeds WHERE merchant = ?", (merchant,))
    if not rows:
        return None, set()
    stamp, payload = rows[0]
    if datetime.fromisoformat(stamp) <= datetime.now(timezone.utc) - MAX_AGE:
        return stamp, set()
    return stamp, set(json.loads(payload))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("merchant")
    parser.add_argument("file", type=Path)
    parser.add_argument("--sku-column", default="sku")
    parser.add_argument("--delimiter", choices=[",", ";"], default=",")
    parser.add_argument("--as-of", required=True, type=datetime.fromisoformat, help="время выгрузки у поставщика, ISO 8601")
    args = parser.parse_args()
    try:
        count = import_feed(args.merchant, args.file, args.sku_column, args.as_of, args.delimiter)
    except (OSError, ValueError, csv.Error, ParseError) as exc:
        parser.exit(1, f"Ошибка импорта: {exc}\n")
    print(f"Принято артикулов продавца {args.merchant}: {count}")


if __name__ == "__main__":
    main()

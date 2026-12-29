"""Insere dados de demonstração quando markets e offers estão vazias."""

import os
from datetime import datetime, time
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg
from dotenv import load_dotenv


load_dotenv(Path(__file__).with_name(".env"))

MARKETS = [
    {
        "name": "Mercadinho da Esquina",
        "description": "Hortifrúti selecionado todo dia para o bairro.",
        "address": "Rua das Flores, 120",
        "neighborhood": "Vila Mariana",
        "city": "São Paulo",
        "state": "SP",
        "postal_code": "04101-000",
        "latitude": -23.5895,
        "longitude": -46.6340,
        "phone": None,
        "image_url": None,
        "is_verified": True,
        "is_active": True,
    },
    {
        "name": "Quitanda do Bairro",
        "description": "Frutas e verduras frescas com preço justo.",
        "address": "Avenida dos Pinheiros, 85",
        "neighborhood": "Pinheiros",
        "city": "São Paulo",
        "state": "SP",
        "postal_code": "05422-010",
        "latitude": -23.5629,
        "longitude": -46.6916,
        "phone": None,
        "image_url": None,
        "is_verified": True,
        "is_active": True,
    },
    {
        "name": "Mercado Verde Vale",
        "description": "Produtos frescos para aproveitar sem desperdício.",
        "address": "Rua do Vale, 340",
        "neighborhood": "Moema",
        "city": "São Paulo",
        "state": "SP",
        "postal_code": "04520-001",
        "latitude": -23.6038,
        "longitude": -46.6658,
        "phone": None,
        "image_url": None,
        "is_verified": True,
        "is_active": True,
    },
]

OFFERS = [
    {
        "title": "Sacolão de frutas",
        "category": "fruits",
        "description": "Frutas frescas para aproveitar hoje.",
        "contents_summary": "Maçã, banana, laranja, pera e mais",
        "weight_kg": Decimal("3.00"),
        "price": Decimal("14.90"),
        "original_price": Decimal("28.00"),
        "quantity_total": 12,
        "quantity_available": 12,
        "image_url": "https://images.unsplash.com/photo-1610832958506-aa56368176cf?auto=format&fit=crop&w=900&q=80",
    },
    {
        "title": "Sacolão de legumes e verduras",
        "category": "vegetables",
        "description": "Uma seleção variada de legumes e verduras.",
        "contents_summary": "Tomate, cenoura, abobrinha, pimentão e mais",
        "weight_kg": Decimal("2.50"),
        "price": Decimal("17.90"),
        "original_price": Decimal("32.00"),
        "quantity_total": 10,
        "quantity_available": 10,
        "image_url": "https://images.unsplash.com/photo-1540420773420-3366772f4999?auto=format&fit=crop&w=900&q=80",
    },
    {
        "title": "Sacolão misto",
        "category": "mixed",
        "description": "Frutas, folhas e legumes selecionados.",
        "contents_summary": "Folhas, tomate, cenoura, abobrinha e mais",
        "weight_kg": Decimal("2.00"),
        "price": Decimal("19.90"),
        "original_price": Decimal("36.00"),
        "quantity_total": 8,
        "quantity_available": 8,
        "image_url": "https://images.unsplash.com/photo-1540420773420-3366772f4999?auto=format&fit=crop&w=900&q=80&sat=-15",
    },
]


def main():
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise SystemExit("Configure DATABASE_URL no arquivo api/.env antes de executar o seed.")

    # As colunas do banco são TIMESTAMP sem fuso; os horários ficam em São Paulo.
    today = datetime.now(ZoneInfo("America/Sao_Paulo")).date()
    pickup_starts_at = datetime.combine(today, time(10, 0))
    pickup_ends_at = datetime.combine(today, time(19, 0))

    with psycopg.connect(database_url) as connection:
        markets_count = connection.execute("SELECT COUNT(*) FROM markets").fetchone()[0]
        offers_count = connection.execute("SELECT COUNT(*) FROM offers").fetchone()[0]
        if markets_count or offers_count:
            print("Seed ignorado: markets e offers precisam estar vazias.")
            return

        market_ids = []
        for market in MARKETS:
            columns = ", ".join(market.keys())
            placeholders = ", ".join("%s" for _ in market)
            row = connection.execute(
                f"INSERT INTO markets ({columns}) VALUES ({placeholders}) RETURNING id",
                tuple(market.values()),
            ).fetchone()
            market_ids.append(row[0])

        for market_id, offer in zip(market_ids, OFFERS):
            values = {
                "market_id": market_id,
                **offer,
                "pickup_starts_at": pickup_starts_at,
                "pickup_ends_at": pickup_ends_at,
                "status": "active",
            }
            columns = ", ".join(values.keys())
            placeholders = ", ".join("%s" for _ in values)
            connection.execute(
                f"INSERT INTO offers ({columns}) VALUES ({placeholders})",
                tuple(values.values()),
            )

    print("Seed concluído: 3 mercados e 3 ofertas de exemplo inseridos.")


if __name__ == "__main__":
    main()

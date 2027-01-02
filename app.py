"""API pública de leitura de ofertas do PoupeFruti."""

import os
import re
import hashlib
import hmac
import json
import secrets
import time
import urllib.request
import urllib.error
import urllib.parse
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg
from dotenv import load_dotenv
from flask import Flask, jsonify, request
from flask.json.provider import DefaultJSONProvider
from flask_cors import CORS
from psycopg.rows import dict_row
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.security import check_password_hash, generate_password_hash

from market_data import (
    cancel_market_offer,
    confirm_pickup,
    delete_market_offer,
    insert_market_offer,
    link_market_user,
    market_offers,
    market_orders,
    market_summary,
    reactivate_market_offer,
    register_market,
    update_market_offer,
    validate_offer,
    validate_offer_update,
    validate_pickup_code,
)


load_dotenv(Path(__file__).with_name(".env"))


class PoupeFrutiJSONProvider(DefaultJSONProvider):
    """Preserva NUMERIC e emite timestamps ISO com o fuso de São Paulo."""

    @staticmethod
    def default(value):
        if isinstance(value, Decimal):
            return format(value, "f")
        if isinstance(value, datetime):
            sao_paulo = ZoneInfo("America/Sao_Paulo")
            if value.tzinfo is None:
                # As colunas TIMESTAMP existentes guardam horário de parede local.
                value = value.replace(tzinfo=sao_paulo)
            else:
                value = value.astimezone(sao_paulo)
            return value.isoformat()
        return DefaultJSONProvider.default(value)


app = Flask(__name__)
app.json = PoupeFrutiJSONProvider(app)

# Abrange Live Server e servidores locais comuns de desenvolvimento.
CORS(
    app,
    resources={r"/api/*": {
        "origins": [
            "http://localhost:5500",
            "http://127.0.0.1:5500",
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:3000",
            "http://127.0.0.1:3000",
            "https://poupefruti.vercel.app",
            "null",  # Páginas abertas diretamente como arquivo local.
        ],
        "allow_headers": ["Content-Type", "X-Admin-Key", "Authorization"],
        "methods": ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    }},
)

# --- Geocode (Geoapify) cache e rate limiting ---
GEOCODE_CACHE = {}  # chave: query string normalizada -> (timestamp, resultado)
GEOCODE_CACHE_TTL = 60 * 60 * 24  # 24 horas
_LAST_GEOCODE_REQUEST = 0.0  # timestamp da última requisição ao Geoapify
GEOCODE_MIN_INTERVAL = 1.0  # no máximo 1 requisição por segundo
GEOAPIFY_API_KEY = os.environ.get("GEOAPIFY_API_KEY")


def _geocode_rate_limited(url):
    """Faz requisição ao Geoapify respeitando 1 req/s em todo o serviço."""
    global _LAST_GEOCODE_REQUEST
    agora = time.monotonic()
    espera = GEOCODE_MIN_INTERVAL - (agora - _LAST_GEOCODE_REQUEST)
    if espera > 0:
        time.sleep(espera)
    _LAST_GEOCODE_REQUEST = time.monotonic()
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return resp.read().decode("utf-8")


VALID_CATEGORIES = {"fruits", "vegetables", "mixed"}
EMAIL_PATTERN = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
TOKEN_MAX_AGE_SECONDS = 7 * 24 * 60 * 60
AUTH_ERROR = "E-mail ou senha incorretos"
PICKUP_CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"

# Chave de administrador para aprovação de mercados. Obrigatória no ambiente.
ADMIN_KEY = os.environ.get("ADMIN_KEY")


def require_admin_key():
    """Valida a chave de admin via header X-Admin-Key.
    Retorna None se OK, ou uma resposta Flask (jsonify, status) se falhar.
    Nunca usa valor default hardcoded."""
    if not ADMIN_KEY:
        return jsonify(error="Admin key não configurada no servidor."), 503
    provided = request.headers.get("X-Admin-Key", "")
    if not provided:
        return jsonify(error="Não autorizado."), 401
    # Comparação em tempo constante para evitar ataques de timing.
    if not hmac.compare_digest(provided, ADMIN_KEY):
        return jsonify(error="Não autorizado."), 401
    return None

OFFER_SELECT = """
    SELECT
        o.id,
        o.market_id,
        o.title,
        o.category,
        o.description,
        o.contents_summary,
        o.weight_kg,
        o.price,
        o.original_price,
        o.quantity_total,
        o.quantity_available,
        o.image_url,
        o.pickup_starts_at,
        o.pickup_ends_at,
        o.status,
        o.created_at,
        o.updated_at,
        m.name AS market_name,
        m.address AS market_address,
        m.neighborhood AS market_neighborhood,
        m.city AS market_city,
        m.state AS market_state,
        m.phone AS market_phone,
        m.image_url AS market_image_url,
        m.is_verified AS market_is_verified,
        m.is_active AS market_is_active,
        m.latitude AS market_latitude,
        m.longitude AS market_longitude,
        mr.avg_rating AS market_avg_rating,
        COALESCE(mr.review_count, 0) AS market_review_count
    FROM offers AS o
    JOIN markets AS m ON m.id = o.market_id
    LEFT JOIN (
        SELECT market_id, AVG(rating)::numeric(10, 2) AS avg_rating, COUNT(*) AS review_count
        FROM market_reviews
        GROUP BY market_id
    ) AS mr ON mr.market_id = m.id
"""


def get_connection():
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise RuntimeError("DATABASE_URL não está configurada.")
    return psycopg.connect(database_url, row_factory=dict_row, connect_timeout=5)


def get_token_serializer():
    secret_key = os.getenv("SECRET_KEY")
    if not secret_key:
        raise RuntimeError("SECRET_KEY não está configurada.")
    return URLSafeTimedSerializer(
        secret_key,
        salt="poupefruti-access-token-v1",
        signer_kwargs={"digest_method": hashlib.sha256},
    )


def create_access_token(user_id):
    return get_token_serializer().dumps({"sub": str(user_id)})


def public_user(row):
    """Retorna somente campos públicos; nunca inclui password_hash."""
    return {
        "id": row["id"],
        "email": row["email"],
        "role": row["role"],
        "is_active": row["is_active"],
    }


def auth_payload(row):
    return {"user": public_user(row), "token": create_access_token(row["id"])}


def read_bearer_token():
    authorization = request.headers.get("Authorization", "")
    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    return parts[1]


def user_from_token(token):
    serializer = get_token_serializer()
    payload = serializer.loads(token, max_age=TOKEN_MAX_AGE_SECONDS)
    if not isinstance(payload, dict) or not str(payload.get("sub", "")).isdigit():
        return None
    user_id = int(payload["sub"])
    if user_id < 1 or user_id > 9_223_372_036_854_775_807:
        return None
    with get_connection() as connection:
        return connection.execute(
            "SELECT id, email, role, is_active FROM users WHERE id = %s",
            (user_id,),
        ).fetchone()


def authenticated_buyer():
    token = read_bearer_token()
    if not token:
        return None
    try:
        row = user_from_token(token)
    except (BadSignature, SignatureExpired, TypeError, ValueError):
        return None
    if row is None or not row["is_active"] or row["role"] != "buyer":
        return None
    return row


def make_pickup_code():
    # 12 caracteres a partir de 32 símbolos: legível e com 60 bits de entropia.
    return "PF-" + "".join(secrets.choice(PICKUP_CODE_ALPHABET) for _ in range(12))


def order_to_json(row):
    payload = {
        "id": row["order_id"],
        "user_id": row["user_id"],
        "offer_id": row["offer_id"],
        "quantity": row["order_quantity"],
        "unit_price": row["unit_price"],
        "total_amount": row["total_amount"],
        "status": row["order_status"],
        "pickup_code": row["pickup_code"] if row["order_status"] == "confirmed" and row["paid_at"] is not None else None,
        "expires_at": row["expires_at"],
        "paid_at": row["paid_at"],
        "picked_up_at": row["picked_up_at"],
        "offer": {
            "id": row["offer_id"],
            "title": row["offer_title"],
            "category": row["offer_category"],
            "description": row["offer_description"],
            "contents_summary": row["contents_summary"],
            "weight_kg": row["weight_kg"],
            "image_url": row["offer_image_url"],
            "pickup_starts_at": row["pickup_starts_at"],
            "pickup_ends_at": row["pickup_ends_at"],
        },
        "market": {
            "id": row["market_id"],
            "name": row["market_name"],
            "address": row["market_address"],
            "neighborhood": row["market_neighborhood"],
            "city": row["market_city"],
            "state": row["market_state"],
            "phone": row["market_phone"],
            "image_url": row["market_image_url"],
            "is_verified": row["market_is_verified"],
        },
        "review": {
            "id": row["review_id"],
            "rating": row["review_rating"],
            "comment": row["review_comment"],
            "created_at": row["review_created_at"],
        } if row["review_id"] is not None else None,
    }
    return payload


def review_to_json(row, *, with_order=False):
    payload = {
        "id": row["id"],
        "rating": row["rating"],
        "comment": row["comment"],
        "created_at": row["created_at"],
    }
    if with_order:
        payload["order_id"] = row["order_id"]
        payload["market_id"] = row["market_id"]
    return payload


def expire_pending_orders(connection, *, order_id=None, offer_id=None, user_id=None):
    """Marca reservas vencidas e restitui estoque uma só vez, na transação atual."""
    where = ["status = 'pending_payment'", "expires_at IS NOT NULL", "expires_at <= %s"]
    params = [datetime.now(ZoneInfo("America/Sao_Paulo")).replace(tzinfo=None)]
    if order_id is not None:
        where.append("id = %s")
        params.append(order_id)
    if offer_id is not None:
        where.append("offer_id = %s")
        params.append(offer_id)
    if user_id is not None:
        where.append("user_id = %s")
        params.append(user_id)

    expired_rows = connection.execute(
        "SELECT id, offer_id, quantity FROM orders WHERE "
        + " AND ".join(where)
        + " ORDER BY id FOR UPDATE",
        params,
    ).fetchall()
    quantities_by_offer = {}
    for row in expired_rows:
        changed = connection.execute(
            "UPDATE orders SET status = 'expired', updated_at = CURRENT_TIMESTAMP "
            "WHERE id = %s AND status = 'pending_payment' RETURNING offer_id, quantity",
            (row["id"],),
        ).fetchone()
        if changed:
            quantities_by_offer[changed["offer_id"]] = (
                quantities_by_offer.get(changed["offer_id"], 0) + changed["quantity"]
            )

    # Uma ordem fixa de locks em ofertas reduz risco de deadlock em expirações concorrentes.
    for expired_offer_id in sorted(quantities_by_offer):
        connection.execute(
            "UPDATE offers SET quantity_available = quantity_available + %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
            (quantities_by_offer[expired_offer_id], expired_offer_id),
        )


ORDER_SELECT = """
    SELECT
        ord.id AS order_id,
        ord.user_id,
        ord.offer_id,
        ord.quantity AS order_quantity,
        ord.unit_price,
        ord.total_amount,
        ord.status AS order_status,
        ord.pickup_code,
        ord.expires_at,
        ord.paid_at,
        ord.picked_up_at,
        ord.created_at AS order_created_at,
        o.title AS offer_title,
        o.category AS offer_category,
        o.description AS offer_description,
        o.contents_summary,
        o.weight_kg,
        o.image_url AS offer_image_url,
        o.pickup_starts_at,
        o.pickup_ends_at,
        m.id AS market_id,
        m.name AS market_name,
        m.address AS market_address,
        m.neighborhood AS market_neighborhood,
        m.city AS market_city,
        m.state AS market_state,
        m.phone AS market_phone,
        m.image_url AS market_image_url,
        m.is_verified AS market_is_verified,
        rv.id AS review_id,
        rv.rating AS review_rating,
        rv.comment AS review_comment,
        rv.created_at AS review_created_at
    FROM orders AS ord
    JOIN offers AS o ON o.id = ord.offer_id
    JOIN markets AS m ON m.id = o.market_id
    LEFT JOIN market_reviews AS rv ON rv.order_id = ord.id
"""


class PickupCodeGenerationError(Exception):
    pass


@app.post("/api/auth/register")
def register():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Envie um JSON com e-mail e senha."), 400

    email = data.get("email")
    password = data.get("password")
    if not isinstance(email, str) or not isinstance(password, str):
        return jsonify(error="Informe um e-mail e uma senha válidos."), 400

    email = email.strip().lower()
    if len(email) > 254 or not EMAIL_PATTERN.fullmatch(email):
        return jsonify(error="Digite um endereço de e-mail válido."), 400
    if len(password) < 8:
        return jsonify(error="A senha precisa ter pelo menos 8 caracteres."), 400

    password_hash = generate_password_hash(password)
    try:
        get_token_serializer()  # Fail before inserting if SECRET_KEY is missing.
        with get_connection() as connection:
            row = connection.execute(
                """
                INSERT INTO users (email, password_hash, role, is_active)
                VALUES (%s, %s, 'buyer', TRUE)
                RETURNING id, email, role, is_active
                """,
                (email, password_hash),
            ).fetchone()
        return jsonify(auth_payload(row)), 201
    except psycopg.errors.UniqueViolation:
        return jsonify(error="Este e-mail já está cadastrado. Entre na sua conta ou use outro e-mail."), 409
    except RuntimeError as error:
        app.logger.error("Configuração de autenticação ausente: %s", error)
        return jsonify(error="A autenticação não está configurada no servidor."), 503
    except psycopg.Error:
        app.logger.exception("Falha ao criar conta de comprador.")
        return jsonify(error="Não foi possível criar sua conta agora. Tente novamente."), 500


@app.post("/api/auth/login")
def login():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error=AUTH_ERROR), 401
    email = data.get("email")
    password = data.get("password")
    if not isinstance(email, str) or not isinstance(password, str):
        return jsonify(error=AUTH_ERROR), 401
    email = email.strip().lower()

    try:
        get_token_serializer()
        with get_connection() as connection:
            row = connection.execute(
                "SELECT id, email, password_hash, role, is_active FROM users WHERE email = %s",
                (email,),
            ).fetchone()
        if row is None or not check_password_hash(row["password_hash"], password) or not row["is_active"]:
            return jsonify(error=AUTH_ERROR), 401
        return jsonify(auth_payload(row))
    except RuntimeError as error:
        app.logger.error("Configuração de autenticação ausente: %s", error)
        return jsonify(error="A autenticação não está configurada no servidor."), 503
    except psycopg.Error:
        app.logger.exception("Falha ao autenticar comprador.")
        return jsonify(error="Não foi possível entrar agora. Tente novamente."), 500


@app.get("/api/auth/me")
def me():
    token = read_bearer_token()
    if not token:
        return jsonify(error="Token ausente ou inválido."), 401
    try:
        row = user_from_token(token)
        if row is None or not row["is_active"]:
            return jsonify(error="Token ausente ou inválido."), 401
        return jsonify(user=public_user(row))
    except (BadSignature, SignatureExpired, TypeError, ValueError):
        return jsonify(error="Token ausente ou inválido."), 401
    except RuntimeError as error:
        app.logger.error("Configuração de autenticação ausente: %s", error)
        return jsonify(error="A autenticação não está configurada no servidor."), 503
    except psycopg.Error:
        app.logger.exception("Falha ao validar token de acesso.")
        return jsonify(error="Não foi possível validar a sessão agora."), 500


@app.get("/api/market/me")
def my_markets():
    token = read_bearer_token()
    if not token:
        return jsonify(error="Token ausente ou inválido."), 401
    try:
        user = user_from_token(token)
        if user is None or not user["is_active"]:
            return jsonify(error="Token ausente ou inválido."), 401
        with get_connection() as connection:
            rows = connection.execute(
                """
                SELECT m.id, m.name, mu.role, m.is_verified, m.is_active
                FROM market_users AS mu
                JOIN markets AS m ON m.id = mu.market_id
                WHERE mu.user_id = %s AND mu.is_active = TRUE
                ORDER BY m.name, m.id
                """,
                (user["id"],),
            ).fetchall()
        return jsonify(rows)
    except (BadSignature, SignatureExpired, TypeError, ValueError):
        return jsonify(error="Token ausente ou inválido."), 401
    except RuntimeError as error:
        app.logger.error("Configuração do painel ausente: %s", error)
        return jsonify(error="Não foi possível acessar os mercados agora."), 503
    except psycopg.Error:
        app.logger.exception("Falha ao listar mercados do usuário.")
        return jsonify(error="Não foi possível carregar seus mercados agora."), 500


def authenticated_user():
    """Valida o token e retorna o usuário ativo, sem exigir uma role específica."""
    token = read_bearer_token()
    if not token:
        return None
    try:
        row = user_from_token(token)
    except (BadSignature, SignatureExpired, TypeError, ValueError):
        return None
    if row is None or not row["is_active"]:
        return None
    return row


def require_market_link(connection, user, market_id):
    """Confirma vínculo ativo em market_users para o market_id; retorna resposta de erro se não houver."""
    link = connection.execute(
        """
        SELECT mu.role
        FROM market_users AS mu
        WHERE mu.user_id = %s AND mu.market_id = %s AND mu.is_active = TRUE
        """,
        (user["id"], market_id),
    ).fetchone()
    if link is None:
        return jsonify(error="Você não tem vínculo ativo com este mercado."), 403
    return None


@app.get("/api/market/summary")
def market_summary_route():
    user = authenticated_user()
    if user is None:
        return jsonify(error="Token ausente ou inválido."), 401
    market_id = request.args.get("market_id")
    if market_id is None:
        return jsonify(error="Informe o market_id."), 400
    try:
        market_id = int(market_id)
    except (TypeError, ValueError):
        return jsonify(error="market_id inválido."), 400
    try:
        with get_connection() as connection:
            forbidden = require_market_link(connection, user, market_id)
            if forbidden is not None:
                return forbidden
            market = connection.execute(
                "SELECT is_verified, is_active FROM markets WHERE id = %s",
                (market_id,),
            ).fetchone()
            if market is None:
                return jsonify(error="Mercado não encontrado."), 404
            if not market["is_active"] or not market["is_verified"]:
                return jsonify(error="Seu mercado ainda está aguardando aprovação ou está inativo. Acesso ao painel restrito a mercados aprovados e ativos."), 403
            data = market_summary(connection, market_id)
        return jsonify(dict(data))
    except RuntimeError as error:
        app.logger.error("Configuração do painel ausente: %s", error)
        return jsonify(error="Não foi possível acessar o resumo do mercado agora."), 503
    except psycopg.Error:
        app.logger.exception("Falha ao consultar resumo do mercado %s.", market_id)
        return jsonify(error="Não foi possível carregar o resumo do mercado agora."), 500


@app.get("/api/market/offers")
def market_offers_route():
    user = authenticated_user()
    if user is None:
        return jsonify(error="Token ausente ou inválido."), 401
    market_id = request.args.get("market_id")
    if market_id is None:
        return jsonify(error="Informe o market_id."), 400
    try:
        market_id = int(market_id)
    except (TypeError, ValueError):
        return jsonify(error="market_id inválido."), 400
    q = request.args.get("q")
    status = request.args.get("status")
    period = request.args.get("period")
    try:
        limit = min(int(request.args.get("limit", "20")), 50)
    except (TypeError, ValueError):
        limit = 20
    try:
        offset = max(int(request.args.get("offset", "0")), 0)
    except (TypeError, ValueError):
        offset = 0
    try:
        with get_connection() as connection:
            forbidden = require_market_link(connection, user, market_id)
            if forbidden is not None:
                return forbidden
            market = connection.execute(
                "SELECT is_verified, is_active FROM markets WHERE id = %s",
                (market_id,),
            ).fetchone()
            if market is None:
                return jsonify(error="Mercado não encontrado."), 404
            if not market["is_active"] or not market["is_verified"]:
                return jsonify(error="Seu mercado ainda está aguardando aprovação ou está inativo. Acesso ao painel restrito a mercados aprovados e ativos."), 403
            data = market_offers(
                connection,
                market_id,
                q=q,
                status=status,
                period=period,
                limit=limit,
                offset=offset,
            )
        return jsonify(data)
    except RuntimeError as error:
        app.logger.error("Configuração do painel ausente: %s", error)
        return jsonify(error="Não foi possível acessar as ofertas do mercado agora."), 503
    except psycopg.Error:
        app.logger.exception("Falha ao consultar ofertas do mercado %s.", market_id)
        return jsonify(error="Não foi possível carregar as ofertas do mercado agora."), 500


@app.get("/api/market/orders")
def market_orders_route():
    user = authenticated_user()
    if user is None:
        return jsonify(error="Token ausente ou inválido."), 401
    market_id = request.args.get("market_id")
    if market_id is None:
        return jsonify(error="Informe o market_id."), 400
    try:
        market_id = int(market_id)
    except (TypeError, ValueError):
        return jsonify(error="market_id inválido."), 400
    try:
        with get_connection() as connection:
            forbidden = require_market_link(connection, user, market_id)
            if forbidden is not None:
                return forbidden
            market = connection.execute(
                "SELECT is_verified, is_active FROM markets WHERE id = %s",
                (market_id,),
            ).fetchone()
            if market is None:
                return jsonify(error="Mercado não encontrado."), 404
            if not market["is_active"] or not market["is_verified"]:
                return jsonify(error="Seu mercado ainda está aguardando aprovação ou está inativo. Acesso ao painel restrito a mercados aprovados e ativos."), 403
            rows = market_orders(connection, market_id)
        return jsonify([dict(row) for row in rows])
    except RuntimeError as error:
        app.logger.error("Configuração do painel ausente: %s", error)
        return jsonify(error="Não foi possível acessar os pedidos do mercado agora."), 503
    except psycopg.Error:
        app.logger.exception("Falha ao consultar pedidos do mercado %s.", market_id)
        return jsonify(error="Não foi possível carregar os pedidos do mercado agora."), 500


@app.post("/api/market/offers")
def create_market_offer_route():
    user = authenticated_user()
    if user is None:
        return jsonify(error="Token ausente ou inválido."), 401
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Envie um JSON com os dados do sacolão."), 400
    market_id = data.get("market_id")
    if isinstance(market_id, bool) or not isinstance(market_id, int) or market_id < 1:
        return jsonify(error="Informe um market_id válido."), 400
    try:
        offer = validate_offer(data)
    except ValueError as error:
        return jsonify(error=str(error)), 400
    try:
        with get_connection() as connection:
            forbidden = require_market_link(connection, user, market_id)
            if forbidden is not None:
                return forbidden
            market = connection.execute(
                "SELECT is_verified, is_active FROM markets WHERE id = %s",
                (market_id,),
            ).fetchone()
            if market is None:
                return jsonify(error="Mercado não encontrado."), 404
            if not market["is_active"] or not market["is_verified"]:
                return jsonify(error="Seu mercado ainda está aguardando aprovação. Não é possível criar sacolões enquanto não for aprovado."), 403
            row = insert_market_offer(connection, market_id, offer)
        return jsonify(dict(row)), 201
    except RuntimeError as error:
        app.logger.error("Configuração do painel ausente: %s", error)
        return jsonify(error="Não foi possível criar o sacolão agora."), 503
    except psycopg.Error:
        app.logger.exception("Falha ao criar oferta para o mercado %s.", market_id)
        return jsonify(error="Não foi possível criar o sacolão agora."), 500


@app.patch("/api/market/offers/<int:offer_id>")
def update_market_offer_route(offer_id):
    user = authenticated_user()
    if user is None:
        return jsonify(error="Token ausente ou inválido."), 401
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Envie um JSON com os dados a atualizar."), 400
    market_id = data.get("market_id")
    if isinstance(market_id, bool) or not isinstance(market_id, int) or market_id < 1:
        return jsonify(error="Informe um market_id válido."), 400
    try:
        fields = validate_offer_update(data)
    except ValueError as error:
        return jsonify(error=str(error)), 400
    try:
        with get_connection() as connection:
            forbidden = require_market_link(connection, user, market_id)
            if forbidden is not None:
                return forbidden
            market = connection.execute(
                "SELECT is_verified, is_active FROM markets WHERE id = %s",
                (market_id,),
            ).fetchone()
            if market is None:
                return jsonify(error="Mercado não encontrado."), 404
            if not market["is_active"] or not market["is_verified"]:
                return jsonify(error="Seu mercado ainda está aguardando aprovação. Não é possível editar sacolões."), 403
            # Valida janela de retirada se um dos dois vier.
            if "pickup_starts_at" in fields or "pickup_ends_at" in fields:
                current = connection.execute(
                    "SELECT pickup_starts_at, pickup_ends_at FROM offers WHERE id = %s AND market_id = %s",
                    (offer_id, market_id),
                ).fetchone()
                if current is None:
                    return jsonify(error="Sacolão não encontrado neste mercado."), 404
                starts_raw = fields.get("pickup_starts_at", current["pickup_starts_at"])
                ends_raw = fields.get("pickup_ends_at", current["pickup_ends_at"])
                try:
                    starts_dt = datetime.fromisoformat(str(starts_raw))
                    ends_dt = datetime.fromisoformat(str(ends_raw))
                except (TypeError, ValueError):
                    return jsonify(error="Data inválida para janela de retirada."), 400
                if starts_dt.tzinfo is None:
                    starts_dt = starts_dt.replace(tzinfo=ZoneInfo("America/Sao_Paulo"))
                else:
                    starts_dt = starts_dt.astimezone(ZoneInfo("America/Sao_Paulo"))
                if ends_dt.tzinfo is None:
                    ends_dt = ends_dt.replace(tzinfo=ZoneInfo("America/Sao_Paulo"))
                else:
                    ends_dt = ends_dt.astimezone(ZoneInfo("America/Sao_Paulo"))
                if ends_dt <= starts_dt:
                    return jsonify(error="O fim da retirada deve ser depois do início."), 400
                fields["pickup_starts_at"] = starts_dt.replace(tzinfo=None)
                fields["pickup_ends_at"] = ends_dt.replace(tzinfo=None)
            row = update_market_offer(connection, offer_id, market_id, fields)
            if row is None:
                return jsonify(error="Sacolão não encontrado neste mercado."), 404
        return jsonify(dict(row)), 200
    except RuntimeError as error:
        app.logger.error("Configuração do painel ausente: %s", error)
        return jsonify(error="Não foi possível editar o sacolão agora."), 503
    except psycopg.Error:
        app.logger.exception("Falha ao editar oferta %s.", offer_id)
        return jsonify(error="Não foi possível editar o sacolão agora."), 500


@app.post("/api/market/offers/<int:offer_id>/cancel")
def cancel_market_offer_route(offer_id):
    user = authenticated_user()
    if user is None:
        return jsonify(error="Token ausente ou inválido."), 401
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Envie um JSON com market_id."), 400
    market_id = data.get("market_id")
    if isinstance(market_id, bool) or not isinstance(market_id, int) or market_id < 1:
        return jsonify(error="Informe um market_id válido."), 400
    try:
        with get_connection() as connection:
            forbidden = require_market_link(connection, user, market_id)
            if forbidden is not None:
                return forbidden
            market = connection.execute(
                "SELECT is_verified, is_active FROM markets WHERE id = %s",
                (market_id,),
            ).fetchone()
            if market is None:
                return jsonify(error="Mercado não encontrado."), 404
            if not market["is_active"] or not market["is_verified"]:
                return jsonify(error="Seu mercado ainda está aguardando aprovação. Não é possível cancelar sacolões."), 403
            result = cancel_market_offer(connection, offer_id, market_id)
            if result is None:
                return jsonify(error="Sacolão não encontrado ou já não está ativo neste mercado."), 404
            if result == "blocked":
                return jsonify(error="Não é possível cancelar este sacolão: há pedidos pagos aguardando retirada ou aguardando pagamento para ele."), 409
        return jsonify(dict(result)), 200
    except RuntimeError as error:
        app.logger.error("Configuração do painel ausente: %s", error)
        return jsonify(error="Não foi possível cancelar o sacolão agora."), 503
    except psycopg.Error:
        app.logger.exception("Falha ao cancelar oferta %s.", offer_id)
        return jsonify(error="Não foi possível cancelar o sacolão agora."), 500


@app.post("/api/market/offers/<int:offer_id>/reactivate")
def reactivate_market_offer_route(offer_id):
    user = authenticated_user()
    if user is None:
        return jsonify(error="Token ausente ou inválido."), 401
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Envie um JSON com market_id."), 400
    market_id = data.get("market_id")
    if isinstance(market_id, bool) or not isinstance(market_id, int) or market_id < 1:
        return jsonify(error="Informe um market_id válido."), 400
    try:
        with get_connection() as connection:
            forbidden = require_market_link(connection, user, market_id)
            if forbidden is not None:
                return forbidden
            market = connection.execute(
                "SELECT is_verified, is_active FROM markets WHERE id = %s",
                (market_id,),
            ).fetchone()
            if market is None:
                return jsonify(error="Mercado não encontrado."), 404
            if not market["is_active"] or not market["is_verified"]:
                return jsonify(error="Seu mercado ainda está aguardando aprovação. Não é possível reativar sacolões."), 403
            result = reactivate_market_offer(connection, offer_id, market_id)
            if result is None:
                return jsonify(error="Sacolão não encontrado ou não está cancelado neste mercado."), 404
            if result == "no_stock":
                return jsonify(error="Não é possível reativar: este sacolão não tem estoque disponível."), 409
            if result == "window_expired":
                return jsonify(error="Não é possível reativar: a janela de retirada já venceu. Edite o sacolão para definir uma nova janela antes de reativar."), 409
        return jsonify(dict(result)), 200
    except RuntimeError as error:
        app.logger.error("Configuração do painel ausente: %s", error)
        return jsonify(error="Não foi possível reativar o sacolão agora."), 503
    except psycopg.Error:
        app.logger.exception("Falha ao reativar oferta %s.", offer_id)
        return jsonify(error="Não foi possível reativar o sacolão agora."), 500


@app.delete("/api/market/offers/<int:offer_id>")
def delete_market_offer_route(offer_id):
    user = authenticated_user()
    if user is None:
        return jsonify(error="Token ausente ou inválido."), 401
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Envie um JSON com market_id."), 400
    market_id = data.get("market_id")
    if isinstance(market_id, bool) or not isinstance(market_id, int) or market_id < 1:
        return jsonify(error="Informe um market_id válido."), 400
    try:
        with get_connection() as connection:
            forbidden = require_market_link(connection, user, market_id)
            if forbidden is not None:
                return forbidden
            market = connection.execute(
                "SELECT is_verified, is_active FROM markets WHERE id = %s",
                (market_id,),
            ).fetchone()
            if market is None:
                return jsonify(error="Mercado não encontrado."), 404
            if not market["is_active"] or not market["is_verified"]:
                return jsonify(error="Seu mercado ainda está aguardando aprovação. Não é possível apagar sacolões."), 403
            result = delete_market_offer(connection, offer_id, market_id)
            if result is None:
                return jsonify(error="Sacolão não encontrado ou não está cancelado neste mercado."), 404
            if result == "has_orders":
                return jsonify(error="Não é possível apagar este sacolão: ele já teve pedidos e precisa ficar no histórico. Ele continuará cancelado."), 409
        return jsonify(dict(result)), 200
    except RuntimeError as error:
        app.logger.error("Configuração do painel ausente: %s", error)
        return jsonify(error="Não foi possível apagar o sacolão agora."), 503
    except psycopg.Error:
        app.logger.exception("Falha ao apagar oferta %s.", offer_id)
        return jsonify(error="Não foi possível apagar o sacolão agora."), 500


@app.post("/api/market/orders/validate-pickup")
def validate_pickup_route():
    user = authenticated_user()
    if user is None:
        return jsonify(error="Token ausente ou inválido."), 401
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Envie um JSON com market_id e pickup_code."), 400
    market_id = data.get("market_id")
    pickup_code = data.get("pickup_code")
    if isinstance(market_id, bool) or not isinstance(market_id, int) or market_id < 1:
        return jsonify(error="Informe um market_id válido."), 400
    if not isinstance(pickup_code, str) or not pickup_code.strip():
        return jsonify(error="Informe o código de retirada."), 400
    # Normaliza: remove espaços e padroniza para maiúsculas, conforme o formato PF-… gerado nos pedidos.
    normalized_code = pickup_code.strip().replace(" ", "").upper()

    try:
        with get_connection() as connection:
            forbidden = require_market_link(connection, user, market_id)
            if forbidden is not None:
                return forbidden
            market = connection.execute(
                "SELECT is_verified, is_active FROM markets WHERE id = %s",
                (market_id,),
            ).fetchone()
            if market is None:
                return jsonify(error="Mercado não encontrado."), 404
            if not market["is_active"] or not market["is_verified"]:
                return jsonify(error="Seu mercado ainda está aguardando aprovação ou está inativo. Acesso ao painel restrito a mercados aprovados e ativos."), 403
            with connection.transaction():
                row = validate_pickup_code(connection, market_id, normalized_code)
                if row is None:
                    return jsonify(error="Código de retirada não encontrado neste mercado."), 404
                if row["picked_up_at"] is not None:
                    return jsonify(error="Este pedido já foi retirado."), 409
                if row["status"] != "confirmed" or row["paid_at"] is None:
                    return jsonify(
                        error="Só é possível retirar pedidos confirmados e pagos."
                    ), 409
                now = datetime.now(ZoneInfo("America/Sao_Paulo")).replace(tzinfo=None)
                confirm_pickup(connection, row["id"], now)
        return jsonify(message="Retirada confirmada com sucesso.")
    except RuntimeError as error:
        app.logger.error("Configuração do painel ausente: %s", error)
        return jsonify(error="Não foi possível validar a retirada agora."), 503
    except psycopg.Error:
        app.logger.exception("Falha ao validar retirada para o mercado %s.", market_id)
        return jsonify(error="Não foi possível validar a retirada agora."), 500


def _validate_market_fields(data):
    """Valida os campos obrigatórios de cadastro de mercado."""
    required_text = {
        "name": "nome do mercado",
        "address": "endereço",
        "neighborhood": "bairro",
        "city": "cidade",
        "state": "estado",
        "postal_code": "CEP",
        "phone": "telefone",
        "description": "descrição",
    }
    for field, label in required_text.items():
        value = data.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Informe o {label}.")
    latitude = data.get("latitude")
    longitude = data.get("longitude")
    if latitude is None or longitude is None:
        raise ValueError("Informe a latitude e a longitude do mercado.")
    try:
        latitude = float(latitude)
        longitude = float(longitude)
    except (TypeError, ValueError):
        raise ValueError("Latitude e longitude devem ser números válidos.")
    if not (-90 <= latitude <= 90):
        raise ValueError("Latitude deve estar entre -90 e 90.")
    if not (-180 <= longitude <= 180):
        raise ValueError("Longitude deve estar entre -180 e 180.")

    return {
        "name": data["name"].strip(),
        "address": data["address"].strip(),
        "neighborhood": data["neighborhood"].strip(),
        "city": data["city"].strip(),
        "state": data["state"].strip(),
        "postal_code": data["postal_code"].strip(),
        "phone": data["phone"].strip(),
        "description": data["description"].strip(),
        "latitude": latitude,
        "longitude": longitude,
    }


@app.post("/api/market/register")
def register_market_route():
    """Cadastra um mercado aguardando aprovação. Pode criar a conta do responsável se não houver sessão."""
    token = read_bearer_token()
    user = None
    if token:
        try:
            user = user_from_token(token)
        except (BadSignature, SignatureExpired, TypeError, ValueError):
            user = None
        if user is None or not user["is_active"]:
            return jsonify(error="Token ausente ou inválido."), 401

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Envie um JSON com os dados do mercado."), 400

    try:
        market_fields = _validate_market_fields(data)
    except ValueError as error:
        return jsonify(error=str(error)), 400

    # Se não houver sessão, cria a conta do responsável.
    if user is None:
        email = data.get("email")
        password = data.get("password")
        if not isinstance(email, str) or not isinstance(password, str):
            return jsonify(error="Informe o e-mail e a senha do responsável."), 400
        email = email.strip().lower()
        if len(email) > 254 or not EMAIL_PATTERN.fullmatch(email):
            return jsonify(error="Digite um endereço de e-mail válido."), 400
        if len(password) < 8:
            return jsonify(error="A senha precisa ter pelo menos 8 caracteres."), 400

    try:
        with get_connection() as connection:
            with connection.transaction():
                if user is None:
                    # Cria a conta do responsável (comprador) com senha hasheada.
                    password_hash = generate_password_hash(password)
                    user_row = connection.execute(
                        """
                        INSERT INTO users (email, password_hash, role, is_active)
                        VALUES (%s, %s, 'buyer', TRUE)
                        RETURNING id, email, role, is_active
                        """,
                        (email, password_hash),
                    ).fetchone()
                    user = dict(user_row)

                # Cria o mercado aguardando aprovação.
                market_row = register_market(connection, user["id"], market_fields)

                # Vincula o usuário como owner ativo do mercado.
                link_market_user(connection, market_row["id"], user["id"])

        return jsonify({
            "message": "Cadastro recebido! Seu mercado está aguardando aprovação. Você poderá vender assim que for aprovado.",
            "market": dict(market_row),
        }), 201
    except psycopg.errors.UniqueViolation:
        return jsonify(error="Este e-mail já está cadastrado. Entre na sua conta ou use outro e-mail."), 409
    except RuntimeError as error:
        app.logger.error("Configuração de cadastro de mercado ausente: %s", error)
        return jsonify(error="O cadastro de mercado não está configurado no servidor."), 503
    except psycopg.Error:
        app.logger.exception("Falha ao cadastrar mercado.")
        return jsonify(error="Não foi possível cadastrar o mercado agora. Tente novamente."), 500


def market_timestamp_as_local(value):
    sao_paulo = ZoneInfo("America/Sao_Paulo")
    if value.tzinfo is None:
        return value.replace(tzinfo=sao_paulo)
    return value.astimezone(sao_paulo)


@app.post("/api/orders")
def create_order():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Envie um JSON com offer_id e quantity."), 400

    offer_id = data.get("offer_id")
    quantity = data.get("quantity")
    if isinstance(offer_id, bool) or not isinstance(offer_id, int) or offer_id < 1:
        return jsonify(error="Informe um offer_id válido."), 400
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
        return jsonify(error="A quantidade precisa ser um número inteiro maior que zero."), 400

    try:
        buyer = authenticated_buyer()
        if buyer is None:
            return jsonify(error="Entre na sua conta de comprador para reservar."), 401

        with get_connection() as connection:
            # Revalida a conta e bloqueia a oferta dentro da mesma transação.
            with connection.transaction():
                active_user = connection.execute(
                    "SELECT id, role, is_active FROM users WHERE id = %s FOR SHARE",
                    (buyer["id"],),
                ).fetchone()
                if active_user is None or not active_user["is_active"] or active_user["role"] != "buyer":
                    return jsonify(error="Entre na sua conta de comprador para reservar."), 401

                expire_pending_orders(connection, offer_id=offer_id)
                offer = connection.execute(
                    OFFER_SELECT + " WHERE o.id = %s FOR UPDATE OF o",
                    (offer_id,),
                ).fetchone()
                if offer is None:
                    return jsonify(error="Sacolão não encontrado."), 404
                if offer["status"] != "active" or not offer["market_is_active"] or not offer["market_is_verified"]:
                    return jsonify(error="Este sacolão não está disponível para reserva."), 409

                starts_at = market_timestamp_as_local(offer["pickup_starts_at"])
                ends_at = market_timestamp_as_local(offer["pickup_ends_at"])
                now = datetime.now(ZoneInfo("America/Sao_Paulo"))
                if now < starts_at:
                    return jsonify(error="A janela de retirada ainda não começou."), 409
                if now > ends_at:
                    return jsonify(error="A janela de retirada já encerrou."), 409
                if offer["quantity_available"] < quantity:
                    return jsonify(error="Não há sacolões suficientes disponíveis nessa quantidade."), 409

                unit_price = offer["price"]
                total_amount = unit_price * quantity
                expires_at = min(
                    now + timedelta(minutes=15),
                    ends_at,
                ).replace(tzinfo=None)
                order_row = None
                for _ in range(5):
                    pickup_code = make_pickup_code()
                    try:
                        # O savepoint permite tentar outro código sem perder a transação.
                        with connection.transaction():
                            order_row = connection.execute(
                                """
                                INSERT INTO orders (
                                    user_id, offer_id, quantity, unit_price, total_amount,
                                    status, pickup_code, expires_at
                                ) VALUES (%s, %s, %s, %s, %s, 'pending_payment', %s, %s)
                                RETURNING id
                                """,
                                (
                                    active_user["id"], offer_id, quantity,
                                    unit_price, total_amount, pickup_code,
                                    expires_at,
                                ),
                            ).fetchone()
                        break
                    except psycopg.errors.UniqueViolation as error:
                        if error.diag.constraint_name != "orders_pickup_code_unique":
                            raise
                if order_row is None:
                    raise PickupCodeGenerationError("Não foi possível gerar um código de retirada único.")

                connection.execute(
                    "UPDATE offers SET quantity_available = quantity_available - %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                    (quantity, offer_id),
                )
                complete_order = connection.execute(
                    ORDER_SELECT + " WHERE ord.id = %s AND ord.user_id = %s",
                    (order_row["id"], active_user["id"]),
                ).fetchone()

        return jsonify(order_to_json(complete_order)), 201
    except RuntimeError as error:
        app.logger.error("Configuração de reserva ausente: %s", error)
        return jsonify(error="A reserva não está configurada no servidor."), 503
    except PickupCodeGenerationError:
        app.logger.exception("Não foi possível gerar pickup_code após várias tentativas.")
        return jsonify(error="Não foi possível confirmar a reserva agora. Tente novamente."), 500
    except psycopg.Error:
        app.logger.exception("Falha ao criar reserva para a oferta %s.", offer_id)
        return jsonify(error="Não foi possível criar a reserva agora. Tente novamente."), 500


@app.get("/api/orders/me")
def list_my_orders():
    try:
        buyer = authenticated_buyer()
        if buyer is None:
            return jsonify(error="Entre na sua conta para ver seus pedidos."), 401
        with get_connection() as connection:
            with connection.transaction():
                expire_pending_orders(connection, user_id=buyer["id"])
                rows = connection.execute(
                    ORDER_SELECT + " WHERE ord.user_id = %s ORDER BY ord.created_at DESC, ord.id DESC",
                    (buyer["id"],),
                ).fetchall()
        return jsonify([order_to_json(row) for row in rows])
    except RuntimeError as error:
        app.logger.error("Configuração de pedidos ausente: %s", error)
        return jsonify(error="Não foi possível acessar os pedidos agora."), 503
    except psycopg.Error:
        app.logger.exception("Falha ao listar pedidos do comprador.")
        return jsonify(error="Não foi possível carregar seus pedidos agora."), 500


@app.get("/api/orders/<int:order_id>")
def get_my_order(order_id):
    try:
        buyer = authenticated_buyer()
        if buyer is None:
            return jsonify(error="Pedido não encontrado."), 404
        with get_connection() as connection:
            with connection.transaction():
                expire_pending_orders(connection, order_id=order_id)
                row = connection.execute(
                    ORDER_SELECT + " WHERE ord.id = %s AND ord.user_id = %s",
                    (order_id, buyer["id"]),
                ).fetchone()
        if row is None:
            return jsonify(error="Pedido não encontrado."), 404
        return jsonify(order_to_json(row))
    except RuntimeError as error:
        app.logger.error("Configuração de pedidos ausente: %s", error)
        return jsonify(error="Não foi possível acessar o pedido agora."), 503
    except psycopg.Error:
        app.logger.exception("Falha ao consultar pedido %s.", order_id)
        return jsonify(error="Não foi possível carregar este pedido agora."), 500


@app.post("/api/orders/<int:order_id>/pay-simulated")
def pay_order_simulated(order_id):
    try:
        buyer = authenticated_buyer()
        if buyer is None:
            return jsonify(error="Pedido não encontrado."), 404

        with get_connection() as connection:
            with connection.transaction():
                expire_pending_orders(connection, order_id=order_id)
                row = connection.execute(
                    ORDER_SELECT + " WHERE ord.id = %s AND ord.user_id = %s FOR UPDATE OF ord",
                    (order_id, buyer["id"]),
                ).fetchone()
                if row is None:
                    return jsonify(error="Pedido não encontrado."), 404
                if row["order_status"] == "confirmed":
                    return jsonify(order_to_json(row))
                if row["order_status"] in {"expired", "cancelled"}:
                    return jsonify(error="Este pedido expirou ou foi cancelado e não pode ser pago."), 409
                if row["order_status"] != "pending_payment":
                    return jsonify(error="Este pedido não está aguardando pagamento."), 409

                now = datetime.now(ZoneInfo("America/Sao_Paulo"))
                if row["expires_at"] is None or row["expires_at"] <= now.replace(tzinfo=None):
                    # Segurança adicional; a rotina de expiração normaliza status e estoque.
                    expire_pending_orders(connection, order_id=order_id)
                    return jsonify(error="O prazo para pagar esta reserva terminou."), 409
                connection.execute(
                    "UPDATE orders SET status = 'confirmed', paid_at = %s, expires_at = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s AND user_id = %s AND status = 'pending_payment'",
                    (now.replace(tzinfo=None), row["pickup_ends_at"], order_id, buyer["id"]),
                )
                paid_order = connection.execute(
                    ORDER_SELECT + " WHERE ord.id = %s AND ord.user_id = %s",
                    (order_id, buyer["id"]),
                ).fetchone()
        return jsonify(order_to_json(paid_order))
    except RuntimeError as error:
        app.logger.error("Configuração de pagamento simulado ausente: %s", error)
        return jsonify(error="Não foi possível confirmar o pedido agora."), 503
    except psycopg.Error:
        app.logger.exception("Falha ao simular pagamento do pedido %s.", order_id)
        return jsonify(error="Não foi possível confirmar o pagamento agora."), 500


@app.post("/api/orders/<int:order_id>/cancel")
def cancel_order(order_id):
    try:
        buyer = authenticated_buyer()
        if buyer is None:
            return jsonify(error="Pedido não encontrado."), 404

        with get_connection() as connection:
            with connection.transaction():
                expire_pending_orders(connection, order_id=order_id)
                row = connection.execute(
                    "SELECT id, offer_id, quantity, status FROM orders WHERE id = %s AND user_id = %s FOR UPDATE",
                    (order_id, buyer["id"]),
                ).fetchone()
                if row is None:
                    return jsonify(error="Pedido não encontrado."), 404
                if row["status"] != "pending_payment":
                    return jsonify(error="Só é possível cancelar pedidos aguardando pagamento."), 409
                changed = connection.execute(
                    "UPDATE orders SET status = 'cancelled', updated_at = CURRENT_TIMESTAMP WHERE id = %s AND user_id = %s AND status = 'pending_payment' RETURNING offer_id, quantity",
                    (order_id, buyer["id"]),
                ).fetchone()
                if changed:
                    connection.execute(
                        "UPDATE offers SET quantity_available = quantity_available + %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                        (changed["quantity"], changed["offer_id"]),
                    )
                cancelled_order = connection.execute(
                    ORDER_SELECT + " WHERE ord.id = %s AND ord.user_id = %s",
                    (order_id, buyer["id"]),
                ).fetchone()
        return jsonify(order_to_json(cancelled_order))
    except RuntimeError as error:
        app.logger.error("Configuração de cancelamento ausente: %s", error)
        return jsonify(error="Não foi possível cancelar o pedido agora."), 503
    except psycopg.Error:
        app.logger.exception("Falha ao cancelar pedido %s.", order_id)
        return jsonify(error="Não foi possível cancelar o pedido agora."), 500


@app.post("/api/orders/<int:order_id>/review")
def create_order_review(order_id):
    try:
        buyer = authenticated_buyer()
        if buyer is None:
            return jsonify(error="Entre na sua conta para avaliar o pedido."), 401

        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify(error="Envie um JSON com a nota da avaliação."), 400
        rating = data.get("rating")
        if isinstance(rating, bool) or not isinstance(rating, int) or not 1 <= rating <= 5:
            return jsonify(error="A nota deve ser um número inteiro de 1 a 5."), 400
        comment = data.get("comment")
        if comment is not None and not isinstance(comment, str):
            return jsonify(error="O comentário deve ser um texto."), 400
        comment = (comment or "").strip() or None
        if comment is not None and len(comment) > 280:
            return jsonify(error="O comentário deve ter no máximo 280 caracteres."), 400

        with get_connection() as connection:
            with connection.transaction():
                order = connection.execute(
                    """
                    SELECT ord.id, ord.user_id, ord.status, o.market_id
                    FROM orders AS ord
                    JOIN offers AS o ON o.id = ord.offer_id
                    WHERE ord.id = %s
                    FOR UPDATE OF ord
                    """,
                    (order_id,),
                ).fetchone()
                if order is None:
                    return jsonify(error="Pedido não encontrado."), 404
                if order["user_id"] != buyer["id"]:
                    return jsonify(error="Você não pode avaliar este pedido."), 403
                if order["status"] != "picked_up":
                    return jsonify(error="Só é possível avaliar pedidos já retirados."), 409

                existing = connection.execute(
                    "SELECT id FROM market_reviews WHERE order_id = %s",
                    (order_id,),
                ).fetchone()
                if existing is not None:
                    return jsonify(error="Este pedido já foi avaliado."), 409

                created_at = datetime.now(ZoneInfo("America/Sao_Paulo")).replace(tzinfo=None)
                try:
                    # Savepoint para converter avaliação concorrente em 409 sem abortar a transação.
                    with connection.transaction():
                        row = connection.execute(
                            """
                            INSERT INTO market_reviews
                                (order_id, market_id, user_id, rating, comment, created_at)
                            VALUES (%s, %s, %s, %s, %s, %s)
                            RETURNING id, order_id, market_id, user_id, rating, comment, created_at
                            """,
                            (order_id, order["market_id"], buyer["id"], rating, comment, created_at),
                        ).fetchone()
                except psycopg.errors.UniqueViolation:
                    return jsonify(error="Este pedido já foi avaliado."), 409

        return jsonify(review_to_json(row, with_order=True)), 201
    except RuntimeError as error:
        app.logger.error("Configuração de avaliações ausente: %s", error)
        return jsonify(error="A avaliação não está configurada no servidor."), 503
    except psycopg.Error:
        app.logger.exception("Falha ao avaliar o pedido %s.", order_id)
        return jsonify(error="Não foi possível enviar sua avaliação agora. Tente novamente."), 500


@app.get("/api/markets/<int:market_id>/reviews")
def list_market_reviews(market_id):
    try:
        with get_connection() as connection:
            market = connection.execute(
                "SELECT id FROM markets WHERE id = %s",
                (market_id,),
            ).fetchone()
            if market is None:
                return jsonify(error="Mercado não encontrado."), 404
            summary = connection.execute(
                """
                SELECT AVG(rating)::numeric(10, 2) AS avg_rating, COUNT(*) AS review_count
                FROM market_reviews
                WHERE market_id = %s
                """,
                (market_id,),
            ).fetchone()
            rows = connection.execute(
                """
                SELECT id, rating, comment, created_at
                FROM market_reviews
                WHERE market_id = %s
                ORDER BY created_at DESC, id DESC
                LIMIT 20
                """,
                (market_id,),
            ).fetchall()
        count = int(summary["review_count"] or 0)
        average = round(float(summary["avg_rating"]), 2) if summary["avg_rating"] is not None else None
        return jsonify(
            market_id=market_id,
            avg_rating=average,
            review_count=count,
            reviews=[review_to_json(row) for row in rows],
        )
    except RuntimeError as error:
        app.logger.error("Configuração de avaliações ausente: %s", error)
        return jsonify(error="As avaliações não estão configuradas no servidor."), 503
    except psycopg.Error:
        app.logger.exception("Falha ao consultar avaliações do mercado %s.", market_id)
        return jsonify(error="Não foi possível carregar as avaliações agora."), 500


@app.get("/api/admin/markets")
def admin_list_markets():
    """Lista todos os mercados para aprovação (protegido por X-Admin-Key)."""
    err = require_admin_key()
    if err is not None:
        return err
    try:
        with get_connection() as connection:
            rows = connection.execute(
                """
                SELECT m.id, m.name, m.neighborhood, m.city, m.state,
                       m.address, m.phone, m.latitude, m.longitude, m.created_at,
                       m.is_verified, m.is_active,
                       u.email AS owner_email
                FROM markets AS m
                LEFT JOIN market_users AS mu
                    ON mu.market_id = m.id AND mu.role = 'owner' AND mu.is_active = TRUE
                LEFT JOIN users AS u ON u.id = mu.user_id
                ORDER BY m.is_verified DESC, m.is_active DESC,
                         m.created_at DESC NULLS LAST, m.id DESC
                """
            ).fetchall()
        return jsonify([dict(r) for r in rows])
    except RuntimeError as error:
        app.logger.error("Configuração do admin ausente: %s", error)
        return jsonify(error="A administração não está configurada no servidor."), 503
    except psycopg.Error:
        app.logger.exception("Falha ao listar mercados para admin.")
        return jsonify(error="Não foi possível carregar os mercados agora."), 500


@app.post("/api/admin/markets/<int:market_id>/status")
def admin_market_status(market_id):
    """Aprova, desativa ou reativa um mercado (protegido por X-Admin-Key).

    Body JSON: {"action": "approve" | "deactivate" | "reactivate"}
    - approve / reactivate: is_verified = TRUE e is_active = TRUE
    - deactivate:           is_active = FALSE (mantém is_verified)
    """
    err = require_admin_key()
    if err is not None:
        return err
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Envie um JSON com o campo action."), 400
    action = data.get("action")
    if action not in ("approve", "deactivate", "reactivate"):
        return jsonify(
            error="Ação inválida. Use approve, deactivate ou reactivate."
        ), 400
    try:
        with get_connection() as connection:
            with connection.transaction():
                market = connection.execute(
                    "SELECT id, is_verified, is_active FROM markets WHERE id = %s",
                    (market_id,),
                ).fetchone()
                if market is None:
                    return jsonify(error="Mercado não encontrado."), 404
                if action in ("approve", "reactivate"):
                    connection.execute(
                        "UPDATE markets SET is_verified = TRUE, is_active = TRUE WHERE id = %s",
                        (market_id,),
                    )
                else:  # deactivate
                    connection.execute(
                        "UPDATE markets SET is_active = FALSE WHERE id = %s",
                        (market_id,),
                    )
        return jsonify(
            message="Status do mercado atualizado com sucesso.",
            market_id=market_id,
            action=action,
        ), 200
    except RuntimeError as error:
        app.logger.error("Configuração do admin ausente: %s", error)
        return jsonify(error="A administração não está configurada no servidor."), 503
    except psycopg.Error:
        app.logger.exception("Falha ao atualizar status do mercado %s.", market_id)
        return jsonify(error="Não foi possível atualizar o mercado agora."), 500


def offer_to_json(row):
    """Agrupa as colunas de mercado em um objeto aninhado."""
    offer = {key: value for key, value in row.items() if not key.startswith("market_")}
    offer["market"] = {
        "id": row["market_id"],
        "name": row["market_name"],
        "address": row["market_address"],
        "neighborhood": row["market_neighborhood"],
        "city": row["market_city"],
        "state": row["market_state"],
        "phone": row["market_phone"],
        "image_url": row["market_image_url"],
        "is_verified": row["market_is_verified"],
        "latitude": row["market_latitude"],
        "longitude": row["market_longitude"],
        "avg_rating": round(float(row["market_avg_rating"]), 2) if row["market_avg_rating"] is not None else None,
        "review_count": int(row["market_review_count"] or 0),
    }
    return offer


@app.get("/api/geocode")
def geocode():
    """Consulta o Geoapify por endereço e retorna até 5 opções com lat/lng."""
    if not GEOAPIFY_API_KEY:
        return jsonify(error="O serviço de endereços não está configurado no servidor."), 503

    street = (request.args.get("street") or "").strip()
    city = (request.args.get("city") or "").strip()
    state = (request.args.get("state") or "").strip()
    postalcode = (request.args.get("postalcode") or "").strip()

    if not street and not city and not state and not postalcode:
        return jsonify(error="Informe ao menos um campo de endereço para buscar."), 400

    # Monta o texto de busca para o Geoapify.
    partes = [p for p in [street, city, state, postalcode] if p]
    texto_busca = ", ".join(partes)

    # Monta a query para o Geoapify, limitada ao Brasil.
    params = {
        "text": texto_busca,
        "apiKey": GEOAPIFY_API_KEY,
        "limit": 5,
        "filter": "countrycode:br",
        "lang": "pt",
    }
    query = urllib.parse.urlencode(params)
    url = f"https://api.geoapify.com/v1/geocode/search?{query}"

    try:
        texto = _geocode_rate_limited(url)
        dados = json.loads(texto)
    except urllib.error.HTTPError as e:  # noqa: BLE001
        corpo = ""
        try:
            corpo = e.read().decode("utf-8")
        except Exception:
            pass
        app.logger.error(
            "Falha no Geoapify: tipo=%s status=%s corpo=%s",
            type(e).__name__,
            getattr(e, "code", None),
            corpo,
        )
        return jsonify(error="Não foi possível consultar o serviço de endereços. Tente novamente mais tarde."), 502
    except Exception as e:  # noqa: BLE001
        app.logger.error("Falha no Geoapify: tipo=%s", type(e).__name__)
        return jsonify(error="Não foi possível consultar o serviço de endereços. Tente novamente mais tarde."), 502

    features = dados.get("features", []) if isinstance(dados, dict) else []
    if not features:
        return jsonify(error="Não encontramos endereços para essa busca. Tente ajustar rua, bairro, cidade ou CEP."), 404

    opcoes = []
    for item in features[:5]:
        props = item.get("properties", {}) or {}
        lat = props.get("lat")
        lng = props.get("lon")
        if lat is None or lng is None:
            continue
        opcoes.append({
            "lat": float(lat),
            "lng": float(lng),
            "endereco": props.get("formatted", ""),
            "tipo": props.get("categories", [""])[0] if props.get("categories") else "",
        })

    return jsonify(opcoes=opcoes)


@app.get("/health")
def health():
    return jsonify(status="ok")


@app.get("/api/offers")
def list_offers():
    category = request.args.get("category")
    if category is not None and category not in VALID_CATEGORIES:
        return jsonify(error="Categoria inválida. Use fruits, vegetables ou mixed."), 400

    # Não exibe ofertas cuja janela de retirada já encerrou (horário de São Paulo).
    now_sp = datetime.now(ZoneInfo("America/Sao_Paulo")).replace(tzinfo=None)
    query = OFFER_SELECT + " WHERE o.status = %s AND o.quantity_available > 0 AND m.is_active = TRUE AND m.is_verified = TRUE AND o.pickup_ends_at > %s"
    params = ["active", now_sp]
    if category:
        query += " AND o.category = %s"
        params.append(category)
    query += " ORDER BY o.created_at DESC, o.id DESC"

    try:
        with get_connection() as connection:
            rows = connection.execute(query, params).fetchall()
        return jsonify([offer_to_json(row) for row in rows])
    except RuntimeError as error:
        app.logger.error("Configuração da API ausente: %s", error)
        return jsonify(error="A conexão com o banco não está configurada."), 503
    except psycopg.Error:
        app.logger.exception("Falha ao consultar ofertas.")
        return jsonify(error="Não foi possível consultar as ofertas."), 500


@app.get("/api/offers/<int:offer_id>")
def get_offer(offer_id):
    try:
        with get_connection() as connection:
            row = connection.execute(
                OFFER_SELECT + " WHERE o.id = %s AND m.is_active = TRUE AND m.is_verified = TRUE",
                (offer_id,),
            ).fetchone()
        if row is None:
            return jsonify(error="Oferta não encontrada."), 404
        return jsonify(offer_to_json(row))
    except RuntimeError as error:
        app.logger.error("Configuração da API ausente: %s", error)
        return jsonify(error="A conexão com o banco não está configurada."), 503
    except psycopg.Error:
        app.logger.exception("Falha ao consultar oferta %s.", offer_id)
        return jsonify(error="Não foi possível consultar a oferta."), 500


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.getenv("PORT", "5000")), debug=False)

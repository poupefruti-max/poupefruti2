"""Consultas e validação dos dados do painel de mercado."""

from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo


SAO_PAULO = ZoneInfo("America/Sao_Paulo")
CATEGORIES = {"fruits", "vegetables", "mixed"}


def market_summary(connection, market_id):
    now = datetime.now(SAO_PAULO)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)
    return connection.execute(
        """
        SELECT
          (SELECT count(*) FROM offers
           WHERE market_id = %s AND status = 'active') AS active_offers,
          (SELECT count(*) FROM orders ord JOIN offers o ON o.id = ord.offer_id
           WHERE o.market_id = %s AND ord.status = 'confirmed'
             AND ord.paid_at IS NOT NULL AND ord.picked_up_at IS NULL) AS paid_pending_pickup,
          (SELECT count(*) FROM orders ord JOIN offers o ON o.id = ord.offer_id
           WHERE o.market_id = %s AND ord.picked_up_at >= %s
             AND ord.picked_up_at < %s) AS picked_up_today
        """,
        (market_id, market_id, market_id, start.replace(tzinfo=None), end.replace(tzinfo=None)),
    ).fetchone()


def market_offers(connection, market_id, q=None, status=None, period=None, limit=20, offset=0):
    """Busca ofertas do mercado com busca por texto, filtro de status, período e paginação."""
    where = ["market_id = %s"]
    params = [market_id]

    if q:
        where.append("(title ILIKE %s OR description ILIKE %s OR contents_summary ILIKE %s)")
        search = f"%{q}%"
        params.extend([search, search, search])

    if status and status != "all":
        where.append("status = %s")
        params.append(status)

    if period and period != "all":
        now = datetime.now(SAO_PAULO)
        if period == "today":
            start = now.replace(hour=0, minute=0, second=0, microsecond=0)
            where.append("created_at >= %s")
            params.append(start.replace(tzinfo=None))
        elif period == "last_7_days":
            start = now - timedelta(days=7)
            where.append("created_at >= %s")
            params.append(start.replace(tzinfo=None))
        elif period == "last_30_days":
            start = now - timedelta(days=30)
            where.append("created_at >= %s")
            params.append(start.replace(tzinfo=None))

    where_sql = " AND ".join(where)

    count_row = connection.execute(
        f"SELECT COUNT(*) AS total FROM offers WHERE {where_sql}",
        tuple(params),
    ).fetchone()
    total = count_row["total"]

    params.extend([limit, offset])
    rows = connection.execute(
        f"""
        SELECT id, title, category, price, quantity_total, quantity_available,
               pickup_starts_at, pickup_ends_at, status
        FROM offers WHERE {where_sql}
        ORDER BY created_at DESC, id DESC
        LIMIT %s OFFSET %s
        """,
        tuple(params),
    ).fetchall()

    return {"offers": [dict(row) for row in rows], "total": total}


def market_orders(connection, market_id):
    return connection.execute(
        """
        SELECT ord.id, o.title AS offer_title, ord.quantity, ord.total_amount,
               ord.status, ord.paid_at, ord.picked_up_at
        FROM orders ord JOIN offers o ON o.id = ord.offer_id
        WHERE o.market_id = %s
        ORDER BY ord.created_at DESC, ord.id DESC
        """,
        (market_id,),
    ).fetchall()


def validate_offer(data):
    if not isinstance(data, dict):
        raise ValueError("Envie os dados do sacolão em JSON.")
    title = data.get("title")
    if not isinstance(title, str) or not title.strip():
        raise ValueError("Informe o título do sacolão.")
    if not isinstance(data.get("category"), str) or data["category"] not in CATEGORIES:
        raise ValueError("Categoria inválida.")

    def decimal_field(name, optional=False):
        value = data.get(name)
        if optional and value in (None, ""):
            return None
        try:
            number = Decimal(str(value))
        except (InvalidOperation, ValueError):
            raise ValueError(f"Valor inválido para {name}.") from None
        if not number.is_finite() or number <= 0:
            raise ValueError(f"{name} deve ser maior que zero.")
        return number

    price = decimal_field("price")
    original_price = decimal_field("original_price")
    if original_price < price:
        raise ValueError("O preço original deve ser maior ou igual ao preço.")
    quantity = data.get("quantity_total")
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
        raise ValueError("A quantidade deve ser um inteiro maior que zero.")

    def local_datetime(name):
        try:
            value = datetime.fromisoformat(data[name])
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"Data inválida para {name}.") from None
        if value.tzinfo is None:
            value = value.replace(tzinfo=SAO_PAULO)
        else:
            value = value.astimezone(SAO_PAULO)
        return value

    starts = local_datetime("pickup_starts_at")
    ends = local_datetime("pickup_ends_at")
    if ends <= starts:
        raise ValueError("O fim da retirada deve ser depois do início.")
    for name in ("description", "contents_summary", "image_url"):
        if data.get(name) is not None and not isinstance(data[name], str):
            raise ValueError(f"Valor inválido para {name}.")
    return {
        "title": title.strip(),
        "category": data["category"],
        "description": data.get("description") or None,
        "contents_summary": data.get("contents_summary") or None,
        "weight_kg": decimal_field("weight_kg", optional=True),
        "price": price,
        "original_price": original_price,
        "quantity_total": quantity,
        "image_url": data.get("image_url") or None,
        "pickup_starts_at": starts.replace(tzinfo=None),
        "pickup_ends_at": ends.replace(tzinfo=None),
    }


def insert_market_offer(connection, market_id, offer):
    return connection.execute(
        """
        INSERT INTO offers
          (market_id, title, category, description, contents_summary, weight_kg,
           price, original_price, quantity_total, quantity_available, image_url,
           pickup_starts_at, pickup_ends_at, status)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'active')
        RETURNING id, title, category, price, quantity_total, quantity_available,
                  pickup_starts_at, pickup_ends_at, status
        """,
        (market_id, offer["title"], offer["category"], offer["description"],
         offer["contents_summary"], offer["weight_kg"], offer["price"],
         offer["original_price"], offer["quantity_total"], offer["quantity_total"],
         offer["image_url"], offer["pickup_starts_at"], offer["pickup_ends_at"]),
    ).fetchone()


def register_market(connection, user_id, market_data):
    """Cadastra um novo mercado aguardando aprovação (is_verified=false, is_active=false)."""
    return connection.execute(
        """
        INSERT INTO markets
          (name, address, neighborhood, city, state, postal_code, phone, description,
           latitude, longitude, is_verified, is_active)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, FALSE, FALSE)
        RETURNING id, name, address, neighborhood, city, state, postal_code, phone,
                  latitude, longitude, description, is_verified, is_active, created_at
        """,
        (market_data["name"], market_data["address"], market_data["neighborhood"],
         market_data["city"], market_data["state"], market_data.get("postal_code"),
         market_data.get("phone"), market_data.get("description"),
         market_data.get("latitude"), market_data.get("longitude")),
    ).fetchone()


def link_market_user(connection, market_id, user_id):
    """Cria vínculo owner ativo entre usuário e mercado."""
    return connection.execute(
        """
        INSERT INTO market_users (market_id, user_id, role, is_active)
        VALUES (%s, %s, 'owner', TRUE)
        RETURNING id, market_id, user_id, role, is_active
        """,
        (market_id, user_id),
    ).fetchone()


# Campos permitidos para atualização de sacolão via PATCH.
# Quaisquer outros campos (ex.: market_id, status, id) são ignorados,
# impedindo injeção de SQL por nome de coluna e alterações não autorizadas.
ALLOWED_UPDATE_FIELDS = {
    "title",
    "category",
    "description",
    "contents_summary",
    "weight_kg",
    "price",
    "original_price",
    "quantity_total",
    "quantity_available",
    "image_url",
    "pickup_starts_at",
    "pickup_ends_at",
}


def validate_offer_update(data):
    """Valida campos opcionais de atualização de sacolão (PATCH).

    Retorna um dicionário contendo somente os campos permitidos, já validados.
    Campos desconhecidos (market_id, status, id, etc.) são ignorados.
    Levanta ValueError se não sobrar nenhum campo válido.
    """
    if not isinstance(data, dict):
        raise ValueError("Envie os dados do sacolão em JSON.")

    fields = {}

    def decimal_field(name, value):
        if value is None or value == "":
            return None
        try:
            number = Decimal(str(value))
        except (InvalidOperation, ValueError):
            raise ValueError(f"Valor inválido para {name}.") from None
        if not number.is_finite() or number <= 0:
            raise ValueError(f"{name} deve ser maior que zero.")
        return number

    if "title" in data:
        title = data["title"]
        if not isinstance(title, str) or not title.strip():
            raise ValueError("Informe o título do sacolão.")
        fields["title"] = title.strip()

    if "category" in data:
        category = data["category"]
        if not isinstance(category, str) or category not in CATEGORIES:
            raise ValueError("Categoria inválida.")
        fields["category"] = category

    if "description" in data:
        description = data["description"]
        if description is not None and not isinstance(description, str):
            raise ValueError("Valor inválido para description.")
        fields["description"] = description

    if "contents_summary" in data:
        contents_summary = data["contents_summary"]
        if contents_summary is not None and not isinstance(contents_summary, str):
            raise ValueError("Valor inválido para contents_summary.")
        fields["contents_summary"] = contents_summary

    if "weight_kg" in data:
        fields["weight_kg"] = decimal_field("weight_kg", data["weight_kg"])

    if "price" in data:
        fields["price"] = decimal_field("price", data["price"])

    if "original_price" in data:
        fields["original_price"] = decimal_field("original_price", data["original_price"])

    if "price" in fields and "original_price" in fields:
        if fields["original_price"] < fields["price"]:
            raise ValueError("O preço original deve ser maior ou igual ao preço.")

    if "quantity_total" in data:
        quantity_total = data["quantity_total"]
        if isinstance(quantity_total, bool) or not isinstance(quantity_total, int) or quantity_total < 1:
            raise ValueError("A quantidade total deve ser um inteiro maior que zero.")
        fields["quantity_total"] = quantity_total

    if "quantity_available" in data:
        quantity_available = data["quantity_available"]
        if isinstance(quantity_available, bool) or not isinstance(quantity_available, int) or quantity_available < 0:
            raise ValueError("A quantidade disponível não pode ser negativa.")
        fields["quantity_available"] = quantity_available

    if "image_url" in data:
        image_url = data["image_url"]
        if image_url is not None and not isinstance(image_url, str):
            raise ValueError("Valor inválido para image_url.")
        fields["image_url"] = image_url

    if "pickup_starts_at" in data:
        fields["pickup_starts_at"] = data["pickup_starts_at"]

    if "pickup_ends_at" in data:
        fields["pickup_ends_at"] = data["pickup_ends_at"]

    if not fields:
        raise ValueError("Nenhum campo válido para atualização.")

    return fields


def update_market_offer(connection, offer_id, market_id, fields):
    """Atualiza campos de uma oferta, apenas se pertencer ao mercado.

    Apenas os campos em ALLOWED_UPDATE_FIELDS são aceitos; qualquer outra chave
    é ignorada antes de montar o SQL, impedindo injeção por nome de coluna.
    """
    exists = connection.execute(
        """
        SELECT id FROM offers WHERE id = %s AND market_id = %s
        """,
        (offer_id, market_id),
    ).fetchone()
    if exists is None:
        return None

    set_parts = []
    params = []
    for key, value in fields.items():
        if key not in ALLOWED_UPDATE_FIELDS:
            continue
        set_parts.append(f"{key} = %s")
        params.append(value)
    set_parts.append("updated_at = CURRENT_TIMESTAMP")
    params.append(offer_id)

    return connection.execute(
        f"""
        UPDATE offers
        SET {', '.join(set_parts)}
        WHERE id = %s
        RETURNING id, title, category, description, contents_summary, weight_kg,
                  price, original_price, quantity_total, quantity_available,
                  pickup_starts_at, pickup_ends_at, image_url, status
        """,
        tuple(params),
    ).fetchone()


def cancel_market_offer(connection, offer_id, market_id):
    """Cancela uma oferta ativa do mercado, se não houver pagamento pendente."""
    row = connection.execute(
        """
        SELECT id FROM offers WHERE id = %s AND market_id = %s AND status = 'active'
        """,
        (offer_id, market_id),
    ).fetchone()
    if row is None:
        return None

    blocking = connection.execute(
        """
        SELECT COUNT(*) AS total FROM orders
        WHERE offer_id = %s AND status IN ('confirmed', 'pending_payment')
        """,
        (offer_id,),
    ).fetchone()
    if blocking["total"] > 0:
        return "blocked"

    return connection.execute(
        """
        UPDATE offers
        SET status = 'cancelled', updated_at = CURRENT_TIMESTAMP
        WHERE id = %s
        RETURNING id, title, status
        """,
        (offer_id,),
    ).fetchone()


def reactivate_market_offer(connection, offer_id, market_id):
    """Reativa uma oferta cancelada, se houver estoque e janela de retirada não vencida."""
    row = connection.execute(
        """
        SELECT id, quantity_available, pickup_ends_at
        FROM offers WHERE id = %s AND market_id = %s AND status = 'cancelled'
        """,
        (offer_id, market_id),
    ).fetchone()
    if row is None:
        return None

    if row["quantity_available"] < 1:
        return "no_stock"

    now = datetime.now(SAO_PAULO).replace(tzinfo=None)
    ends_at = row["pickup_ends_at"]
    if ends_at.tzinfo is not None:
        ends_at = ends_at.replace(tzinfo=None)
    if ends_at <= now:
        return "window_expired"

    return connection.execute(
        """
        UPDATE offers
        SET status = 'active', updated_at = CURRENT_TIMESTAMP
        WHERE id = %s
        RETURNING id, title, category, description, contents_summary, weight_kg,
                  price, original_price, quantity_total, quantity_available,
                  pickup_starts_at, pickup_ends_at, image_url, status
        """,
        (offer_id,),
    ).fetchone()


def delete_market_offer(connection, offer_id, market_id):
    """Apaga uma oferta cancelada apenas se nunca houver pedido vinculado."""
    row = connection.execute(
        """
        SELECT id FROM offers WHERE id = %s AND market_id = %s AND status = 'cancelled'
        """,
        (offer_id, market_id),
    ).fetchone()
    if row is None:
        return None

    has_orders = connection.execute(
        """
        SELECT COUNT(*) AS total FROM orders WHERE offer_id = %s
        """,
        (offer_id,),
    ).fetchone()
    if has_orders["total"] > 0:
        return "has_orders"

    return connection.execute(
        """
        DELETE FROM offers
        WHERE id = %s
        RETURNING id, title, status
        """,
        (offer_id,),
    ).fetchone()


def validate_pickup_code(connection, market_id, pickup_code):
    """Busca pedido pelo código de retirada, só entre ofertas deste mercado."""
    return connection.execute(
        """
        SELECT ord.id, ord.status, ord.paid_at, ord.picked_up_at
        FROM orders AS ord
        JOIN offers AS o ON o.id = ord.offer_id
        WHERE o.market_id = %s AND ord.pickup_code = %s
        FOR UPDATE OF ord
        """,
        (market_id, pickup_code),
    ).fetchone()


def confirm_pickup(connection, order_id, picked_up_at):
    """Marca o pedido como retirado, apenas se estiver confirmado e pago."""
    return connection.execute(
        """
        UPDATE orders
        SET status = 'picked_up', picked_up_at = %s, updated_at = CURRENT_TIMESTAMP
        WHERE id = %s AND status = 'confirmed' AND paid_at IS NOT NULL
        RETURNING id
        """,
        (picked_up_at, order_id),
    ).fetchone()

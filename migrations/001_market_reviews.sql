-- Avaliações de mercados feitas por compradores após a retirada.
-- Aplicar no Neon antes de publicar a API/frontend. Nenhuma tabela existente é alterada.

CREATE TABLE IF NOT EXISTS market_reviews (
    id BIGSERIAL PRIMARY KEY,
    order_id BIGINT NOT NULL UNIQUE REFERENCES orders(id),
    market_id BIGINT NOT NULL REFERENCES markets(id),
    user_id BIGINT NOT NULL REFERENCES users(id),
    rating SMALLINT NOT NULL CHECK (rating BETWEEN 1 AND 5),
    comment TEXT CHECK (comment IS NULL OR char_length(comment) <= 280),
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS market_reviews_market_id_idx ON market_reviews (market_id);

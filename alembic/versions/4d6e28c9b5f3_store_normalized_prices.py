"""Store typed prices without replacing the extracted source text.

Revision ID: 4d6e28c9b5f3
Revises: 5b0ad7c82fe1
"""

import sqlalchemy as sa

from alembic import op

revision = "4d6e28c9b5f3"  # pragma: allowlist secret
down_revision = "5b0ad7c82fe1"  # pragma: allowlist secret
branch_labels = None
depends_on = None


def upgrade() -> None:
    # One parser for stored amounts, including rows written by an older worker.
    # A separator followed by three digits is grouping, not decimal precision.
    op.execute(
        sa.DDL(r"""
        CREATE FUNCTION public.catalog_price_parts(written text, OUT amount numeric, OUT currency text)
        LANGUAGE plpgsql IMMUTABLE STRICT PARALLEL SAFE
        SET search_path = pg_catalog
        AS $price$
        DECLARE
            -- Recognize uppercase currency labels even in a database using the C locale.
            normalized text := translate(
                written,
                U&'\00A0\202FABCDEFGHIJKLMNOPQRSTUVWXYZАБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ',
                '  abcdefghijklmnopqrstuvwxyzабвгдеёжзийклмнопрстуфхцчшщъыьэюя'
            );
            number_pattern constant text :=
                '(?:[0-9]{1,15}(?:[.,][0-9]{1,2})?'
                '|[0-9]{1,3}(?: [0-9]{3}){1,4}(?:[.,][0-9]{1,2})?'
                '|[0-9]{1,3}(?:[.][0-9]{3}){1,4}(?:,[0-9]{1,2})?'
                '|[0-9]{1,3}(?:,[0-9]{3}){1,4}(?:[.][0-9]{1,2})?)';
            marker_pattern constant text :=
                '(?:₽|rub|руб(?:ль|ля|лей)?[.]?|р[.]?|€|eur|евро|usd|us[$]|byn|gbp|£|kzt|₸|тенге|uah|₴|грн[.]?)';
            parts text[];
            digits text;
            marker text;
        BEGIN
            -- Require the entire value to be one amount with one explicit currency.
            -- No ranges, multiple currencies, arbitrary $ or implicit rubles.
            parts := regexp_match(
                normalized,
                '^[[:space:]]*(' || number_pattern || ')[[:space:]]*(' || marker_pattern || ')[[:space:]]*$'
            );
            IF parts IS NOT NULL THEN
                digits := parts[1];
                marker := parts[2];
            ELSE
                parts := regexp_match(
                    normalized,
                    '^[[:space:]]*(' || marker_pattern || ')[[:space:]]*(' || number_pattern || ')[[:space:]]*$'
                );
                IF parts IS NULL THEN
                    RETURN;
                END IF;
                marker := parts[1];
                digits := parts[2];
            END IF;

            IF digits ~ '^[0-9]{1,3}(?:[.][0-9]{3})+(?:,|$)' THEN
                digits := replace(digits, '.', '');
            ELSIF digits ~ '^[0-9]{1,3}(?:,[0-9]{3})+(?:[.]|$)' THEN
                digits := replace(digits, ',', '');
            END IF;
            currency := CASE rtrim(marker, '.')
                WHEN '₽' THEN 'RUB' WHEN 'rub' THEN 'RUB' WHEN 'р' THEN 'RUB'
                WHEN 'руб' THEN 'RUB' WHEN 'рубль' THEN 'RUB' WHEN 'рубля' THEN 'RUB' WHEN 'рублей' THEN 'RUB'
                WHEN '€' THEN 'EUR' WHEN 'eur' THEN 'EUR' WHEN 'евро' THEN 'EUR'
                WHEN 'usd' THEN 'USD' WHEN 'us$' THEN 'USD'
                WHEN 'byn' THEN 'BYN'
                WHEN 'gbp' THEN 'GBP' WHEN '£' THEN 'GBP'
                WHEN 'kzt' THEN 'KZT' WHEN '₸' THEN 'KZT' WHEN 'тенге' THEN 'KZT'
                WHEN 'uah' THEN 'UAH' WHEN '₴' THEN 'UAH' WHEN 'грн' THEN 'UAH'
            END;
            IF currency IS NOT NULL THEN
                amount := replace(replace(digits, ' ', ''), ',', '.')::numeric;
            END IF;
        END;
        $price$
        """)
    )
    op.execute(
        """
        ALTER TABLE posts
            ADD COLUMN price_amount numeric(17, 2) GENERATED ALWAYS AS
                ((public.catalog_price_parts(price)).amount) STORED,
            ADD COLUMN price_currency text GENERATED ALWAYS AS
                ((public.catalog_price_parts(price)).currency) STORED
        """
    )
    op.execute(
        """
        ALTER TABLE price_events
            ADD COLUMN value_amount numeric(17, 2) GENERATED ALWAYS AS
                (CASE WHEN kind = 'absolute' THEN (public.catalog_price_parts(value)).amount END) STORED,
            ADD COLUMN value_currency text GENERATED ALWAYS AS
                (CASE WHEN kind = 'absolute' THEN (public.catalog_price_parts(value)).currency END) STORED
        """
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE price_events DROP COLUMN value_currency, DROP COLUMN value_amount"
    )
    op.execute("ALTER TABLE posts DROP COLUMN price_currency, DROP COLUMN price_amount")
    op.execute("DROP FUNCTION public.catalog_price_parts(text)")

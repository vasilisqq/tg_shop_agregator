-- Run once as the DB administrator against the existing catalog database.
-- Set the login password separately via psql \password storefront_reader.
CREATE ROLE storefront_reader LOGIN;
ALTER ROLE storefront_reader SET default_transaction_read_only = on;
GRANT USAGE ON SCHEMA public TO storefront_reader;
GRANT SELECT ON public.publications, public.channels, public.categories, public.price_events,
    public.publication_photos TO storefront_reader;
GRANT SELECT (id, publication_id, position, active, name, brand, description, price,
    price_amount, price_currency, price_changed_at, size, measures, kind, seller)
    ON public.posts TO storefront_reader;
GRANT SELECT (publication_id, channel_id, id, deleted) ON public.messages TO storefront_reader;

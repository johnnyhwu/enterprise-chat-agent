-- =============================================================================
-- Non-superuser application role for true PostgreSQL RLS enforcement
-- (Superusers bypass FORCE ROW LEVEL SECURITY; services MUST connect as enterprise_chat_app.)
-- =============================================================================

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'enterprise_chat_app') THEN
        CREATE ROLE enterprise_chat_app LOGIN PASSWORD 'enterprise_chat_app_pass'
            NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;
    END IF;
END
$$;

GRANT USAGE ON SCHEMA public TO enterprise_chat_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO enterprise_chat_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO enterprise_chat_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO enterprise_chat_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO enterprise_chat_app;

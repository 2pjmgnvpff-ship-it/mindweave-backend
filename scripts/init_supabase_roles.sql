-- MindWeave (心络) Supabase / Managed PostgreSQL Role & Least-Privilege Grant Bootstrap (MW-094)
--
-- Usage:
--   1. Replace the three CHANGE_ME_* passwords below with strong random secrets.
--   2. Paste and run once in Supabase SQL Editor (or psql as a database admin role)
--      BEFORE deploying Cloud Run / running `alembic upgrade head`.
--   3. Set MINDWEAVE_MIGRATION_DATABASE_URL (mindweave_owner),
--      MINDWEAVE_APP_DATABASE_URL (mindweave_app), and
--      MINDWEAVE_SYSTEM_DATABASE_URL (mindweave_system) accordingly.
--   4. External managed databases do NOT auto-run migrations unless you explicitly set
--      `MINDWEAVE_MIGRATE_ON_BOOT=true` or run `alembic upgrade head` in your release job.
--
-- Role Separation & RLS Model (matches migrations 0001_baseline .. 0003_p0_auth_revocation):
--   - `mindweave_owner`: Alembic DDL owner for tables, indexes, RLS policies, and schema upgrades
--                        (`0001_baseline_baseline_schema_and_rls_policies`,
--                         `0002_v16_card_meta_and_favorites`, `0003_p0_auth_revocation`).
--   - `mindweave_app`:   Least-privilege runtime API role (`NOSUPERUSER NOBYPASSRLS`); strictly
--                        enforced by `ENABLE` + `FORCE ROW LEVEL SECURITY` (`tenant_isolation`
--                        policy on every tenant table, including `consumed_reauth_jtis` in 0003).
--   - `mindweave_system`: Internal auth/worker/bootstrap role (`NOSUPERUSER BYPASSRLS`) used
--                         only for controlled cross-tenant system flows (OTP, refresh, purge).

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mindweave_owner') THEN
    CREATE ROLE mindweave_owner LOGIN PASSWORD 'CHANGE_ME_OWNER_PASSWORD' NOSUPERUSER;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mindweave_app') THEN
    CREATE ROLE mindweave_app LOGIN PASSWORD 'CHANGE_ME_APP_PASSWORD' NOSUPERUSER NOBYPASSRLS;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mindweave_system') THEN
    CREATE ROLE mindweave_system LOGIN PASSWORD 'CHANGE_ME_SYSTEM_PASSWORD' NOSUPERUSER BYPASSRLS;
  END IF;
END
$$;

-- Grant database connection/temp privileges dynamically on the active database
-- (works on both Supabase default `postgres` DB and dedicated `mindweave` DBs).
DO $$
DECLARE
  target_db text := current_database();
BEGIN
  EXECUTE format(
    'GRANT CONNECT, TEMP ON DATABASE %I TO mindweave_owner, mindweave_app, mindweave_system',
    target_db
  );
  EXECUTE format('GRANT CREATE ON DATABASE %I TO mindweave_owner', target_db);
END
$$;

-- Least-privilege schema grants:
-- Only `mindweave_owner` may create/alter DDL objects in `public`; runtime roles get USAGE only.
-- Note: On self-hosted / Cloud SQL PostgreSQL 15/16 (matching `.github/workflows/ci.yml` and
-- `scripts/entrypoint.sh`), you may additionally run `ALTER SCHEMA public OWNER TO mindweave_owner;`.
GRANT USAGE, CREATE ON SCHEMA public TO mindweave_owner;
GRANT USAGE ON SCHEMA public TO mindweave_app, mindweave_system;
REVOKE CREATE ON SCHEMA public FROM mindweave_app, mindweave_system;

-- On managed PostgreSQL (Supabase / Cloud SQL) where the admin role is not a superuser,
-- ensure CURRENT_USER is a member of `mindweave_owner` so ALTER DEFAULT PRIVILEGES below succeeds.
DO $$
BEGIN
  IF current_user <> 'mindweave_owner' THEN
    EXECUTE format('GRANT mindweave_owner TO %I', current_user);
  END IF;
EXCEPTION
  WHEN insufficient_privilege THEN
    RAISE NOTICE 'Skipping role membership grant for %; execute ALTER DEFAULT PRIVILEGES as mindweave_owner if needed.', current_user;
END
$$;

BEGIN;

-- Existing tables & sequences (idempotent if re-run after Alembic migrations 0001..0005).
-- Executed atomically inside BEGIN..COMMIT so there is ZERO transient window on non-RLS tables.
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO mindweave_app, mindweave_system;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO mindweave_app, mindweave_system;

-- Future tables & sequences created by `mindweave_owner` during Alembic migrations:
ALTER DEFAULT PRIVILEGES FOR ROLE mindweave_owner IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO mindweave_app, mindweave_system;
ALTER DEFAULT PRIVILEGES FOR ROLE mindweave_owner IN SCHEMA public
  GRANT USAGE, SELECT ON SEQUENCES TO mindweave_app, mindweave_system;

-- P0-02 Least-Privilege Hardening (matches migration 0005_harden_app_role_privileges):
-- Prevent future non-RLS tables from automatically inheriting `mindweave_app` grants,
-- and strictly enforce dynamically via `pg_class.relrowsecurity` that `mindweave_app` ONLY
-- holds DML grants on RLS-protected tables (`relrowsecurity = true`) and ZERO privileges on
-- any non-RLS system/meta table (current or future!).
ALTER DEFAULT PRIVILEGES FOR ROLE mindweave_owner IN SCHEMA public
  REVOKE ALL ON TABLES FROM mindweave_app;

DO $$
DECLARE
  rec record;
  non_rls_tbl text;
BEGIN
  -- 1. Explicitly revoke on the 7 core non-RLS tables if present
  FOREACH non_rls_tbl IN ARRAY ARRAY[
    'users',
    'auth_identities',
    'refresh_tokens',
    'email_otp_challenges',
    'background_jobs',
    'audit_log',
    'alembic_version'
  ] LOOP
    IF EXISTS (
      SELECT 1
      FROM information_schema.tables
      WHERE table_schema = 'public' AND table_name = non_rls_tbl
    ) THEN
      EXECUTE format('REVOKE ALL PRIVILEGES ON TABLE public.%I FROM mindweave_app', non_rls_tbl);
    END IF;
  END LOOP;

  -- 2. Dynamic fail-closed sweep across ALL public base tables using pg_class.relrowsecurity
  FOR rec IN
    SELECT c.relname, c.relrowsecurity
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public' AND c.relkind = 'r'
  LOOP
    IF rec.relrowsecurity THEN
      EXECUTE format(
        'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.%I TO mindweave_app',
        rec.relname
      );
    ELSE
      EXECUTE format('REVOKE ALL PRIVILEGES ON TABLE public.%I FROM mindweave_app', rec.relname);
    END IF;
  END LOOP;
END
$$;

COMMIT;


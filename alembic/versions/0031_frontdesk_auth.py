"""Move password and Google identity to the backend user record."""

from alembic import op

revision = "0031_frontdesk_auth"
down_revision = "0030_audited_stage_decisions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE public.users ADD COLUMN google_subject text UNIQUE")
    op.execute("""
        UPDATE public.users u SET google_subject=a.account_id
        FROM public.better_auth_accounts a
        WHERE a.user_id=u.id AND a.provider_id='google'
    """)
    op.execute("""
        UPDATE public.users u SET password_hash=a.password
        FROM public.better_auth_accounts a
        WHERE a.user_id=u.id AND a.provider_id='credential' AND u.password_hash IS NULL
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION public.bootstrap_tenant(tenant_name text) RETURNS uuid
        LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
        DECLARE tid uuid; actor uuid:=public.actor_context();
        BEGIN
            IF actor IS NULL OR NOT EXISTS(SELECT 1 FROM public.users WHERE id=actor) THEN
                RAISE EXCEPTION 'Authenticated actor required' USING ERRCODE='42501';
            END IF;
            tenant_name := btrim(tenant_name);
            IF length(tenant_name) NOT BETWEEN 1 AND 200 THEN
                RAISE EXCEPTION 'Invalid organization name' USING ERRCODE='22023';
            END IF;
            PERFORM pg_advisory_xact_lock(hashtextextended('company:'||actor::text,0));
            SELECT t.id INTO tid FROM public.tenants t JOIN public.tenant_members m
                ON m.tenant_id=t.id WHERE m.user_id=actor AND m.role='admin'
                  AND lower(t.name)=lower(tenant_name) ORDER BY t.created_at LIMIT 1;
            IF tid IS NOT NULL THEN RETURN tid; END IF;
            tid := gen_random_uuid();
            INSERT INTO public.tenants VALUES(tid,now(),tenant_name,'Asia/Kolkata');
            INSERT INTO public.tenant_members VALUES(gen_random_uuid(),now(),tid,actor,'admin');
            INSERT INTO public.tenant_retention_settings VALUES(gen_random_uuid(),now(),tid,7,30);
            RETURN tid;
        END $$;
    """)


def downgrade() -> None:
    raise RuntimeError("Restore a verified backup to preserve registered organizations.")

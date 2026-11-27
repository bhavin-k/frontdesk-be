"""Four company roles with explicit admin ownership and DB write restrictions."""

from alembic import op

revision = "0021_company_roles"
down_revision = "0020_company_workspace"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE tenant_members DROP CONSTRAINT tenant_members_role_check;
        ALTER TABLE tenant_members ADD CONSTRAINT tenant_members_role_check
            CHECK(role IN ('admin','manager','recruiter','viewer'));
        -- A sole member is unambiguous. Multi-member businesses require explicit operator selection.
        UPDATE tenant_members SET role='admin'
            WHERE tenant_id IN (SELECT tenant_id FROM tenant_members GROUP BY tenant_id HAVING count(*)=1);
        CREATE FUNCTION company_role(target uuid) RETURNS text
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,public AS $$
            SELECT role FROM public.tenant_members
                WHERE tenant_id=target AND user_id=public.actor_context()
        $$;
        REVOKE ALL ON FUNCTION company_role(uuid) FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION company_role(uuid) TO recruitment_api;
        CREATE OR REPLACE FUNCTION bootstrap_tenant(tenant_name text) RETURNS uuid
        LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
        DECLARE tid uuid:=gen_random_uuid(); actor uuid:=public.actor_context();
        BEGIN
            IF actor IS NULL OR NOT EXISTS(SELECT 1 FROM public.users WHERE id=actor) THEN
                RAISE EXCEPTION 'Authenticated actor required' USING ERRCODE='42501';
            END IF;
            PERFORM pg_advisory_xact_lock(hashtextextended('frontdesk-company-bootstrap',0));
            IF EXISTS(SELECT 1 FROM public.tenants) THEN
                RAISE EXCEPTION 'Company already exists; ask an administrator for access' USING ERRCODE='42501';
            END IF;
            INSERT INTO public.tenants VALUES(tid,now(),tenant_name,'Asia/Kolkata');
            INSERT INTO public.tenant_members VALUES(gen_random_uuid(),now(),tid,actor,'admin');
            INSERT INTO public.tenant_retention_settings VALUES(gen_random_uuid(),now(),tid,7,30);
            RETURN tid;
        END $$;
        CREATE OR REPLACE FUNCTION add_tenant_member(target uuid, member_id uuid) RETURNS void
        LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
        BEGIN
            IF target IS DISTINCT FROM public.tenant_context() OR public.company_role(target) IS DISTINCT FROM 'admin' THEN
                RAISE EXCEPTION 'Administrator required' USING ERRCODE='42501';
            END IF;
            INSERT INTO public.tenant_members VALUES(gen_random_uuid(),now(),target,member_id,'recruiter')
                ON CONFLICT(tenant_id,user_id) DO NOTHING;
        END $$;
        CREATE OR REPLACE FUNCTION remove_tenant_member(target uuid, member_id uuid) RETURNS boolean
        LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
        BEGIN
            PERFORM pg_advisory_xact_lock(hashtextextended('members:'||target::text,0));
            IF target IS DISTINCT FROM public.tenant_context() OR public.company_role(target) IS DISTINCT FROM 'admin' THEN
                RAISE EXCEPTION 'Administrator required' USING ERRCODE='42501';
            END IF;
            IF EXISTS(SELECT 1 FROM public.tenant_members WHERE tenant_id=target AND user_id=member_id AND role='admin')
               AND (SELECT count(*) FROM public.tenant_members WHERE tenant_id=target AND role='admin')<=1 THEN
                RETURN false;
            END IF;
            DELETE FROM public.tenant_members WHERE tenant_id=target AND user_id=member_id;
            RETURN true;
        END $$;
        CREATE FUNCTION set_company_role(target uuid, member_id uuid, new_role text) RETURNS boolean
        LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
        BEGIN
            PERFORM pg_advisory_xact_lock(hashtextextended('members:'||target::text,0));
            IF target IS DISTINCT FROM public.tenant_context() OR public.company_role(target) IS DISTINCT FROM 'admin' THEN
                RAISE EXCEPTION 'Administrator required' USING ERRCODE='42501';
            END IF;
            IF new_role NOT IN ('admin','manager','recruiter','viewer') THEN
                RAISE EXCEPTION 'Invalid role' USING ERRCODE='22023';
            END IF;
            IF new_role<>'admin' AND EXISTS(SELECT 1 FROM public.tenant_members WHERE tenant_id=target AND user_id=member_id AND role='admin')
               AND (SELECT count(*) FROM public.tenant_members WHERE tenant_id=target AND role='admin')<=1 THEN
                RETURN false;
            END IF;
            UPDATE public.tenant_members SET role=new_role WHERE tenant_id=target AND user_id=member_id;
            RETURN FOUND;
        END $$;
        REVOKE ALL ON FUNCTION set_company_role(uuid,uuid,text) FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION set_company_role(uuid,uuid,text) TO recruitment_api;
    """)
    # Apply independently of permissive tenant policies; SELECT remains available to viewers.
    op.execute("""
        DO $$ DECLARE item record;
        BEGIN
            FOR item IN SELECT c.table_name FROM information_schema.columns c
                JOIN pg_tables t ON t.tablename=c.table_name AND t.schemaname='public'
                WHERE c.table_schema='public' AND c.column_name='tenant_id' AND t.rowsecurity
            LOOP
                EXECUTE format('CREATE POLICY company_write_insert ON %I AS RESTRICTIVE FOR INSERT TO recruitment_api WITH CHECK (company_role(tenant_id) IN (''admin'',''manager'',''recruiter''))',item.table_name);
                EXECUTE format('CREATE POLICY company_write_update ON %I AS RESTRICTIVE FOR UPDATE TO recruitment_api USING (company_role(tenant_id) IN (''admin'',''manager'',''recruiter'')) WITH CHECK (company_role(tenant_id) IN (''admin'',''manager'',''recruiter''))',item.table_name);
                EXECUTE format('CREATE POLICY company_write_delete ON %I AS RESTRICTIVE FOR DELETE TO recruitment_api USING (company_role(tenant_id) IN (''admin'',''manager'',''recruiter''))',item.table_name);
            END LOOP;
        END $$;
    """)


def downgrade() -> None:
    raise RuntimeError("Restore the pre-upgrade backup to preserve role assignments.")

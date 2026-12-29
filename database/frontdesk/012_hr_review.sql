CREATE TABLE IF NOT EXISTS frontdesk.phone_reviews (
    tenant_id uuid NOT NULL,
    candidate_id uuid NOT NULL,
    phone text NOT NULL CHECK (phone ~ '^\+91[0-9]{10}$'),
    status text NOT NULL CHECK (status IN ('pending','allowed','rejected','confirming')),
    reviewed_by uuid,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id,candidate_id,phone),
    FOREIGN KEY (tenant_id,candidate_id) REFERENCES frontdesk.candidates(tenant_id,id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS phone_review_group ON frontdesk.phone_reviews(tenant_id,phone);
CREATE TABLE IF NOT EXISTS frontdesk.hr_alerts (
    tenant_id uuid NOT NULL REFERENCES frontdesk.tenants(id),
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    label text NOT NULL,
    application_id uuid,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS hr_alerts_recent ON frontdesk.hr_alerts(tenant_id,created_at DESC);
GRANT SELECT, INSERT, UPDATE, DELETE ON frontdesk.phone_reviews TO frontdesk_recruitment;
GRANT SELECT, INSERT ON frontdesk.hr_alerts TO frontdesk_recruitment;
ALTER TABLE frontdesk.candidates ADD COLUMN IF NOT EXISTS pending_phone text;
ALTER TABLE frontdesk.call_attempts ADD COLUMN IF NOT EXISTS phone_hold boolean NOT NULL DEFAULT false;
ALTER TABLE frontdesk.phone_reviews ADD COLUMN IF NOT EXISTS reviewed_by uuid;
CREATE OR REPLACE FUNCTION frontdesk.alert_hr_on_mail() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE app uuid;
BEGIN
 IF NEW.direction='outbound' AND NEW.delivery_status<>'failed' THEN RETURN NEW; END IF;
 IF TG_OP='UPDATE' AND OLD.delivery_status=NEW.delivery_status THEN RETURN NEW; END IF;
 SELECT id INTO app FROM frontdesk.applications WHERE tenant_id=NEW.tenant_id AND id::text=NEW.template_data->>'application_id';
 IF app IS NULL THEN
    SELECT application_id INTO app FROM frontdesk.screenings WHERE tenant_id=NEW.tenant_id AND email_thread_id=NEW.thread_id LIMIT 1;
 END IF;
 IF app IS NOT NULL THEN
 INSERT INTO frontdesk.hr_alerts(tenant_id,label,application_id)
 VALUES(NEW.tenant_id,CASE WHEN NEW.direction='inbound' THEN 'Candidate replied' ELSE 'Email delivery failed' END,app);
 END IF;
 RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER hr_mail AFTER INSERT OR UPDATE OF delivery_status ON frontdesk.email_messages
 FOR EACH ROW EXECUTE FUNCTION frontdesk.alert_hr_on_mail();

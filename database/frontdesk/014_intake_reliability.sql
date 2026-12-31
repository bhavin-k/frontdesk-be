-- Removing a member who connected a mailbox raises an HR alert from the auth service.
GRANT SELECT (tenant_id, connected_by_member_id, status) ON frontdesk.mailbox_connections
    TO recruitment_auth;
GRANT INSERT ON frontdesk.hr_alerts TO recruitment_auth;

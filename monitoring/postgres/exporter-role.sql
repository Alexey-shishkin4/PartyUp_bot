DO $role$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'alttab_monitoring_exporter') THEN
        CREATE ROLE alttab_monitoring_exporter;
    END IF;
END
$role$;

ALTER ROLE alttab_monitoring_exporter
    LOGIN INHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
GRANT pg_monitor TO alttab_monitoring_exporter;
SELECT format('GRANT CONNECT ON DATABASE %I TO alttab_monitoring_exporter', current_database())
\gexec

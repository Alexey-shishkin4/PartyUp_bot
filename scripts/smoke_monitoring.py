"""Run the real monitoring stack in a disposable Compose project with a mock backend."""

import argparse
import json
import os
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path
from time import monotonic, sleep, time
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
DASHBOARDS = {
    "Application Overview", "Admission Control & Runtime", "External Providers",
    "PostgreSQL", "Health & Workers", "Infrastructure",
}
BACKEND_ALERT = "Backend scrape unavailable"
DATABASE_ALERT = "PostgreSQL unavailable"
DATASOURCE_ALERT = "Prometheus datasource unavailable"
NODE_ALERT = "Node Exporter scrape unavailable"


def wait_for(description, check, timeout=90):
    deadline = monotonic() + timeout
    last_error = None
    while monotonic() < deadline:
        try:
            if check():
                print(description, flush=True)
                return
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            last_error = error
        sleep(2)
    raise RuntimeError(f"Timed out: {description}") from last_error


class MonitoringSmoke:
    def __init__(self, directory, linux):
        self.linux = linux
        self.project = f"alttab-monitoring-smoke-{secrets.token_hex(4)}"
        self.admin_password = secrets.token_hex(32)
        self.exporter_password = secrets.token_hex(32)
        env_file = directory / "compose.env"
        env_file.touch()
        self.config_environment = directory / "compose.config.yaml"
        self.config_environment.write_text("services:\n  partyup:\n    env_file: !reset []\n", encoding="ascii")
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("COMPOSE_")}
        self.env.update(
            POSTGRES_DB="alttab_smoke", POSTGRES_USER="alttab_smoke", POSTGRES_PASSWORD=secrets.token_hex(32),
            MINIAPP_PORT="18766", METRICS_PORT="19464",
            ALTTAB_SMOKE_BACKEND=(ROOT / "monitoring/smoke/mock_backend.py").read_text(encoding="utf-8"),
        )
        self.base = ["docker", "compose", "--env-file", str(env_file), "-p", self.project, "-f", "compose.yaml"]
        self.monitoring = [*self.base, "-f", "compose.monitoring.yaml", "--profile", "monitoring"]
        self.native = [*self.monitoring, "-f", "compose.monitoring.linux.yaml"]
        self.fixture = [*(self.native if linux else self.monitoring), "-f", "monitoring/smoke/compose.yaml"]

    def run(self, *command, quiet=False, input_data=None):
        return subprocess.run(
            command, cwd=ROOT, env=self.env, input=input_data, encoding="utf-8",
            stdout=subprocess.PIPE if quiet else None, check=True, timeout=300,
        ).stdout

    def compose(self, *args, **kwargs):
        return self.run(*self.fixture, *args, **kwargs)

    def config(self):
        # Validate the production models using the same isolation from the local .env as the fixture.
        isolated = ["-f", str(self.config_environment)]
        for command in (self.base, self.monitoring, self.native):
            self.run(*command, *isolated, "config", "--quiet")
        self.compose("config", "--quiet")
        base = json.loads(self.run(*self.base, *isolated, "config", "--format", "json", quiet=True))
        assert set(base["services"]) == {"db", "partyup"}
        deployment = json.loads(self.run(
            *self.monitoring, *isolated, "config", "--format", "json", quiet=True,
        ))
        services = deployment["services"]
        for service in ("db", "prometheus", "postgres-exporter"):
            assert not services[service].get("ports"), service
        assert {secret["source"] for secret in services["grafana"]["secrets"]} == {
            "grafana_admin_password", "grafana_secret_key", "telegram_bot_token", "telegram_chat_id",
        }
        assert [secret["source"] for secret in services["postgres-exporter"]["secrets"]] == [
            "postgres_exporter_password",
        ]
        for service, target in (("partyup", 18766), ("grafana", 3000)):
            port, = services[service]["ports"]
            assert (port["host_ip"], port["target"], port["published"]) == ("127.0.0.1", target, str(target))
        print("Validated base, monitoring, native Linux and smoke Compose models", flush=True)

    def setup_database(self):
        self.compose("up", "-d", "--wait", "--wait-timeout", "90", "db")
        psql = 'exec psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
        self.compose(
            "exec", "-T", "db", "sh", "-c", psql,
            input_data=(ROOT / "monitoring/postgres/exporter-role.sql").read_text(encoding="utf-8"),
        )
        self.compose(
            "exec", "-T", "db", "sh", "-c", psql + ' -c "\\password alttab_monitoring_exporter"',
            input_data=f"{self.exporter_password}\n{self.exporter_password}\n",
        )

    def setup_secrets(self):
        # Feed disposable secrets directly to volumes, without a host file-sharing prompt on Docker Desktop.
        self.compose("run", "--rm", "--no-deps", "-T", "smoke-secrets", input_data=json.dumps({
            "grafana": {
                "grafana_admin_password": self.admin_password,
                "grafana_secret_key": secrets.token_hex(32),
                "telegram_bot_token": "",
                "telegram_chat_id": "",
            },
            "postgres": {"postgres_exporter_password": self.exporter_password},
        }))

    def verify_networks(self):
        bindings = {}
        networks = {}
        services = ["db", "partyup", "prometheus", "grafana", "postgres-exporter"]
        if self.linux:
            services.append("node-exporter")
        for service in services:
            container = self.compose("ps", "-q", service, quiet=True).strip()
            details, = json.loads(self.run("docker", "inspect", container, quiet=True))
            bindings[service] = details["HostConfig"]["PortBindings"] or {}
            networks[service] = set(details["NetworkSettings"]["Networks"])
        unpublished = {"db", "prometheus", "postgres-exporter", "node-exporter"}
        assert all(not bindings.get(service) for service in unpublished)
        for service, target in (("partyup", 18766), ("grafana", 3000)):
            assert set(bindings[service]) == {f"{target}/tcp"}
            binding, = bindings[service][f"{target}/tcp"]
            assert binding["HostIp"] == "127.0.0.1"
        self.compose("exec", "-T", "partyup", "python", "-c", """
from http.client import HTTPConnection

for path, status in (('/miniapp/demo', 200), ('/metrics', 404), ('/health/ready', 404)):
    connection = HTTPConnection('127.0.0.1', 18766, timeout=5)
    try:
        connection.request('GET', path)
        assert connection.getresponse().status == status, path
    finally:
        connection.close()
""")
        assert not networks["db"] & networks["grafana"]
        assert not networks["db"] & networks["prometheus"]
        private = ["monitoring", "monitoring-db"]
        if self.linux:
            private.append("monitoring-node")
        for name in private:
            assert self.run(
                "docker", "network", "inspect", "--format", "{{.Internal}}", f"{self.project}_{name}", quiet=True,
            ).strip() == "true"
        print("Verified Docker network isolation and loopback-only ports", flush=True)

    def prometheus(self, path):
        return json.loads(self.compose(
            "exec", "-T", "prometheus", "wget", "-qO-", f"http://127.0.0.1:9090{path}", quiet=True,
        ))["data"]

    def query(self, expression, **parameters):
        return self.prometheus("/api/v1/query?" + urlencode({"query": expression, **parameters}))["result"]

    def value(self, expression):
        result = self.query(expression)
        return float(result[0]["value"][1]) if result else None

    def grafana(self, path, payload=None):
        request = (
            'auth=$(printf "admin:%s" "$(cat /run/secrets/grafana_admin_password)" | base64 -w0); '
            'url="http://127.0.0.1:3000$1"; shift; '
            'exec wget -qO- --header "Authorization: Basic $auth" --header "Content-Type: application/json" "$@" "$url"'
        )
        options = ["--post-data", json.dumps(payload)] if payload is not None else []
        return json.loads(self.compose("exec", "-T", "grafana", "sh", "-c", request, "sh", path, *options, quiet=True))

    def alert_states(self):
        groups = self.grafana("/api/prometheus/grafana/api/v1/rules")["data"]["groups"]
        return {rule["name"]: rule["state"] for group in groups for rule in group["rules"]}

    def verify_scrapes(self):
        expected = {"alttab", "postgres", "prometheus"}
        if self.linux:
            expected.add("node")

        def healthy_targets():
            targets = self.prometheus("/api/v1/targets")["activeTargets"]
            return {target["labels"]["job"]: target["health"] for target in targets} == dict.fromkeys(expected, "up")

        wait_for("All expected Prometheus targets and pg_up are up", lambda: (
            healthy_targets() and self.value('pg_up{job="postgres"}') == 1
        ))
        assert self.query('pg_locks_count{job="postgres",datname="alttab_smoke",mode="accesssharelock"}')
        wait_for("Recording rules return live samples", lambda: (
            (self.value("alttab:http_rps:rate5m") or 0) > 0
            and self.value("alttab:pool_saturation:ratio") == 0.2
        ))

    def verify_provisioning(self):
        assert self.grafana("/api/datasources/uid/alttab-prometheus")["url"] == "http://prometheus:9090"
        dashboards = self.grafana("/api/search?type=dash-db")
        assert {item["title"] for item in dashboards} == DASHBOARDS
        provisioned = [self.grafana(f'/api/dashboards/uid/{item["uid"]}') for item in dashboards]
        assert all(item["meta"]["provisioned"] for item in provisioned)
        postgres = next(item["dashboard"] for item in provisioned if item["dashboard"]["title"] == "PostgreSQL")
        locks = next(panel for panel in postgres["panels"] if panel["title"] == "PostgreSQL locks by mode")
        assert self.query(locks["targets"][0]["expr"])
        alerts = self.grafana("/api/v1/provisioning/alert-rules")
        assert len(alerts) == 14
        assert self.grafana("/api/v1/provisioning/policies")["receiver"] == "AltTab muted"
        for alert in alerts:
            if alert["uid"] == "alttab-prometheus-down":
                assert alert["execErrState"] == alert["noDataState"] == "Alerting"
            else:
                assert alert["execErrState"] == "KeepLast"
        wait_for("Six dashboards and 14 Grafana rules are provisioned and inactive", lambda: (
            len(states := self.alert_states()) == 14 and all(state == "inactive" for state in states.values())
        ))

    def verify_recovery(self):
        failures = {"partyup": BACKEND_ALERT, "db": DATABASE_ALERT}
        if self.linux:
            failures["node-exporter"] = NODE_ALERT
        self.compose("stop", "--timeout", "5", *failures)
        wait_for("Prometheus observes failed backend, database and enabled host exporter", lambda: (
            self.value('up{job="alttab"}') == 0 and self.value('pg_up{job="postgres"}') == 0
            and self.value('up{job="node"}') == (0 if self.linux else None)
        ))
        wait_for("Grafana fires only the expected component alerts", lambda: (
            {name for name, state in self.alert_states().items() if state == "firing"} == set(failures.values())
        ), timeout=195)
        self.compose("start", *failures)
        self.verify_scrapes()
        wait_for("Component alerts resolve after recovery", lambda: all(
            state == "inactive" for state in self.alert_states().values()
        ))

        snapshot_at = time()
        historical_sample = self.query('up{job="alttab"}', time=snapshot_at)
        assert historical_sample
        self.compose("stop", "--timeout", "5", "prometheus")
        wait_for("Only the datasource alert fires while Prometheus is stopped", lambda: (
            {name for name, state in self.alert_states().items() if state == "firing"} == {DATASOURCE_ALERT}
        ), timeout=150)
        self.compose("start", "prometheus")
        self.verify_scrapes()
        wait_for("Datasource alert resolves once Prometheus is back", lambda: (
            self.alert_states().get(DATASOURCE_ALERT) == "inactive"
        ))
        assert self.query('up{job="alttab"}', time=snapshot_at) == historical_sample

        self.grafana("/api/folders", {"uid": "smoke-persistence", "title": "Smoke persistence"})
        self.compose("restart", "--timeout", "5", "grafana")
        wait_for("Prometheus history and Grafana data survived restart", lambda: (
            self.grafana("/api/folders/smoke-persistence")["title"] == "Smoke persistence"
        ))
        self.verify_provisioning()

    def verify(self):
        self.config()
        self.setup_secrets()
        self.setup_database()
        self.compose("up", "-d", "--wait", "--wait-timeout", "120")
        self.verify_networks()
        for args in (
            ("check", "config", "/etc/prometheus/prometheus.yml"),
            ("check", "rules", "/etc/prometheus/rules/alttab.yml"),
            ("test", "rules", "/etc/prometheus/tests/alttab.test.yml"),
        ):
            self.compose("exec", "-T", "prometheus", "promtool", *args)
        self.verify_scrapes()
        self.verify_provisioning()
        self.verify_recovery()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--linux", action="store_true", help="Include the Node Exporter on a native Linux Docker host")
    args = parser.parse_args()
    if args.linux and sys.platform != "linux":
        parser.error("--linux requires a native Linux host")
    with tempfile.TemporaryDirectory(prefix="alttab-monitoring-") as temporary:
        smoke = MonitoringSmoke(Path(temporary), args.linux)
        try:
            smoke.verify()
        finally:
            smoke.compose("down", "--volumes", "--remove-orphans", "--timeout", "5")


if __name__ == "__main__":
    main()

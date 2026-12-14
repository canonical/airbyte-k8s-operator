# Copyright 2024 Canonical Ltd.
# See LICENSE file for licensing details.
#
# Learn more about testing at: https://juju.is/docs/sdk/testing


"""Charm unit tests."""

# pylint:disable=protected-access,too-many-public-methods

import base64
import dataclasses
import json
import logging
import os
from unittest import TestCase
from unittest.mock import MagicMock, patch

from kubernetes.client.exceptions import ApiException
from ops import testing
from ops.model import ActiveStatus, BlockedStatus, MaintenanceStatus, WaitingStatus
from ops.pebble import CheckLevel, CheckStartup, CheckStatus, Layer, ServiceStatus

from charm import BOOTLOADER_WAITING_MESSAGE, AirbyteK8SOperatorCharm
from charm_helpers import add_to_no_proxy
from relations.minio import MinioRelation
from src.literals import (
    BASE_ENV,
    CONTAINER_HEALTH_CHECK_MAP,
    INTERNAL_API_PORT,
    SERVER_PORT_MAP,
)
from src.structured_config import StorageType

logging.basicConfig(level=logging.DEBUG)

mock_incomplete_pebble_plan = {"services": {"airbyte": {"override": "replace"}}}

MODEL_NAME = "airbyte-model"
APP_NAME = "airbyte-k8s"

# The charm derives db/minio/s3 state live from their relations on each
# reconcile (no persisted state), so a "ready" charm is reproduced by providing
# those relations with data rather than by pre-populating a peer databag.

# Raw object-storage data as returned by the minio interface, before the charm
# derives the service endpoint from it.
MINIO_RAW = {
    "access-key": "access",
    "secret-key": "secret",
    "service": "service",
    "port": "9000",
    "namespace": "namespace",
    "secure": False,
}


class TestCharm(TestCase):
    """Unit tests.

    Attrs:
        maxDiff: Specifies max difference shown by failed tests.
    """

    maxDiff = None

    def setUp(self):
        """Set up for the unit tests."""
        patcher1 = patch("kubernetes.config.load_incluster_config")
        patcher2 = patch("kubernetes.client.CoreV1Api")
        self.mock_incluster_config = patcher1.start()
        self.mock_k8s_api = patcher2.start()
        self.addCleanup(patcher1.stop)
        self.addCleanup(patcher2.stop)
        self.mock_core_v1_instance = MagicMock()
        self.mock_k8s_api.return_value = self.mock_core_v1_instance

        fake_secret = MagicMock()
        fake_secret.data = {
            "dataplane-client-id": base64.b64encode(b"sample-client-id"),
            "dataplane-client-secret": base64.b64encode(b"sample-client-secret"),
            "jwt-signature-secret": base64.b64encode(b"sample-jwt-signature-secret"),
        }
        self.mock_core_v1_instance.read_namespaced_secret.return_value = fake_secret

        # The S3/MinIO client only performs bucket operations during reconcile;
        # stubbed out so no object storage is contacted.
        for target in (
            "s3_helpers.S3Client.create_bucket_if_not_exists",
            "s3_helpers.S3Client.set_bucket_lifecycle_policy",
        ):
            stub = patch(target, return_value=None)
            stub.start()
            self.addCleanup(stub.stop)

        # The minio relation reads object-storage data via the serialized-data
        # interface, which is impractical to populate in scenario; stub the
        # extraction so that, whenever the object-storage relation is present,
        # the charm derives MINIO_RAW from it.
        for target, value in (
            ("relations.minio.MinioRelation._get_interfaces", None),
            ("relations.minio.MinioRelation._get_object_storage_data", dict(MINIO_RAW)),
        ):
            stub = patch(target, return_value=value)
            stub.start()
            self.addCleanup(stub.stop)

        self.ctx = testing.Context(AirbyteK8SOperatorCharm)

    def test_initial_plan(self):
        """The pebble plan is empty before the charm is ready."""
        state = make_state(peer=False)
        out = self.ctx.run(self.ctx.on.update_status(), state)
        for container_name in CONTAINER_HEALTH_CHECK_MAP:
            self.assertEqual(out.get_container(container_name).plan.to_dict(), {})

    def test_blocked_by_peer_relation_not_ready(self):
        """The charm is blocked without a peer relation."""
        state = make_state(peer=False)
        out = self.ctx.run(self.ctx.on.pebble_ready(get_container(state, "airbyte-server")), state)
        self.assertEqual(out.unit_status, BlockedStatus("peer relation not ready"))

    def test_blocked_by_db(self):
        """The charm is blocked without a db:pgsql relation with a ready master."""
        state = make_state()
        out = self.ctx.run(self.ctx.on.pebble_ready(get_container(state, "airbyte-server")), state)
        self.assertEqual(out.unit_status, BlockedStatus("database relation not ready"))

    def test_db_requests_no_extra_user_roles(self):
        """The db relation requests only the database, no extra-user-roles.

        The relation user owns airbyte-k8s_db, which suffices for the bootloader
        migrations, and this avoids the "admin" role rename on postgresql-k8s 16.
        """
        db_rel = testing.Relation("db")
        state = add_relations(make_state(), db_rel)
        out = self.ctx.run(self.ctx.on.relation_joined(db_rel), state)
        local_data = out.get_relation(db_rel.id).local_app_data
        self.assertEqual(local_data.get("database"), "airbyte-k8s_db")
        self.assertNotIn("extra-user-roles", local_data)

    def test_blocked_by_temporal(self):
        """The charm is blocked without ready Temporal relation data."""
        state = make_state(db=True, temporal=False)
        out = self.ctx.run(self.ctx.on.pebble_ready(get_container(state, "airbyte-server")), state)
        self.assertEqual(out.unit_status, BlockedStatus("temporal relation not ready"))

    def test_blocked_by_incomplete_temporal_data(self):
        """The charm is blocked when the Temporal relation has incomplete data."""
        temporal = testing.Relation("temporal-host-info", remote_app_data={"host": "temporal.internal"})
        state = add_relations(make_state(db=True, temporal=False), temporal)
        out = self.ctx.run(self.ctx.on.pebble_ready(get_container(state, "airbyte-server")), state)
        self.assertEqual(out.unit_status, BlockedStatus("temporal relation not ready"))

    def test_blocked_by_empty_temporal_host(self):
        """The charm is blocked when the Temporal relation provides an empty host."""
        temporal = testing.Relation("temporal-host-info", remote_app_data={"host": "", "port": "7233"})
        state = add_relations(make_state(db=True, temporal=False), temporal)
        out = self.ctx.run(self.ctx.on.pebble_ready(get_container(state, "airbyte-server")), state)
        self.assertEqual(out.unit_status, BlockedStatus("temporal relation not ready"))

    def test_blocked_by_minio(self):
        """The charm is blocked without a minio relation."""
        state = make_state(db=True)
        out = self.ctx.run(self.ctx.on.pebble_ready(get_container(state, "airbyte-server")), state)
        self.assertEqual(out.unit_status, BlockedStatus("minio relation not ready"))

    def test_blocked_by_s3(self):
        """The charm is blocked without an s3 relation."""
        state = make_state(config={"storage-type": "S3"}, db=True)
        out = self.ctx.run(self.ctx.on.pebble_ready(get_container(state, "airbyte-server")), state)
        self.assertEqual(out.unit_status, BlockedStatus("s3 relation not ready"))

    def test_ready_with_minio(self):
        """The pebble plan is correctly generated when the charm is ready."""
        state = make_state(config={"storage-type": "MINIO"}, db=True, minio=True)
        out = self.ctx.run(self.ctx.on.pebble_ready(get_container(state, "airbyte-server")), state)

        for container_name in CONTAINER_HEALTH_CHECK_MAP:
            got_plan = out.get_container(container_name).plan.to_dict()
            self.assertEqual(got_plan, create_plan(container_name, "MINIO"))

        self.assertEqual(out.unit_status, MaintenanceStatus("replanning application"))

    @patch.dict(os.environ, {"JUJU_CHARM_HTTP_PROXY": "http://proxy.example:3128", "JUJU_CHARM_NO_PROXY": "localhost"})
    def test_temporal_host_added_to_no_proxy(self):
        """The Temporal host is added to the no-proxy list when a proxy is configured."""
        env = self._server_env(temporal_relation(host="192.168.103.200"))

        self.assertEqual(env["NO_PROXY"], "localhost,192.168.103.200")
        self.assertIn("192.168.103.200", env["JAVA_TOOL_OPTIONS"])

    @patch.dict(
        os.environ, {"JUJU_CHARM_HTTPS_PROXY": "https://proxy.example:3128", "JUJU_CHARM_NO_PROXY": "localhost"}
    )
    def test_java_options_with_https_proxy_only(self):
        """The JVM gets the proxy and bypass settings when only an https proxy is set."""
        env = self._server_env(temporal_relation(host="192.168.103.200"))

        self.assertIn("-Dhttps.proxyHost=proxy.example", env["JAVA_TOOL_OPTIONS"])
        self.assertIn("-Dhttp.nonProxyHosts=localhost|192.168.103.200", env["JAVA_TOOL_OPTIONS"])
        self.assertNotIn("HTTP_PROXY", env)

    @patch.dict(os.environ, {"JUJU_CHARM_NO_PROXY": "localhost"})
    def test_no_proxy_unchanged_without_proxy(self):
        """The no-proxy list is left alone when no proxy is configured."""
        env = self._server_env(temporal_relation(host="192.168.103.200"))

        self.assertEqual(env["NO_PROXY"], "localhost")

    def _server_env(self, temporal):
        """Run pebble-ready with the given Temporal relation and return the server env.

        Args:
            temporal: The temporal-host-info relation to use.

        Returns:
            The environment of the first service in the airbyte-server plan.
        """
        state = add_relations(
            make_state(config={"storage-type": "MINIO"}, db=True, minio=True, temporal=False), temporal
        )
        out = self.ctx.run(self.ctx.on.pebble_ready(get_container(state, "airbyte-server")), state)
        services = out.get_container("airbyte-server").plan.to_dict()["services"]
        return next(iter(services.values()))["environment"]

    def test_ready_with_s3(self):
        """The pebble plan is correctly generated when the charm is ready."""
        state = make_state(config={"storage-type": "S3"}, db=True, s3=True)
        out = self.ctx.run(self.ctx.on.pebble_ready(get_container(state, "airbyte-server")), state)

        for container_name in CONTAINER_HEALTH_CHECK_MAP:
            got_plan = out.get_container(container_name).plan.to_dict()
            self.assertEqual(got_plan, create_plan(container_name, "S3"))

        self.assertEqual(out.unit_status, MaintenanceStatus("replanning application"))

    def test_update_status_up(self):
        """The charm updates the unit status to active based on UP status."""
        state = make_state(db=True, minio=True)
        mid = self.ctx.run(self.ctx.on.pebble_ready(get_container(state, "airbyte-server")), state)

        mid = with_checks(mid, CheckStatus.UP)
        out = self.ctx.run(self.ctx.on.update_status(), mid)
        self.assertEqual(out.unit_status, ActiveStatus())

    def test_update_status_down(self):
        """The charm updates the unit status to maintenance based on DOWN status."""
        state = make_state(db=True, minio=True)
        mid = self.ctx.run(self.ctx.on.pebble_ready(get_container(state, "airbyte-server")), state)

        mid = with_checks(mid, CheckStatus.DOWN)
        out = self.ctx.run(self.ctx.on.update_status(), mid)
        self.assertEqual(out.unit_status, MaintenanceStatus("Status check: 'airbyte-workload-api-server' DOWN"))

    def test_update_status_waiting_when_bootloader_failed(self):
        """A crash-looping bootloader leaves the unit waiting instead of reporting active."""
        state = make_state(db=True, minio=True)
        mid = self.ctx.run(self.ctx.on.pebble_ready(get_container(state, "airbyte-server")), state)
        mid = with_checks(mid, CheckStatus.UP)

        containers = set()
        for container in mid.containers:
            if container.name == "airbyte-bootloader":
                container = dataclasses.replace(container, service_statuses={"airbyte-bootloader": ServiceStatus.ERROR})
            containers.add(container)
        mid = dataclasses.replace(mid, containers=containers)

        out = self.ctx.run(self.ctx.on.update_status(), mid)
        self.assertEqual(out.unit_status, WaitingStatus(BOOTLOADER_WAITING_MESSAGE))

    def test_incomplete_pebble_plan(self):
        """The charm re-applies the pebble plan if incomplete."""
        state = make_state(db=True, minio=True)
        mid = self.ctx.run(self.ctx.on.pebble_ready(get_container(state, "airbyte-server")), state)

        containers = set()
        for container in mid.containers:
            layers = {**container.layers, "incomplete": Layer(mock_incomplete_pebble_plan)}
            containers.add(dataclasses.replace(container, layers=layers))
        mid = with_checks(dataclasses.replace(mid, containers=containers), CheckStatus.UP)

        out = self.ctx.run(self.ctx.on.update_status(), mid)
        self.assertEqual(out.unit_status, ActiveStatus())
        plan = out.get_container("airbyte-server").plan.to_dict()
        self.assertNotEqual(plan, mock_incomplete_pebble_plan)

    def test_missing_pebble_plan(self):
        """The charm re-applies the pebble plan if missing."""
        state = make_state(db=True, minio=True)
        with patch("charm.AirbyteK8SOperatorCharm._validate_pebble_plan", return_value=False):
            out = self.ctx.run(self.ctx.on.update_status(), state)

        self.assertEqual(out.unit_status, MaintenanceStatus("replanning application"))
        plan = out.get_container("airbyte-server").plan.to_dict()
        self.assertIsNotNone(plan)

    def test_feature_flags_heartbeat_only(self):
        """The charm generates flags file and sets env vars when heartbeat config is set."""
        state = make_state(config={"heartbeat-max-seconds-between-messages": 3600}, db=True, minio=True)
        out = self.ctx.run(self.ctx.on.pebble_ready(get_container(state, "airbyte-server")), state)

        for container_name in CONTAINER_HEALTH_CHECK_MAP:
            container = out.get_container(container_name)
            flags_file = container.get_filesystem(self.ctx) / "flags"
            self.assertTrue(flags_file.exists())

            flags_content = flags_file.read_text()
            self.assertIn("heartbeat-max-seconds-between-messages", flags_content)
            self.assertIn('serve: "3600"', flags_content)

            env = container.plan.to_dict()["services"][container_name]["environment"]
            self.assertEqual(env["FEATURE_FLAG_PATH"], "/flags")
            self.assertEqual(env["FEATURE_FLAG_CLIENT"], "configfile")
            self.assertIn("FEATURE_FLAG_HASH", env)

    def test_feature_flags_destination_timeout(self):
        """The charm generates flags file with destination timeout settings."""
        state = make_state(
            config={"destination-timeout-max-seconds": 86400, "destination-timeout-fail-sync": True},
            db=True,
            minio=True,
        )
        out = self.ctx.run(self.ctx.on.pebble_ready(get_container(state, "airbyte-server")), state)

        flags_content = (out.get_container("airbyte-server").get_filesystem(self.ctx) / "flags").read_text()
        self.assertIn("destination-timeout-enabled", flags_content)
        self.assertIn("serve: true", flags_content)
        self.assertIn("destination-timeout.seconds", flags_content)
        self.assertIn('serve: "86400"', flags_content)
        self.assertIn("destination-timeout.failSync", flags_content)

    def test_feature_flags_all_configs(self):
        """The charm generates flags file with all feature flag configs set."""
        state = make_state(
            config={
                "heartbeat-max-seconds-between-messages": 1800,
                "heartbeat-fail-sync": False,
                "destination-timeout-max-seconds": 43200,
                "destination-timeout-fail-sync": True,
            },
            db=True,
            minio=True,
        )
        out = self.ctx.run(self.ctx.on.pebble_ready(get_container(state, "airbyte-server")), state)

        flags_content = (out.get_container("airbyte-workers").get_filesystem(self.ctx) / "flags").read_text()
        self.assertIn("heartbeat-max-seconds-between-messages", flags_content)
        self.assertIn('serve: "1800"', flags_content)
        self.assertIn("heartbeat.failSync", flags_content)
        self.assertIn("serve: false", flags_content)
        self.assertIn("destination-timeout-enabled", flags_content)
        self.assertIn("destination-timeout.seconds", flags_content)
        self.assertIn('serve: "43200"', flags_content)
        self.assertIn("destination-timeout.failSync", flags_content)

    def test_no_feature_flags_when_unset(self):
        """The charm does not set flag env vars when no flags are configured."""
        state = make_state(db=True, minio=True)
        out = self.ctx.run(self.ctx.on.pebble_ready(get_container(state, "airbyte-server")), state)

        container = out.get_container("airbyte-server")
        self.assertFalse((container.get_filesystem(self.ctx) / "flags").exists())

        env = container.plan.to_dict()["services"]["airbyte-server"]["environment"]
        self.assertNotIn("FEATURE_FLAG_PATH", env)
        self.assertNotIn("FEATURE_FLAG_CLIENT", env)
        self.assertNotIn("FEATURE_FLAG_HASH", env)

    def test_database_relation_changed(self):
        """The db relation event reconciles, deriving the connection live into the plan."""
        db_rel = db_relation()
        state = add_relations(make_state(minio=True), db_rel)
        out = self.ctx.run(self.ctx.on.relation_changed(db_rel), state)

        self.assertEqual(out.unit_status, MaintenanceStatus("replanning application"))
        env = out.get_container("airbyte-server").plan.to_dict()["services"]["airbyte-server"]["environment"]
        self.assertEqual(env["DATABASE_HOST"], "myhost")
        self.assertEqual(env["DATABASE_PASSWORD"], "inner-light")

    def test_database_relation_broken(self):
        """The db relation-broken handler reconciles; with no db data the charm blocks."""
        db_rel = testing.Relation("db")
        state = add_relations(make_state(minio=True), db_rel)
        out = self.ctx.run(self.ctx.on.relation_broken(db_rel), state)

        self.assertEqual(out.unit_status, BlockedStatus("database relation not ready"))

    def test_temporal_relation_changed(self):
        """Temporal relation data is used to configure the Airbyte services."""
        temporal = temporal_relation(host="temporal.internal", port=8233)
        state = add_relations(make_state(db=True, minio=True, temporal=False), temporal)
        out = self.ctx.run(self.ctx.on.relation_changed(temporal), state)

        self.assertEqual(out.unit_status, MaintenanceStatus("replanning application"))
        env = out.get_container("airbyte-server").plan.to_dict()["services"]["airbyte-server"]["environment"]
        self.assertEqual(env["TEMPORAL_HOST"], "temporal.internal:8233")

    def test_temporal_relation_changed_from_valid_to_incomplete(self):
        """Losing Temporal relation data blocks a previously configured charm."""
        temporal = temporal_relation(host="temporal.internal", port=8233)
        state = add_relations(make_state(db=True, minio=True, temporal=False), temporal)
        state = self.ctx.run(self.ctx.on.relation_changed(temporal), state)
        state = with_checks(state, CheckStatus.UP)

        incomplete_temporal = dataclasses.replace(temporal, remote_app_data={"host": "temporal.internal"})
        state = dataclasses.replace(
            state,
            relations={incomplete_temporal if relation.id == temporal.id else relation for relation in state.relations},
        )
        out = self.ctx.run(self.ctx.on.relation_changed(incomplete_temporal), state)

        self.assertEqual(out.unit_status, BlockedStatus("temporal relation not ready"))

    def test_temporal_relation_broken(self):
        """Removing the Temporal relation blocks the charm."""
        temporal = testing.Relation("temporal-host-info")
        state = add_relations(make_state(db=True, minio=True, temporal=False), temporal)
        out = self.ctx.run(self.ctx.on.relation_broken(temporal), state)

        self.assertEqual(out.unit_status, BlockedStatus("temporal relation not ready"))

    def test_object_storage_relation_changed(self):
        """The minio relation event reconciles, deriving object-storage live."""
        obj_relation = testing.Relation("object-storage")
        state = add_relations(make_state(db=True), obj_relation)
        out = self.ctx.run(self.ctx.on.relation_changed(obj_relation), state)

        self.assertEqual(out.unit_status, MaintenanceStatus("replanning application"))
        env = out.get_container("airbyte-server").plan.to_dict()["services"]["airbyte-server"]["environment"]
        self.assertEqual(env["MINIO_ENDPOINT"], "http://service.namespace.svc.cluster.local:9000")

    def test_s3_credentials_changed(self):
        """The s3 relation event reconciles, deriving s3 parameters live."""
        s3_relation = testing.Relation("s3-parameters", remote_app_data=s3_provider_databag())
        state = add_relations(make_state(config={"storage-type": "S3"}, db=True), s3_relation)
        out = self.ctx.run(self.ctx.on.relation_changed(s3_relation), state)

        self.assertEqual(out.unit_status, MaintenanceStatus("replanning application"))
        env = out.get_container("airbyte-server").plan.to_dict()["services"]["airbyte-server"]["environment"]
        self.assertEqual(env["AWS_DEFAULT_REGION"], "region")

    def test_ingress_advertises_port(self):
        """The charm advertises its UI port to a related ingress provider."""
        ingress = testing.Relation("ingress", remote_app_name="traefik")
        state = add_relations(make_state(db=True, minio=True), ingress)
        out = self.ctx.run(self.ctx.on.relation_changed(ingress), state)

        published = json.dumps(dict(out.get_relation(ingress.id).local_app_data))
        self.assertIn(str(INTERNAL_API_PORT), published)

    def test_ingress_url_available(self):
        """The charm reads the workload URL from the ingress relation data."""
        ingress = testing.Relation(
            "ingress",
            remote_app_name="traefik",
            remote_app_data={"ingress": json.dumps({"url": "http://airbyte.example.com/"})},
        )
        state = add_relations(make_state(db=True, minio=True), ingress)
        with self.ctx(self.ctx.on.relation_changed(ingress), state) as manager:
            manager.run()
            self.assertEqual(manager.charm.ingress.url, "http://airbyte.example.com/")

    def test_ingress_revoked(self):
        """The charm handles the ingress relation being removed without error."""
        ingress = testing.Relation(
            "ingress",
            remote_app_name="traefik",
            remote_app_data={"ingress": json.dumps({"url": "http://airbyte.example.com/"})},
        )
        state = add_relations(make_state(db=True, minio=True), ingress)
        out = self.ctx.run(self.ctx.on.relation_broken(ingress), state)
        self.assertNotIsInstance(out.unit_status, BlockedStatus)

    def test_no_ingress_relation_does_not_error(self):
        """Without an ingress relation the charm reconciles with no ingress URL and no error."""
        state = make_state(db=True, minio=True)
        with self.ctx(self.ctx.on.pebble_ready(get_container(state, "airbyte-server")), state) as manager:
            manager.run()
            self.assertIsNone(manager.charm.ingress.url)

    def test_vault_token_from_secret(self):
        """A Vault token provided via a Juju secret is resolved into the plan env."""
        secret = testing.Secret({"vault-auth-token": "hvs.example"})  # nosec
        state = make_state(db=True, minio=True, config={"vault-token-secret-id": secret.id})
        state = dataclasses.replace(state, secrets={secret})
        out = self.ctx.run(self.ctx.on.pebble_ready(get_container(state, "airbyte-server")), state)

        env = out.get_container("airbyte-server").plan.to_dict()["services"]["airbyte-server"]["environment"]
        self.assertEqual(env["VAULT_AUTH_TOKEN"], "hvs.example")

    def test_aws_credentials_from_secret(self):
        """AWS credentials provided via a Juju secret are resolved into the plan env."""
        secret = testing.Secret({"aws-access-key": "AKIAEXAMPLE", "aws-secret-access-key": "s3cr3t"})
        state = make_state(db=True, minio=True, config={"aws-credentials-secret-id": secret.id})
        state = dataclasses.replace(state, secrets={secret})
        out = self.ctx.run(self.ctx.on.pebble_ready(get_container(state, "airbyte-server")), state)

        env = out.get_container("airbyte-server").plan.to_dict()["services"]["airbyte-server"]["environment"]
        self.assertEqual(env["AWS_ACCESS_KEY"], "AKIAEXAMPLE")

    def test_gcp_credentials_from_secret(self):
        """GCP credentials provided via a Juju secret are resolved into the plan env."""
        secret = testing.Secret({"secret-store-gcp-credentials": '{"type": "service_account"}'})
        state = make_state(db=True, minio=True, config={"gcp-credentials-secret-id": secret.id})
        state = dataclasses.replace(state, secrets={secret})
        out = self.ctx.run(self.ctx.on.pebble_ready(get_container(state, "airbyte-server")), state)

        env = out.get_container("airbyte-server").plan.to_dict()["services"]["airbyte-server"]["environment"]
        self.assertEqual(env["SECRET_STORE_GCP_CREDENTIALS"], '{"type": "service_account"}')

    def test_credentials_secret_missing_key_blocks(self):
        """A credential secret missing a required key blocks the charm."""
        secret = testing.Secret({"aws-access-key": "AKIAEXAMPLE"})  # missing aws-secret-access-key
        state = make_state(db=True, minio=True, config={"aws-credentials-secret-id": secret.id})
        state = dataclasses.replace(state, secrets={secret})
        out = self.ctx.run(self.ctx.on.pebble_ready(get_container(state, "airbyte-server")), state)

        self.assertIsInstance(out.unit_status, BlockedStatus)
        self.assertIn("missing keys", out.unit_status.message)

    def test_auth_env_from_auth_secret(self):
        """Dataplane creds and the JWT signature secret reach the plan env from the K8s secret."""
        state = make_state(db=True, minio=True)
        out = self.ctx.run(self.ctx.on.pebble_ready(get_container(state, "airbyte-server")), state)

        env = out.get_container("airbyte-server").plan.to_dict()["services"]["airbyte-server"]["environment"]
        self.assertEqual(env["DATAPLANE_CLIENT_ID"], "sample-client-id")
        self.assertEqual(env["DATAPLANE_CLIENT_SECRET"], "sample-client-secret")
        self.assertEqual(env["AB_JWT_SIGNATURE_SECRET"], "sample-jwt-signature-secret")

    def test_auth_secret_missing_leaves_runtime_unconfigured(self):
        """Runtime containers wait (unconfigured) until the auth secret exists.

        Guards the startup race: a runtime container must not get a plan missing
        DATAPLANE_CLIENT_ID; it should wait so update-status reconfigures it once
        the bootloader creates the secret.
        """
        self.mock_core_v1_instance.read_namespaced_secret.side_effect = ApiException(status=404)
        state = make_state(db=True, minio=True)
        out = self.ctx.run(self.ctx.on.pebble_ready(get_container(state, "airbyte-server")), state)

        self.assertIsInstance(out.unit_status, WaitingStatus)
        plan = out.get_container("airbyte-server").plan.to_dict()
        self.assertNotIn("airbyte-server", plan.get("services", {}))


class TestMinioRelationLogging(TestCase):
    """Separate from TestCharm, whose setUp stubs the method under test."""

    def test_object_storage_credentials_not_logged(self):
        """Unpacking object-storage relation data never writes the credentials to the logs."""
        interface = MagicMock()
        interface.get_data.return_value = {("relation", "minio"): dict(MINIO_RAW)}
        relation = MinioRelation.__new__(MinioRelation)

        with self.assertNoLogs(level=logging.DEBUG):
            data = relation._get_object_storage_data({"object-storage": interface})

        self.assertEqual(data, MINIO_RAW)


def _up_check(status):
    """Build the "up" CheckInfo mirroring the charm's pebble check definition.

    The charm's layer defines the check without a level, startup or threshold, so
    those must be left unset here to keep the scenario consistent with the plan.

    Args:
        status: the ops.pebble.CheckStatus to report for the check.

    Returns:
        A testing.CheckInfo for the "up" check.
    """
    return testing.CheckInfo(
        "up",
        level=CheckLevel.UNSET,
        startup=CheckStartup.UNSET,
        threshold=None,
        status=status,
    )


def make_containers(check_status=None):
    """Build the set of charm containers.

    Args:
        check_status: optional ops.pebble.CheckStatus to attach as the "up" check
            for containers that define a health check.

    Returns:
        A set of testing.Container objects, all set to allow connection.
    """
    containers = set()
    for container_name, settings in CONTAINER_HEALTH_CHECK_MAP.items():
        check_infos = frozenset()
        if check_status is not None and settings:
            check_infos = frozenset({_up_check(check_status)})
        containers.add(testing.Container(container_name, can_connect=True, check_infos=check_infos))
    return containers


def db_relation():
    """Build a db relation carrying the postgresql provider data.

    Returns:
        A testing.Relation for the db endpoint with remote app data.
    """
    return testing.Relation(
        "db",
        remote_app_data={
            "username": "jean-luc@db",
            "password": "inner-light",  # nosec
            "endpoints": "myhost:5432,anotherhost:2345",
            "database": "airbyte-k8s_db",
        },
    )


def temporal_relation(host="temporal-k8s", port=7233):
    """Build a temporal-host-info relation carrying server connection data.

    Args:
        host: Temporal server host.
        port: Temporal frontend gRPC port.

    Returns:
        A testing.Relation for the temporal-host-info endpoint.
    """
    return testing.Relation("temporal-host-info", remote_app_data={"host": host, "port": str(port)})


def make_state(*, config=None, leader=True, peer=True, db=False, temporal=True, minio=False, s3=False, containers=None):
    """Build a scenario State for the charm.

    The charm derives its state live from relations, so readiness is reproduced
    by adding the relevant relations (with data) rather than a peer databag.

    Args:
        config: optional charm config overrides.
        leader: whether the unit is the leader.
        peer: whether the airbyte-peer relation is present.
        db: whether to add a ready db relation.
        temporal: whether to add a ready temporal-host-info relation.
        minio: whether to add an object-storage (minio) relation.
        s3: whether to add a ready s3-parameters relation.
        containers: optional explicit set of containers to use.

    Returns:
        A testing.State object.
    """
    relations = []
    if peer:
        relations.append(testing.PeerRelation("airbyte-peer"))
    if db:
        relations.append(db_relation())
    if temporal:
        relations.append(temporal_relation())
    if minio:
        relations.append(testing.Relation("object-storage"))
    if s3:
        relations.append(testing.Relation("s3-parameters", remote_app_data=s3_provider_databag()))

    return testing.State(
        leader=leader,
        config=config or {},
        model=testing.Model(name=MODEL_NAME),
        relations=relations,
        containers=containers if containers is not None else make_containers(),
    )


def add_relations(state, *relations):
    """Return a copy of the state with extra relations added.

    Args:
        state: the testing.State to copy.
        relations: relations to add to the state.

    Returns:
        A new testing.State including the given relations.
    """
    return dataclasses.replace(state, relations=set(state.relations) | set(relations))


def s3_provider_databag():
    """Create and return mock s3 credentials.

    Returns:
        S3 parameters.
    """
    return {
        "access-key": "access",
        "secret-key": "secret",
        "bucket": "bucket_name",
        "endpoint": "http://endpoint",
        "path": "path",
        "region": "region",
        "s3-uri-style": "path",
    }


def get_container(state, name):
    """Return the container with the given name from a state.

    Args:
        state: the testing.State to look in.
        name: the container name.

    Returns:
        The matching testing.Container.
    """
    return next(container for container in state.containers if container.name == name)


def with_checks(state, status):
    """Return a copy of the state with the "up" check set on health-checked containers.

    Args:
        state: the testing.State to copy.
        status: the ops.pebble.CheckStatus to apply.

    Returns:
        A new testing.State with updated container check info.
    """
    containers = set()
    for container in state.containers:
        if CONTAINER_HEALTH_CHECK_MAP[container.name]:
            container = dataclasses.replace(container, check_infos=frozenset({_up_check(status)}))
        containers.add(container)
    return dataclasses.replace(state, containers=containers)


def create_plan(container_name, storage_type):
    """Create container pebble plan.

    Args:
        container_name: Name of Airbyte container.
        storage_type: Type of storage in charm config.

    Returns:
        Container pebble plan.
    """
    want_plan = {
        "services": {
            container_name: {
                "summary": container_name,
                "command": f"/bin/bash {container_name}/airbyte-app/bin/{container_name}",
                "startup": "enabled",
                "override": "replace",
                "environment": {
                    **BASE_ENV,
                    "AB_JWT_SIGNATURE_SECRET": "sample-jwt-signature-secret",
                    "AIRBYTE_API_HOST": "airbyte-k8s:8006/api/public",
                    "AIRBYTE_SERVER_HOST": "airbyte-k8s:8001",
                    "AIRBYTE_URL": "http://airbyte-k8s:8001",
                    "AWS_ACCESS_KEY_ID": "access",  # nosec
                    "AWS_SECRET_ACCESS_KEY": "secret",  # nosec
                    "CONFIG_API_HOST": "airbyte-k8s:8001",
                    "CONTROL_PLANE_TOKEN_ENDPOINT": "http://airbyte-k8s:8001/api/v1/dataplanes/token",
                    "CONNECTOR_BUILDER_API_HOST": "airbyte-k8s:8080",
                    "CONNECTOR_BUILDER_API_URL": "/connector-builder-api",
                    "CONNECTOR_BUILDER_SERVER_API_HOST": "airbyte-k8s:8080",
                    "DATABASE_DB": "airbyte-k8s_db",
                    "DATABASE_HOST": "myhost",
                    "DATABASE_PASSWORD": "inner-light",  # nosec
                    "DATABASE_PORT": "5432",
                    "DATABASE_URL": "jdbc:postgresql://myhost:5432/airbyte-k8s_db",
                    "DATABASE_USER": "jean-luc@db",
                    "DATAPLANE_CLIENT_ID": "sample-client-id",
                    "DATAPLANE_CLIENT_SECRET": "sample-client-secret",
                    "INTERNAL_API_HOST": "http://airbyte-k8s:8001",
                    "JOBS_DATABASE_MINIMUM_FLYWAY_MIGRATION_VERSION": "0.29.15.001",
                    "JOB_KUBE_MAIN_CONTAINER_IMAGE_PULL_POLICY": "IfNotPresent",
                    "JOB_KUBE_NAMESPACE": "airbyte-model",
                    "JOB_KUBE_SERVICEACCOUNT": "airbyte-k8s",
                    "JOB_KUBE_SIDECAR_CONTAINER_IMAGE_PULL_POLICY": "IfNotPresent",
                    "KEYCLOAK_DATABASE_URL": "jdbc:postgresql://myhost:5432/airbyte-k8s_db?currentSchema=keycloak",
                    "KEYCLOAK_INTERNAL_HOST": "localhost",
                    "LOG_LEVEL": "INFO",
                    "MANIFEST_SERVER_API_HOST": "http://airbyte-k8s:8080",
                    "MAX_CHECK_WORKERS": 5,
                    "MAX_DAYS_OF_ONLY_FAILED_JOBS_BEFORE_CONNECTION_DISABLE": 14,
                    "MAX_DISCOVER_WORKERS": 5,
                    "MAX_FAILED_JOBS_IN_A_ROW_BEFORE_CONNECTION_DISABLE": 20,
                    "MAX_FIELDS_PER_CONNECTION": 20000,
                    "MAX_SPEC_WORKERS": 5,
                    "MAX_SYNC_WORKERS": 5,
                    "RUNNING_TTL_MINUTES": 240,
                    "S3_LOG_BUCKET": "airbyte-dev-logs",
                    "SHOULD_RUN_NOTIFY_WORKFLOWS": "true",
                    "STORAGE_BUCKET_ACTIVITY_PAYLOAD": "airbyte-payload-storage",
                    "STORAGE_BUCKET_AUDIT_LOGGING": "airbyte-audit-logging",
                    "STORAGE_BUCKET_LOG": "airbyte-dev-logs",
                    "STORAGE_BUCKET_STATE": "airbyte-state-storage",
                    "STORAGE_BUCKET_WORKLOAD_OUTPUT": "airbyte-state-storage",
                    "STORAGE_TYPE": storage_type,
                    "SUCCEEDED_TTL_MINUTES": 30,
                    "SYNC_JOB_MAX_TIMEOUT_DAYS": 3,
                    "SYNC_JOB_RETRIES_COMPLETE_FAILURES_BACKOFF_BASE": 3,
                    "SYNC_JOB_RETRIES_COMPLETE_FAILURES_BACKOFF_MAX_INTERVAL_S": 1800,
                    "SYNC_JOB_RETRIES_COMPLETE_FAILURES_BACKOFF_MIN_INTERVAL_S": 10,
                    "SYNC_JOB_RETRIES_COMPLETE_FAILURES_MAX_SUCCESSIVE": 5,
                    "SYNC_JOB_RETRIES_COMPLETE_FAILURES_MAX_TOTAL": 10,
                    "SYNC_JOB_RETRIES_PARTIAL_FAILURES_MAX_SUCCESSIVE": 1000,
                    "SYNC_JOB_RETRIES_PARTIAL_FAILURES_MAX_TOTAL": 20,
                    "TEMPORAL_HISTORY_RETENTION_IN_DAYS": 30,
                    "TEMPORAL_HOST": "temporal-k8s:7233",
                    "TEMPORAL_WORKER_PORTS": "9001,9002,9003,9004,9005,9006,9007,9008,9009,9010,9011,9012,9013,9014,9015,9016,9017,9018,9019,9020,9021,9022,9023,9024,9025,9026,9027,9028,9029,9030",
                    "UNSUCCESSFUL_TTL_MINUTES": 1440,
                    "VAULT_AUTH_METHOD": "token",
                    "WORKER_LOGS_STORAGE_TYPE": storage_type,
                    "WORKER_STATE_STORAGE_TYPE": storage_type,
                    "WORKLOAD_API_HOST": "airbyte-k8s:8007",
                    "WORKLOAD_INIT_IMAGE": "airbyte/workload-init-container:2.0.0",
                    "WORKLOAD_API_BEARER_TOKEN": ".Values.workload-api.bearerToken",  # nosec
                },
            },
        },
    }

    if container_name == "airbyte-bootloader":
        want_plan["services"][container_name].update({"on-success": "ignore"})

    server_port = SERVER_PORT_MAP.get(container_name)
    if server_port:
        want_plan["services"][container_name]["environment"].update({"ENDPOINTS_ALL_PORT": server_port})

    if container_name in ["airbyte-workload-launcher", "airbyte-workers", "airbyte-cron"]:
        want_plan["services"][container_name]["environment"].update(
            {"INTERNAL_API_HOST": "http://airbyte-k8s:8001", "WORKLOAD_API_HOST": "http://airbyte-k8s:8007"}
        )

    if storage_type == StorageType.minio:
        want_plan["services"][container_name]["environment"].update(
            {
                "MINIO_ENDPOINT": "http://service.namespace.svc.cluster.local:9000",
                "AWS_ACCESS_KEY_ID": "access",  # nosec
                "AWS_SECRET_ACCESS_KEY": "secret",  # nosec
                "STATE_STORAGE_MINIO_ENDPOINT": "http://service.namespace.svc.cluster.local:9000",
                "STATE_STORAGE_MINIO_ACCESS_KEY": "access",
                "STATE_STORAGE_MINIO_SECRET_ACCESS_KEY": "secret",
                "STATE_STORAGE_MINIO_BUCKET_NAME": "airbyte-state-storage",
                "S3_PATH_STYLE_ACCESS": "true",
            }
        )

    if storage_type == StorageType.s3:
        want_plan["services"][container_name]["environment"].update(
            {
                "AWS_ACCESS_KEY_ID": "access",  # nosec
                "AWS_SECRET_ACCESS_KEY": "secret",  # nosec
                "S3_LOG_BUCKET_REGION": "region",
                "AWS_DEFAULT_REGION": "region",
            }
        )

    application_info = CONTAINER_HEALTH_CHECK_MAP[container_name]
    if application_info:
        want_plan["services"][container_name].update(
            {
                "on-check-failure": {"up": "ignore"},
            }
        )
        want_plan.update(
            {
                "checks": {
                    "up": {
                        "override": "replace",
                        "period": "10s",
                        "http": {
                            "url": f"http://localhost:{application_info['port']}{application_info['health_endpoint']}"
                        },
                    }
                }
            }
        )

    return want_plan


class TestAddToNoProxy(TestCase):
    """Tests for the no-proxy list helper."""

    def test_appends_host(self):
        """The host is appended to an existing list."""
        self.assertEqual(add_to_no_proxy("localhost,minio", "10.0.0.5"), "localhost,minio,10.0.0.5")

    def test_creates_list(self):
        """A missing list becomes the host alone."""
        self.assertEqual(add_to_no_proxy(None, "10.0.0.5"), "10.0.0.5")

    def test_no_duplicate(self):
        """A host already in the list is not added twice."""
        self.assertEqual(add_to_no_proxy("localhost,temporal-k8s", "temporal-k8s"), "localhost,temporal-k8s")

# Copyright 2024 Canonical Ltd.
# See LICENSE file for licensing details.

"""Charm literals."""

CONNECTOR_BUILDER_SERVER_API_PORT = 8080
INTERNAL_API_PORT = 8001
AIRBYTE_API_PORT = 8006
WORKLOAD_API_PORT = 8007
WORKLOAD_LAUNCHER_PORT = 8016
WORKERS_PORT = 9000
CRON_PORT = 9001
BOOTLOADER_PORT = 9002
AIRBYTE_VERSION = "2.0.0"
DB_NAME = "airbyte-k8s_db"
AIRBYTE_AUTH_K8S_SECRET_NAME = "airbyte-auth-secrets"  # nosec

# Move each service's /health off the hardcoded 8085 onto its own server port, so co-located
# containers don't contend. workload-api-server is absent on purpose (already serves /health).
SERVER_PORT_MAP = {
    "airbyte-bootloader": BOOTLOADER_PORT,
    "airbyte-connector-builder-server": CONNECTOR_BUILDER_SERVER_API_PORT,
    "airbyte-cron": CRON_PORT,
    "airbyte-server": INTERNAL_API_PORT,
    "airbyte-workers": WORKERS_PORT,
    "airbyte-workload-launcher": WORKLOAD_LAUNCHER_PORT,
}

CONTAINER_HEALTH_CHECK_MAP = {
    "airbyte-workload-api-server": {
        "port": WORKLOAD_API_PORT,
        "health_endpoint": "/health",
    },
    "airbyte-workload-launcher": {
        "port": WORKLOAD_LAUNCHER_PORT,
        "health_endpoint": "/health",
    },
    "airbyte-bootloader": None,
    "airbyte-connector-builder-server": None,
    "airbyte-cron": {
        "port": CRON_PORT,
        "health_endpoint": "/health",
    },
    "airbyte-pod-sweeper": None,
    "airbyte-server": {
        "port": INTERNAL_API_PORT,
        "health_endpoint": "/api/v1/health",
    },
    "airbyte-workers": {"port": WORKERS_PORT, "health_endpoint": "/"},
}

BUCKET_CONFIGS = [
    "storage-bucket-logs",
    "storage-bucket-state",
    "storage-bucket-activity-payload",
    "storage-bucket-workload-output",
]
LOGS_BUCKET_CONFIG = "storage-bucket-logs"

BASE_ENV = {
    "API_URL": "/api/v1/",
    "AIRBYTE_VERSION": AIRBYTE_VERSION,
    "AIRBYTE_EDITION": "community",
    "AUTO_DETECT_SCHEMA": "true",
    "WORKSPACE_ROOT": "/workspace",
    "CONFIG_ROOT": "/configs",
    "CONFIGS_DATABASE_MINIMUM_FLYWAY_MIGRATION_VERSION": "0.35.15.001",
    "JOBS_DATABASE_MINIMUM_FLYWAY_MIGRATION_VERSION": "0.29.15.001",
    "MICRONAUT_ENVIRONMENTS": "control-plane",
    "WORKERS_MICRONAUT_ENVIRONMENTS": "control-plane",
    "CRON_MICRONAUT_ENVIRONMENTS": "control-plane",
    "WORKLOAD_API_HOST": "localhost",
    "MICROMETER_METRICS_ENABLED": "false",
    "LAUNCHER_MICRONAUT_ENVIRONMENTS": "control-plane,oss",
    "KEYCLOAK_INTERNAL_HOST": "localhost",
    "WORKER_ENVIRONMENT": "kubernetes",
    "SHOULD_RUN_NOTIFY_WORKFLOWS": "true",
    "CONNECTOR_BUILDER_API_URL": "/connector-builder-api",
    "TEMPORAL_WORKER_PORTS": "9001,9002,9003,9004,9005,9006,9007,9008,9009,9010,9011,9012,9013,9014,9015,9016,9017,9018,9019,9020,9021,9022,9023,9024,9025,9026,9027,9028,9029,9030",
    "CONTAINER_ORCHESTRATOR_ENABLED": "true",
    "CONTAINER_ORCHESTRATOR_IMAGE": f"airbyte/container-orchestrator:{AIRBYTE_VERSION}",
    "CONNECTOR_PROFILER_IMAGE": f"airbyte/async-profiler:{AIRBYTE_VERSION}",
    "CONNECTOR_SIDECAR_IMAGE": f"airbyte/connector-sidecar:{AIRBYTE_VERSION}",
    "WORKLOAD_INIT_IMAGE": f"airbyte/workload-init-container:{AIRBYTE_VERSION}",
    "LOG4J_CONFIGURATION_FILE": "log4j2-minio.xml",
    "ENTERPRISE_SOURCE_STUBS_URL": "https://connectors.airbyte.com/files/resources/connector_stubs/v0/connector_stubs.json",
    "PUB_SUB_ENABLED": "false",
    "PUB_SUB_TOPIC_NAME": "",
    "DATA_PLANE_ID": "local",
    # Name of the dataplane group the launcher serves; must match the group Airbyte routes work to
    # (the "AUTO" group from v1), else the launcher serves an orphan group and syncs never run.
    "DEFAULT_DATAPLANE_GROUP_NAME": "AUTO",
    "LOCAL_ROOT": "/tmp/airbyte_local",  # nosec
    "RUN_DATABASE_MIGRATION_ON_STARTUP": "true",
    "API_AUTHORIZATION_ENABLED": "false",
    "DATAPLANE_CLIENT_ID_SECRET_NAME": "airbyte-auth-secrets",
    "DATAPLANE_CLIENT_ID_SECRET_KEY": "dataplane-client-id",
    "DATAPLANE_CLIENT_SECRET_SECRET_NAME": "airbyte-auth-secrets",
    "DATAPLANE_CLIENT_SECRET_SECRET_KEY": "dataplane-client-secret",
}

# PostgreSQL connector relations (postgresql-source / postgresql-destination).
POSTGRESQL_SOURCE_ENDPOINT = "postgresql-source"
POSTGRESQL_DESTINATION_ENDPOINT = "postgresql-destination"
# Relation endpoint -> Airbyte connector type.
CONNECTOR_ENDPOINT_TYPES = {POSTGRESQL_SOURCE_ENDPOINT: "source", POSTGRESQL_DESTINATION_ENDPOINT: "destination"}
CONNECTOR_CONFIG_OPTIONS = {"source": "postgresql-source-config", "destination": "postgresql-destination-config"}
# Sources read from replicas when available; destinations always write to the primary.
TARGET_SERVER_TYPES = {"source": "preferSecondary", "destination": "primary"}

PEER_RELATION = "airbyte-peer"
MANAGED_CONNECTORS_KEY = "managed-connectors"
CONNECTOR_REQUESTED_SECRETS = ["username", "password", "tls", "tls-ca"]
# Sources only read, so their user gets read-only access instead of database ownership.
CONNECTOR_EXTRA_USER_ROLES = {"source": "charmed_read"}

FLAGS_FILE_PATH = "/flags"

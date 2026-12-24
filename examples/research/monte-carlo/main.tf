# Copyright 2024 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

locals {
  region       = var.regions[0]
  cluster_name = "${var.gke_standard_cluster_name}-${local.region}-0"
}

data "google_project" "environment" {
  project_id = var.project_id
}

resource "random_string" "suffix" {
  length  = 6
  special = false
  upper   = false
}

#-----------------------------------------------------
# Core GKE Standard Cluster, VPC & Artifact Registry
#-----------------------------------------------------

module "infrastructure" {
  source                    = "../../infrastructure/infrastructure"
  project_id                = var.project_id
  regions                   = var.regions
  clusters_per_region       = var.clusters_per_region
  vpc_name                  = var.vpc_name
  gke_standard_cluster_name = var.gke_standard_cluster_name
  artifact_registry_name    = var.artifact_registry_name
  # Small CPU on-demand + Spot pools for Kueue controller and Stage 1 market data ingestion
  node_machine_type_ondemand = "e2-standard-4"
  min_nodes_ondemand         = 1
  max_nodes_ondemand         = 2
  node_machine_type_spot     = "n2-standard-8"
  min_nodes_spot             = 0
  max_nodes_spot             = 8
  enable_csi_gcs_fuse        = true
}

#-----------------------------------------------------
# TPU v7x (Ironwood) Node Pool (DWS Flex-start / Spot / Reservation)
#-----------------------------------------------------

resource "google_container_node_pool" "tpu7x" {
  provider = google-beta
  name     = "tpu7x-${replace(var.tpu_topology, "x", "-")}-pool"
  project  = data.google_project.environment.project_id
  location = local.region
  cluster  = local.cluster_name

  node_locations = var.tpu_zones

  initial_node_count = 0

  autoscaling {
    min_node_count  = 0
    max_node_count  = var.tpu_max_nodes
    location_policy = "ANY"
  }

  # Note: Single-host TPU7x (tpu7x-standard-4t = 4 chips / 8 chiplets per VM)
  # uses native GKE Flex-start autoscaling (flex_start = true, min=0..max=N)
  # without queued_provisioning or COMPACT placement_policy.
  # For multi-host TPU7x slices (2x2x2+), attach a GCE Workload Policy via
  # placement_policy.policy_name.

  management {
    auto_repair  = true
    auto_upgrade = false
  }

  node_config {
    machine_type    = var.tpu_machine_type
    disk_type       = "hyperdisk-balanced"
    disk_size_gb    = 200
    service_account = module.infrastructure.cluster_service_account.email
    oauth_scopes    = ["https://www.googleapis.com/auth/cloud-platform"]

    spot             = var.tpu_provisioning_mode == "spot"
    flex_start       = var.tpu_provisioning_mode == "flex_start"
    max_run_duration = var.tpu_provisioning_mode == "flex_start" ? var.tpu_max_run_duration : null

    dynamic "reservation_affinity" {
      for_each = var.tpu_provisioning_mode == "flex_start" ? [1] : []
      content {
        consume_reservation_type = "NO_RESERVATION"
      }
    }

    dynamic "reservation_affinity" {
      for_each = var.tpu_provisioning_mode == "reservation" && var.tpu_reservation_name != "" ? [1] : []
      content {
        consume_reservation_type = "SPECIFIC_RESERVATION"
        key                      = "compute.googleapis.com/reservation-name"
        values                   = [var.tpu_reservation_name]
      }
    }

    labels = {
      "workload-type" = "monte-carlo-tpu7x"
    }

    taint {
      key    = "google.com/tpu"
      value  = "present"
      effect = "NO_SCHEDULE"
    }

    workload_metadata_config {
      mode = "GKE_METADATA"
    }
  }

  depends_on = [module.infrastructure]
}

#-----------------------------------------------------
# Decoupled Data Plane: GCS Bucket & BigQuery Dataset/Tables
#-----------------------------------------------------

resource "google_storage_bucket" "mc_data" {
  project                     = data.google_project.environment.project_id
  name                        = "${var.project_id}-mc-tpu7x-${random_string.suffix.result}"
  location                    = local.region
  uniform_bucket_level_access = true
  force_destroy               = true
}

resource "google_bigquery_dataset" "mc_results" {
  project                    = data.google_project.environment.project_id
  dataset_id                 = "monte_carlo_tpu7x"
  friendly_name              = "Monte Carlo TPU v7x Risk Results"
  location                   = local.region
  delete_contents_on_destroy = true
}

resource "google_bigquery_table" "mc_summary" {
  project             = data.google_project.environment.project_id
  dataset_id          = google_bigquery_dataset.mc_results.dataset_id
  table_id            = "portfolio_risk_summary"
  deletion_protection = false

  schema = jsonencode([
    { name = "run_id", type = "STRING", mode = "REQUIRED" },
    { name = "timestamp_utc", type = "TIMESTAMP", mode = "REQUIRED" },
    { name = "snapshot_uri", type = "STRING", mode = "NULLABLE" },
    { name = "accelerator", type = "STRING", mode = "REQUIRED" },
    { name = "tpu_topology", type = "STRING", mode = "NULLABLE" },
    { name = "num_devices", type = "INT64", mode = "REQUIRED" },
    { name = "matmul_precision", type = "STRING", mode = "REQUIRED" },
    { name = "num_assets", type = "INT64", mode = "REQUIRED" },
    { name = "num_assets_padded", type = "INT64", mode = "REQUIRED" },
    { name = "num_paths", type = "INT64", mode = "REQUIRED" },
    { name = "horizon_days", type = "INT64", mode = "REQUIRED" },
    { name = "total_asset_day_steps", type = "INT64", mode = "REQUIRED" },
    { name = "compile_sec", type = "FLOAT64", mode = "REQUIRED" },
    { name = "execute_sec", type = "FLOAT64", mode = "REQUIRED" },
    { name = "end_to_end_sec", type = "FLOAT64", mode = "REQUIRED" },
    { name = "paths_per_sec", type = "FLOAT64", mode = "REQUIRED" },
    { name = "asset_day_steps_per_sec", type = "FLOAT64", mode = "REQUIRED" },
    { name = "initial_portfolio_value", type = "FLOAT64", mode = "REQUIRED" },
    { name = "mean_terminal_value", type = "FLOAT64", mode = "REQUIRED" },
    { name = "std_terminal_value", type = "FLOAT64", mode = "REQUIRED" },
    { name = "var_95", type = "FLOAT64", mode = "REQUIRED" },
    { name = "var_99", type = "FLOAT64", mode = "REQUIRED" },
    { name = "var_999", type = "FLOAT64", mode = "REQUIRED" },
    { name = "cvar_95", type = "FLOAT64", mode = "REQUIRED" },
    { name = "cvar_99", type = "FLOAT64", mode = "REQUIRED" },
    { name = "cvar_999", type = "FLOAT64", mode = "REQUIRED" },
    { name = "aad_component_var_sec", type = "FLOAT64", mode = "NULLABLE" },
    { name = "results_gcs_uri", type = "STRING", mode = "NULLABLE" },
    { name = "kernel", type = "STRING", mode = "NULLABLE" },
    { name = "sampler", type = "STRING", mode = "NULLABLE" },
    { name = "rng_impl", type = "STRING", mode = "NULLABLE" },
    { name = "antithetic", type = "BOOL", mode = "NULLABLE" },
    { name = "metrics_mode", type = "STRING", mode = "NULLABLE" }
  ])
}

#-----------------------------------------------------
# Workload Identity IAM (Stage 1 & Stage 2 GKE Namespaces)
#-----------------------------------------------------

resource "google_storage_bucket_iam_member" "mc_bucket_access" {
  for_each   = toset(["a", "b"])
  bucket     = google_storage_bucket.mc_data.name
  role       = "roles/storage.objectAdmin"
  member     = "principalSet://iam.googleapis.com/projects/${data.google_project.environment.number}/locations/global/workloadIdentityPools/${data.google_project.environment.project_id}.svc.id.goog/namespace/team-${each.value}"
  depends_on = [module.infrastructure]
}

resource "google_project_iam_member" "bq_data_editor" {
  for_each   = toset(["a", "b"])
  project    = data.google_project.environment.project_id
  role       = "roles/bigquery.dataEditor"
  member     = "principalSet://iam.googleapis.com/projects/${data.google_project.environment.number}/locations/global/workloadIdentityPools/${data.google_project.environment.project_id}.svc.id.goog/namespace/team-${each.value}"
  depends_on = [module.infrastructure]
}

resource "google_project_iam_member" "bq_job_user" {
  for_each   = toset(["a", "b"])
  project    = data.google_project.environment.project_id
  role       = "roles/bigquery.jobUser"
  member     = "principalSet://iam.googleapis.com/projects/${data.google_project.environment.number}/locations/global/workloadIdentityPools/${data.google_project.environment.project_id}.svc.id.goog/namespace/team-${each.value}"
  depends_on = [module.infrastructure]
}

# Monitoring Dashboard
resource "google_monitoring_dashboard" "risk-platform-overview" {
  project        = data.google_project.environment.project_id
  dashboard_json = file("${path.module}/${var.dashboard}")
  lifecycle {
    ignore_changes = [dashboard_json]
  }
}

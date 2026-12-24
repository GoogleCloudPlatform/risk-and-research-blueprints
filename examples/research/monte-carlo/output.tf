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

output "gke_cluster_name" {
  description = "Name of the GKE Standard cluster."
  value       = local.cluster_name
}

output "gke_credentials_command" {
  description = "Command to configure kubectl credentials."
  value       = "gcloud container clusters get-credentials ${local.cluster_name} --region ${local.region} --project ${var.project_id}"
}

output "tpu7x_node_pool" {
  description = "TPU v7x node pool details."
  value = {
    name              = google_container_node_pool.tpu7x.name
    zones             = var.tpu_zones
    machine_type      = var.tpu_machine_type
    topology          = var.tpu_topology
    provisioning_mode = var.tpu_provisioning_mode
    max_nodes         = var.tpu_max_nodes
  }
}

output "gcs_bucket" {
  description = "GCS bucket for decoupled market snapshots and Parquet risk results."
  value       = google_storage_bucket.mc_data.name
}

output "bigquery_summary_table" {
  description = "Fully qualified BigQuery summary table."
  value       = "${var.project_id}.${google_bigquery_dataset.mc_results.dataset_id}.${google_bigquery_table.mc_summary.table_id}"
}

output "artifact_registry_url" {
  description = "Artifact Registry repository URL for ingest and TPU7x images."
  value       = module.infrastructure.artifact_registry.url
}

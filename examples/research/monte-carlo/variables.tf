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

variable "project_id" {
  type        = string
  default     = "YOUR_PROJECT_ID"
  description = "The GCP project ID where Monte Carlo TPU v7x resources will be created."

  validation {
    condition     = var.project_id != "YOUR_PROJECT_ID"
    error_message = "The 'project_id' variable must be set in terraform.tfvars or via -var."
  }
}

variable "regions" {
  description = "Single GCP region where the GKE cluster and TPU v7x node pool will be created."
  type        = list(string)
  default     = ["us-central1"]

  validation {
    condition     = length(var.regions) == 1
    error_message = "This example supports a single region."
  }
}

variable "clusters_per_region" {
  description = "Map of GCP regions to number of GKE clusters."
  type        = map(number)
  default     = { "us-central1" = 1 }

  validation {
    condition     = alltrue([for count in values(var.clusters_per_region) : count == 1])
    error_message = "This example supports a single cluster."
  }
}

variable "vpc_name" {
  type        = string
  default     = "mc-tpu7x-vpc"
  description = "VPC network name for the Monte Carlo GKE cluster."
}

variable "gke_standard_cluster_name" {
  type        = string
  default     = "mc-tpu7x"
  description = "Prefix for the GKE Standard cluster name."
}

variable "artifact_registry_name" {
  type        = string
  default     = "mc-tpu7x-images"
  description = "Artifact Registry repository name for ingest and TPU7x JAX images."
}

variable "tpu_zones" {
  type        = list(string)
  default     = ["us-central1-b", "us-central1-c"]
  description = "Zones within var.regions[0] where TPU v7x (Ironwood) capacity is available."
}

variable "tpu_machine_type" {
  type        = string
  default     = "tpu7x-standard-4t"
  description = "TPU v7x machine type (tpu7x-standard-4t = 4 chips / 8 chiplets, tpu7x-standard-1t = 1 chip / 2 chiplets)."
}

variable "tpu_topology" {
  type        = string
  default     = "2x2x1"
  description = "TPU v7x 3D slice topology (1x1x1 for 1-chip, 2x2x1 for 4-chip single-host, 2x2x2 for 8-chip 2-host, 2x2x4 for 16-chip 4-host)."
}

variable "tpu_max_nodes" {
  type        = number
  default     = 1
  description = "Maximum host VMs matching var.tpu_topology slice size (1 for 2x2x1 = 4 chips, 2 for 2x2x2 = 8 chips, 4 for 2x2x4 = 16 chips)."
}

variable "tpu_provisioning_mode" {
  type        = string
  default     = "flex_start"
  description = "TPU provisioning mode: flex_start (DWS queued provisioning), spot, or reservation."

  validation {
    condition     = contains(["flex_start", "spot", "reservation"], var.tpu_provisioning_mode)
    error_message = "tpu_provisioning_mode must be one of: flex_start, spot, reservation."
  }
}

variable "tpu_reservation_name" {
  type        = string
  default     = ""
  description = "Specific reservation name when tpu_provisioning_mode == 'reservation'."
}

variable "tpu_max_run_duration" {
  type        = string
  default     = "3600s"
  description = "Max run duration for DWS Flex-start TPU VMs (shorter windows schedule much faster than the 7-day default)."
}

variable "dashboard" {
  type        = string
  default     = "dashboards/monte-carlo-overview.json"
  description = "Path to Cloud Monitoring dashboard JSON."
}

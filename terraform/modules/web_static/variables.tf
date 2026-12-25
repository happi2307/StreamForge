variable "project_name" { type = string }
variable "environment" { type = string }
variable "bucket_name" { type = string }
variable "kms_key_arn" { type = string }
variable "access_log_bucket_name" { type = string }
variable "asset_source_directory" { type = string }
variable "api_endpoint" { type = string }
variable "cognito_domain" { type = string }
variable "cognito_client_id" { type = string }
variable "warehouse_enabled" {
  type    = bool
  default = false
}
variable "tags" { type = map(string) }

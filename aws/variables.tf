variable "aws_region" {
  type        = string
  description = "Region selected by the deployment owner."
}

variable "aws_account_id" {
  type        = string
  description = "Expected AWS account. The AWS provider refuses credentials for another account."
  validation {
    condition     = can(regex("^[0-9]{12}$", var.aws_account_id))
    error_message = "Set the actual 12-digit AWS account ID in untracked deployment inputs."
  }
}

variable "name" {
  type        = string
  default     = "wallet-stage"
  description = "Short unique deployment name."
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{3,19}$", var.name)) && !endswith(var.name, "-")
    error_message = "Use 4 to 20 lowercase letters, numbers, and internal hyphens."
  }
}

variable "vpc_cidr" {
  type        = string
  description = "Non-overlapping IPv4 VPC range selected by the network owner, at least a /22."
  validation {
    condition     = can(cidrsubnet(var.vpc_cidr, 3, 5)) && can(cidrnetmask(var.vpc_cidr)) && try(tonumber(split("/", var.vpc_cidr)[1]) <= 22, false)
    error_message = "Provide a valid IPv4 CIDR at least the size of a /22."
  }
}

variable "client_cidrs" {
  type        = set(string)
  description = "Approved client IPv4 egress CIDRs. No public catch-all."
  default     = []
  validation {
    condition     = alltrue([for cidr in var.client_cidrs : can(cidrnetmask(cidr)) && try(tonumber(split("/", cidr)[1]) >= 8, false)])
    error_message = "Client allowlist items must be IPv4 CIDRs with a prefix of /8 or narrower."
  }
}

variable "api_domain" {
  type        = string
  description = "Client-facing DNS name covered by the ACM certificate."
}

variable "acm_certificate_arn" {
  type        = string
  description = "Existing validated ACM certificate for the API domain in this region."
}

variable "route53_zone_id" {
  type        = string
  default     = null
  description = "Optional existing Route 53 zone. Supply DNS separately when null."
}

variable "cognito_domain_prefix" {
  type        = string
  description = "Available Cognito managed domain prefix for issuing access tokens."
}

variable "cognito_clients" {
  type = map(object({
    principal_id = string
    can_fund     = bool
    can_reverse  = optional(bool, false)
  }))
  default     = {}
  description = "Approved Cognito app client IDs and wallet principal bindings. Client secrets stay outside Terraform."
  validation {
    condition = alltrue([for id, client in var.cognito_clients : length(id) > 0 &&
      can(regex("^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$", client.principal_id)) &&
      client.principal_id != "00000000-0000-0000-0000-000000000000"
    ])
    error_message = "Each client ID must map to a nonzero principal UUID."
  }
}

variable "image_digest" {
  type        = string
  default     = null
  description = "Digest of the reviewed AWS-target container pushed to this stack's ECR repository."
  validation {
    condition     = var.image_digest == null || can(regex("^sha256:[0-9a-f]{64}$", var.image_digest))
    error_message = "Use an immutable sha256 image digest."
  }
}

variable "collector_image" {
  type        = string
  description = "Reviewed ADOT collector image URI pinned by digest."
  validation {
    condition     = can(regex("@sha256:[0-9a-f]{64}$", var.collector_image))
    error_message = "Pin the collector image by sha256 digest."
  }
}

variable "require_idempotency_cutover" {
  type        = bool
  default     = false
  description = "Require a restored or newly migrated database to have signed-key cutover activated before serving traffic."
}

variable "enable_services" {
  type        = bool
  default     = false
  description = "Enable API and archival tasks only after secrets, Cognito clients, image, and migration are verified."
}

variable "db_instance_class" {
  type        = string
  default     = "db.t4g.medium"
  description = "RDS PostgreSQL instance class."
}

variable "backup_retention_days" {
  type    = number
  default = 14
  validation {
    condition     = floor(var.backup_retention_days) == var.backup_retention_days && var.backup_retention_days >= 7 && var.backup_retention_days <= 35
    error_message = "Set RDS point-in-time recovery retention to 7 through 35 days."
  }
}

variable "recovery_db_host" {
  type        = string
  default     = null
  description = "Validated restored PostgreSQL endpoint for a deliberate application cutover. Does not replace the source DB in Terraform."
}

variable "recovery_admin_secret_arn" {
  type        = string
  default     = null
  description = "Operator-created restore instance's master credential reference, paired with recovery_db_host."
}

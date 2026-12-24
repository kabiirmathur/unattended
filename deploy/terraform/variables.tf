variable "region" {
  type    = string
  default = "ap-south-1"
}

variable "env" {
  type    = string
  default = "staging"
  validation {
    condition     = contains(["staging", "prod"], var.env)
    error_message = "env is staging or prod."
  }
}

variable "image" {
  type        = string
  description = "Container image with this repository installed (built by CI; not part of this config)."
  default     = "ghcr.io/example/unattended:latest"
}

variable "model" {
  type    = string
  default = "groq/llama-3.3-70b-versatile"
}

variable "db_class" {
  type    = string
  default = "db.t4g.micro"
}

variable "replicas" {
  type    = map(number)
  default = { gateway = 2, chat = 2, payments = 2 }
}

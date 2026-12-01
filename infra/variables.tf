variable "name" {
  description = "Prefix for every resource (the class account is shared)."
  type        = string
  default     = "assassins"
}

variable "region" {
  type    = string
  default = "us-east-1"
}

variable "aws_profile" {
  type    = string
  default = "cis1912"
}

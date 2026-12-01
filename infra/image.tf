# Terraform builds and pushes the app image, so `terraform apply` is the whole deploy.
#
# Both resources below have a name that never changes (".../assassins:latest"), so on its
# own Terraform would never notice new code. The triggers fix that: a change to any app
# source file changes source_hash, which forces a rebuild; a new image ID forces a push.
#
# ECS runs the image by digest (local.image in main.tf), not by tag. The digest changes
# whenever the image's contents do, so new code means a new task definition revision and
# a rollout, and every revision records exactly which image it ran.

resource "docker_image" "app" {
  name = "${aws_ecr_repository.app.repository_url}:latest"

  build {
    context    = abspath("${path.module}/..")
    dockerfile = "Dockerfile"
    platform   = "linux/amd64" # Fargate runs x86_64
  }

  triggers = {
    source_hash = sha1(join("", [
      for f in sort(concat(
        tolist(fileset("${path.module}/../app", "{assassins,game}/**/*.{py,html,css,js}")),
        ["manage.py", "pyproject.toml", "uv.lock", "../Dockerfile"],
      )) : filesha1("${path.module}/../app/${f}")
    ]))
  }
}

resource "docker_registry_image" "app" {
  name          = docker_image.app.name
  keep_remotely = true # keep old images in ECR so a rollback has something to run

  triggers = {
    image_id = docker_image.app.image_id
  }
}

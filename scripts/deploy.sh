#!/usr/bin/env bash
# Build, push, migrate, roll out. Same steps CI runs (.github/workflows/deploy.yml).
# Usage: scripts/deploy.sh            (uses AWS_PROFILE, default cis1912)
#        SKIP_ROLLOUT=1 scripts/deploy.sh   (push only; used before the first full apply)
set -euo pipefail
cd "$(dirname "$0")/.."

# Locally use the class profile; in CI credentials come from the environment.
[[ -z "${CI:-}" ]] && export AWS_PROFILE="${AWS_PROFILE:-cis1912}"
export AWS_REGION="${AWS_REGION:-us-east-1}"
export MSYS_NO_PATHCONV=1 # Git Bash on Windows: don't mangle /paths in args

tf() { terraform -chdir=infra output -raw "$1"; }

REPO=$(tf ecr_repository)
SHA=$(git rev-parse --short HEAD 2>/dev/null || echo dev)

echo "==> Building $REPO:$SHA"
aws ecr get-login-password | docker login --username AWS --password-stdin "${REPO%%/*}"
docker build --platform linux/amd64 -t "$REPO:$SHA" -t "$REPO:latest" .
docker push "$REPO:$SHA"
docker push "$REPO:latest"

[[ "${SKIP_ROLLOUT:-}" == 1 ]] && exit 0

CLUSTER=$(tf cluster)
NETCONF="awsvpcConfiguration={subnets=[$(tf subnets)],securityGroups=[$(tf app_security_group)],assignPublicIp=ENABLED}"

echo "==> Running migrations"
TASK=$(aws ecs run-task --cluster "$CLUSTER" --launch-type FARGATE \
  --task-definition "$(tf migrate_task_definition)" \
  --network-configuration "$NETCONF" \
  --query 'tasks[0].taskArn' --output text)
aws ecs wait tasks-stopped --cluster "$CLUSTER" --tasks "$TASK"
CODE=$(aws ecs describe-tasks --cluster "$CLUSTER" --tasks "$TASK" \
  --query 'tasks[0].containers[0].exitCode' --output text)
if [[ "$CODE" != 0 ]]; then
  echo "Migration failed (exit $CODE). See CloudWatch log group /assassins/migrate." >&2
  exit 1
fi

echo "==> Rolling out web and tick"
for svc in web tick; do
  aws ecs update-service --cluster "$CLUSTER" --service "$svc" --force-new-deployment >/dev/null
done
aws ecs wait services-stable --cluster "$CLUSTER" --services web tick
echo "==> Deployed $SHA to $(tf url)"

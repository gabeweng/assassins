#!/usr/bin/env bash
# Build, push, migrate, roll out. Same steps CI runs (.github/workflows/deploy.yml).
# Usage: scripts/deploy.sh            (uses AWS_PROFILE, default cis1912)
#        SKIP_ROLLOUT=1 scripts/deploy.sh   (push only; used before the first full apply)
#
# Every deploy runs an immutable image tag (the git SHA), not :latest. For each role
# (migrate, web, tick) we copy the newest task definition revision, swap in the new image,
# and register it as a new revision. So each revision records exactly which commit it ran,
# and the circuit breaker's rollback (or a manual one) returns to the previous code.
# Terraform owns everything else in the task definition: env, roles, CPU and memory.
set -euo pipefail
cd "$(dirname "$0")/.."

# Locally use the class profile; in CI credentials come from the environment.
[[ -z "${CI:-}" ]] && export AWS_PROFILE="${AWS_PROFILE:-cis1912}"
export AWS_REGION="${AWS_REGION:-us-east-1}"
export MSYS_NO_PATHCONV=1 # Git Bash on Windows: don't mangle /paths in args

tf() { terraform -chdir=infra output -raw "$1"; }

REPO=$(tf ecr_repository)
SHA=$(git rev-parse --short HEAD 2>/dev/null || echo dev)
# Uncommitted changes: never reuse a commit's tag for different code.
if [[ -n "$(git status --porcelain 2>/dev/null)" ]]; then SHA="$SHA-dirty-$(date +%s)"; fi
IMAGE="$REPO:$SHA"

echo "==> Building $IMAGE"
aws ecr get-login-password | docker login --username AWS --password-stdin "${REPO%%/*}"
# :latest is only for bootstrapping Terraform's first task definitions; nothing runs it later.
docker build --platform linux/amd64 -t "$IMAGE" -t "$REPO:latest" .
docker push "$IMAGE"
docker push "$REPO:latest"

[[ "${SKIP_ROLLOUT:-}" == 1 ]] && exit 0

CLUSTER=$(tf cluster)
PREFIX=$(tf task_family_prefix)
NETCONF="awsvpcConfiguration={subnets=[$(tf subnets)],securityGroups=[$(tf app_security_group)],assignPublicIp=ENABLED}"

# Register a new revision of <prefix><role> that runs $IMAGE. Prints its ARN.
register() {
  local spec
  # The fields register-task-definition accepts, taken from the newest revision.
  spec=$(aws ecs describe-task-definition --task-definition "$PREFIX$1" --query 'taskDefinition.{
    family: family, taskRoleArn: taskRoleArn, executionRoleArn: executionRoleArn,
    networkMode: networkMode, requiresCompatibilities: requiresCompatibilities,
    cpu: cpu, memory: memory, runtimePlatform: runtimePlatform,
    containerDefinitions: containerDefinitions}' --output json)
  spec=$(sed -E "s|\"image\": *\"[^\"]*\"|\"image\": \"$IMAGE\"|" <<<"$spec")
  aws ecs register-task-definition --cli-input-json "$spec" \
    --query 'taskDefinition.taskDefinitionArn' --output text | tr -d '\r'
}

echo "==> Registering task definitions for $SHA"
MIGRATE_TD=$(register migrate)
WEB_TD=$(register web)
TICK_TD=$(register tick)

echo "==> Running migrations ($MIGRATE_TD)"
TASK=$(aws ecs run-task --cluster "$CLUSTER" --launch-type FARGATE \
  --task-definition "$MIGRATE_TD" \
  --network-configuration "$NETCONF" \
  --query 'tasks[0].taskArn' --output text | tr -d '\r')
aws ecs wait tasks-stopped --cluster "$CLUSTER" --tasks "$TASK"
CODE=$(aws ecs describe-tasks --cluster "$CLUSTER" --tasks "$TASK" \
  --query 'tasks[0].containers[0].exitCode' --output text | tr -d '\r')
if [[ "$CODE" != 0 ]]; then
  echo "Migration failed (exit $CODE). See CloudWatch log group /assassins/migrate." >&2
  exit 1
fi

echo "==> Rolling out web ($WEB_TD) and tick ($TICK_TD)"
aws ecs update-service --cluster "$CLUSTER" --service web --task-definition "$WEB_TD" >/dev/null
aws ecs update-service --cluster "$CLUSTER" --service tick --task-definition "$TICK_TD" >/dev/null
aws ecs wait services-stable --cluster "$CLUSTER" --services web tick
echo "==> Deployed $SHA to $(tf url)"

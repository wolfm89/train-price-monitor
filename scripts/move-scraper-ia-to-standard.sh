#!/usr/bin/env bash
set -euo pipefail

# Copy objects in the scraper data bucket from Standard-IA back to S3 Standard.
# Dry-run by default; pass --apply to copy. --apply refuses a bucket with a
# lifecycle transition.

usage() {
  cat <<'EOF'
Usage: move-scraper-ia-to-standard.sh [--apply]

Copies every STANDARD_IA object in the ScraperStack data bucket to STANDARD in
place (server-side copy, metadata preserved). Without --apply, prints the
inventory and the estimated retrieval cost.

Requires AWS CLI v2, jq and an authenticated AWS profile with
cloudformation:DescribeStacks (unless BUCKET_NAME is set), s3:ListBucket,
s3:GetObject and s3:PutObject on the scraper bucket.

Environment:
  AWS_PROFILE  Required authenticated AWS profile.
  AWS_REGION   Region for CloudFormation and S3 (default: eu-central-1).
  STACK_NAME   Stack exporting ScraperBucketName (default: ScraperStack).
  BUCKET_NAME  Override the bucket name instead of reading the stack output.
EOF
}

APPLY=false
for arg in "$@"; do
  case "$arg" in
    --apply) APPLY=true ;;
    -h | --help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      usage >&2
      exit 1
      ;;
  esac
done

: "${AWS_PROFILE:?Set AWS_PROFILE to an authenticated AWS profile before running this script.}"
AWS_REGION="${AWS_REGION:-eu-central-1}"
STACK_NAME="${STACK_NAME:-ScraperStack}"

for tool in aws jq; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    echo "ERROR: ${tool} is required" >&2
    exit 1
  fi
done

if [[ -z "${BUCKET_NAME:-}" ]]; then
  BUCKET_NAME="$(aws cloudformation describe-stacks --stack-name "$STACK_NAME" --region "$AWS_REGION" \
    --query "Stacks[0].Outputs[?starts_with(OutputKey, 'ScraperBucketName')].OutputValue | [0]" --output text)"
fi
if [[ -z "$BUCKET_NAME" || "$BUCKET_NAME" == "None" ]]; then
  echo "ERROR: Could not resolve the scraper bucket name from ${STACK_NAME}" >&2
  exit 1
fi

aws s3api head-bucket --bucket "$BUCKET_NAME" --region "$AWS_REGION" >/dev/null

if [[ "$APPLY" == true ]]; then
  LIFECYCLE_OUTPUT=""
  if LIFECYCLE_OUTPUT="$(aws s3api get-bucket-lifecycle-configuration --bucket "$BUCKET_NAME" \
    --region "$AWS_REGION" --output json 2>&1)"; then
    if printf '%s' "$LIFECYCLE_OUTPUT" | jq -e '[.Rules[]? | select((.Transitions // []) | length > 0)] | length > 0' >/dev/null; then
      echo "ERROR: ${BUCKET_NAME} has a lifecycle transition. Remove it before copying." >&2
      exit 1
    fi
  elif [[ "$LIFECYCLE_OUTPUT" != *NoSuchLifecycleConfiguration* ]]; then
    echo "ERROR: Could not read the lifecycle configuration for ${BUCKET_NAME}: ${LIFECYCLE_OUTPUT}" >&2
    exit 1
  fi
fi

INVENTORY="$(mktemp)"
trap 'rm -f "$INVENTORY"' EXIT

# JSON distinguishes an empty bucket (Contents absent) from a list.
aws s3api list-objects-v2 --bucket "$BUCKET_NAME" --region "$AWS_REGION" --output json >"$INVENTORY"

OBJECT_COUNT="$(jq -r '[((.Contents // [])[]) | select(.StorageClass == "STANDARD_IA")] | length' "$INVENTORY")"
TOTAL_BYTES="$(jq -r '[((.Contents // [])[]) | select(.StorageClass == "STANDARD_IA") | .Size] | add // 0' "$INVENTORY")"
TOTAL_GB="$(awk -v bytes="$TOTAL_BYTES" 'BEGIN { printf "%.3f", bytes / 1000000000 }')"
EST_RETRIEVAL="$(awk -v gb="$TOTAL_GB" 'BEGIN { printf "%.4f", gb * 0.01 }')"

echo "Bucket: ${BUCKET_NAME}"
echo "Standard-IA objects: ${OBJECT_COUNT}"
echo "Standard-IA size: ${TOTAL_GB} GB"
echo "Estimated one-time retrieval cost at \$0.01/GB: \$${EST_RETRIEVAL}"
if [[ "$OBJECT_COUNT" -eq 0 ]]; then
  echo "Nothing to move."
  exit 0
fi

if [[ "$APPLY" != true ]]; then
  echo "Dry run only. Re-run with --apply to copy."
  exit 0
fi

copied=0
while IFS= read -r -d '' key; do
  aws s3 cp "s3://${BUCKET_NAME}/${key}" "s3://${BUCKET_NAME}/${key}" \
    --region "$AWS_REGION" --storage-class STANDARD --metadata-directive COPY --only-show-errors
  copied=$((copied + 1))
  echo "Copied ${copied}/${OBJECT_COUNT}: ${key}"
done < <(jq -j '(.Contents // [])[] | select(.StorageClass == "STANDARD_IA") | .Key, "\u0000"' "$INVENTORY")

REMAINING="$(aws s3api list-objects-v2 --bucket "$BUCKET_NAME" --region "$AWS_REGION" --output json \
  | jq -r '[((.Contents // [])[]) | select(.StorageClass == "STANDARD_IA")] | length')"
echo "Copied ${copied} objects. Remaining Standard-IA objects: ${REMAINING}"
if [[ "$REMAINING" -ne 0 ]]; then
  echo "ERROR: ${REMAINING} Standard-IA objects remain" >&2
  exit 1
fi

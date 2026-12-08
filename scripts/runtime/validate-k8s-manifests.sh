#!/usr/bin/env bash
set -u
set -o pipefail

if ! command -v kubectl >/dev/null 2>&1; then
  echo "kubectl is not installed"
  exit 1
fi

# Render the base and production overlays locally. This catches broken
# kustomization references and patch targets without requiring a cluster.
kubectl kustomize infrastructure/kubernetes >/dev/null
kubectl kustomize infrastructure/kubernetes/production >/dev/null

echo "Kubernetes overlays render cleanly"

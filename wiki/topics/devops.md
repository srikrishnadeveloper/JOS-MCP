---
title: DevOps
aliases: [docker, kubernetes, deployment, infra]
tags: [topic, devops, demo]
created: 2026-06-08
updated: 2026-06-08
---

# DevOps

Fictional demo notes on how [[profile|Alex Dev]] runs deployments — replace with your own when you fork Wiki Brain.

## Docker

- One compose file per project, never a shared mega-compose (see [[personal/preferences|Preferences]])
- Multi-stage builds for anything shipped — the build toolchain never reaches the runtime image
- Named volumes for databases; bind mounts only for config that must be editable live

## Kubernetes

- Minikube locally for learning; managed clusters for anything real
- Prefers boring primitives (Deployments + Services) over service meshes until scaling forces otherwise
- Health endpoints on everything — a container without a liveness probe is a container waiting to hang

## CI/CD

- GitHub Actions for everything public; the pipeline must be reproducible locally before it earns a workflow file
- Deploy gates: tests green, then build, then deploy — never the reverse

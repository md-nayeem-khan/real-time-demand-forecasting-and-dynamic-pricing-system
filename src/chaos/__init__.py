"""Chaos engineering (issue #21): fault injection, steady-state probes and drill reports.

Local drills run against the Docker Compose stack (``python -m src.chaos.runner``); the same
experiments run on Kubernetes as LitmusChaos ChaosEngines (``deployments/kubernetes/chaos``).
See docs/chaos-engineering.md.
"""

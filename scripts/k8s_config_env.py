#!/usr/bin/env python3
"""Prints the API's settings from a built overlay (its ibn-sina-config ConfigMap) as an env file, so
`ibn-sina check-config` can judge an overlay before it is applied:  kustomize build ... | python3 this > env"""

import sys

import yaml

for doc in yaml.safe_load_all(sys.stdin):
    if doc and doc.get("kind") == "ConfigMap" and doc["metadata"]["name"] == "ibn-sina-config":
        for key, value in doc["data"].items():
            print(f"{key}={value}")

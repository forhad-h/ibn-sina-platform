# Kubernetes

Two ways to run Ibn Sina on Kubernetes, built from the same design: kustomize overlays in `deploy/k8s`
(`kubectl apply -k`) and a Helm chart in `deploy/helm/ibn-sina` (see "Helm" below). The Docker Compose overlay
(docs/deploy.md) stays the single-host reference; these are for clusters, several API replicas and GPU nodes.

```
deploy/k8s/
  base/                     API Deployment, Service, Ingress, HPA, PodDisruptionBudget, NetworkPolicy, settings
  overlays/dev/             + Postgres (pgvector) in the cluster, sign-in off, development passwords
  overlays/production/      your Postgres, OIDC (Keycloak), TLS, 3+ replicas, outbound traffic narrowed
  overlays/production-gpu/  production + Llama 3.3 70B on vLLM + Llama Guard 3, air-gap mode on
  components/vllm/          the 70B model on 2 GPUs (add to any overlay)
  components/llama-guard/   the safety classifier on 1 GPU
```

## What the base sets up

* **API pods** run the image as uid 1000 with a read-only root filesystem, no privileges and no service account
  token (the namespace enforces the `restricted` Pod Security level). `/tmp` and the model cache are small
  `emptyDir` volumes.
* **Probes:** `startupProbe` and `livenessProbe` on `/api/health` (the process is up), `readinessProbe` on
  `/api/ready`, which answers 503 while the database doesn't, so a pod that loses Postgres stops getting traffic.
* **Several replicas share one database.** Briefing files go to Postgres (`IBN_SINA_ARTIFACT_STORE=postgres`), not
  to a pod's disk, so any replica serves a briefing another rendered. Every replica mounts the same signing key
  (Secret `ibn-sina-signing-key`), so any replica verifies any briefing. Schema creation at start-up is
  serialised by a database lock, and the briefing scheduler hands each due run to one replica.
* **Scaling:** one uvicorn worker per pod (`WEB_CONCURRENCY=1`) and a HorizontalPodAutoscaler on CPU (2 to 8;
  the load test found the API CPU-bound). Needs metrics-server. A PodDisruptionBudget keeps one pod (production:
  two) during node drains; rolling updates add a pod before removing one.
* **Ingress:** TLS at the ingress controller; for ingress-nginx the read timeout is raised and buffering is off so
  the research assistant's streamed answers come through.
* **NetworkPolicy:** only port 8000 reaches the API; the dev Postgres takes connections from the API pods only. The
  production overlay also limits outbound traffic to DNS and private addresses on the database, Keycloak, model
  server and Collector ports.

## Trying it on a local cluster

```sh
docker build -f services/api/Dockerfile -t ibn-sina-api:dev .
kind create cluster --name ibn-sina && kind load docker-image ibn-sina-api:dev --name ibn-sina
scripts/k8s-dev-secrets.sh                      # a development signing key, shared by the replicas
kubectl apply -k deploy/k8s/overlays/dev
kubectl -n ibn-sina rollout status deployment/ibn-sina-api
kubectl -n ibn-sina exec deploy/ibn-sina-api -- ibn-sina ingest samples
kubectl -n ibn-sina port-forward svc/ibn-sina-api 8000:80   # http://localhost:8000
```

`scripts/k8s_smoke.sh` checks such a deployment end to end; CI runs it on kind on every change.

## Production

1. Postgres 16 with pgvector, reachable from the cluster (a managed service or an operator).
2. Secrets, created in the `ibn-sina` namespace (never committed):
   `ibn-sina-secrets` with `IBN_SINA_DATABASE_URL` and `IBN_SINA_BRIEFING_SIGNING_PASSWORD`;
   `ibn-sina-signing-key` with your organisation's `signer.p12`; `ibn-sina-tls` for the ingress.
   The commands are at the top of `overlays/production/kustomization.yaml`.
3. In `overlays/production/kustomization.yaml`, set the host name, the OIDC issuer, the Collector address and the
   image (built from services/api/Dockerfile and pushed to your registry, pinned to a version).
4. Check the settings before applying: `kustomize build deploy/k8s/overlays/production | python3
   scripts/k8s_config_env.py > prod.env`, then run `ibn-sina check-config` with that env file and your secrets. The
   API refuses to start in production while a setting is a development default, so a mistake shows up as pods
   that don't become ready; `kubectl logs` names the setting.
5. `kubectl apply -k deploy/k8s/overlays/production`.

For an air-gapped site with its own GPUs use `overlays/production-gpu`: it adds Llama 3.3 70B on vLLM for answers
and the research assistant, Llama Guard 3 for the safety check, and turns on air-gap mode (every model, identity
and telemetry address must be private; in-cluster names like `*.svc.cluster.local` are). Fill the two weight
volumes (`ibn-sina-model-weights`, `ibn-sina-guard-weights`) with the Hugging Face cache once; the pods run with
`HF_HUB_OFFLINE=1`. The 70B model is set for 2 GPUs with 80 GB each, as in docker-compose.yml.

## Helm

```sh
scripts/k8s-dev-secrets.sh                                    # trial: a shared development signing key
helm install ibn-sina deploy/helm/ibn-sina -n ibn-sina --set image.tag=dev --set secrets.signingPassword=ibn-sina-dev

# production (create ibn-sina-secrets, ibn-sina-signing-key and ibn-sina-tls first, as above)
helm install ibn-sina deploy/helm/ibn-sina -n ibn-sina -f deploy/helm/ibn-sina/values-production.yaml
# air-gapped with GPUs: add  -f deploy/helm/ibn-sina/values-gpu.yaml
```

The chart makes the same objects as the overlays (API Deployment, Service, HPA, PodDisruptionBudget,
NetworkPolicies, optional Ingress, Postgres, vLLM and Llama Guard) with the same security settings. `values.yaml`
documents every value: `auth.mode` and `auth.oidc.*`, `airGap`, `telemetry.otlpEndpoint`, `config` for any other
non-secret setting, `secrets.existingSecret` for your own Secret, `postgresql.enabled` for the in-cluster database,
`vllm.enabled` and `llamaGuard.enabled`, `networkPolicy.egress.enabled`, and `backup.enabled` for a nightly
`pg_dump` (docs/backup.md). A config change rolls the pods (the
Deployment carries a checksum of its ConfigMap); model weight volumes are kept on uninstall. Name the release
`ibn-sina` to get the object names used throughout this guide (`ibn-sina-api`, `ibn-sina-db`).

### A replicated database

Where a managed Postgres isn't an option, the chart can run a replicated one instead of the single `ibn-sina-db`:
one primary and two standbys on different machines, synchronous replication (a commit waits for a standby, so
losing the primary loses no committed write) and automatic failover, run by the
[CloudNativePG](https://cloudnative-pg.io) operator. Install the operator once per cluster, then add
`values-replicated-db.yaml`:

```sh
kubectl apply --server-side -f \
  https://raw.githubusercontent.com/cloudnative-pg/cloudnative-pg/release-1.30/releases/cnpg-1.30.3.yaml
helm install ibn-sina deploy/helm/ibn-sina -n ibn-sina -f deploy/helm/ibn-sina/values-replicated-db.yaml \
  --set image.tag=dev --set secrets.signingPassword=ibn-sina-dev
```

The API connects through the operator's read-write Service, `ibn-sina-pg-rw`, which always points at the primary,
and checks each pooled connection before using it, so after a failover the old connections are replaced instead
of failing requests. With production values, create a `kubernetes.io/basic-auth` Secret for the app user, pass it
as `replicatedPostgresql.existingSecret`, and point `IBN_SINA_DATABASE_URL` in `ibn-sina-secrets` at
`ibn-sina-pg-rw`. `replicatedPostgresql.antiAffinity: required` refuses to put two instances on one machine
(needs as many machines as instances). The nightly backup job works unchanged, since it uses the same address.

#### Continuous backups to object storage, and rebuilding from them

With `replicatedPostgresql.objectStore` on, the database sends a base backup to an S3-compatible bucket every night
and every transaction log as it fills, so it can be rebuilt up to the last few seconds, in another cluster if this
one is lost. It uses CloudNativePG's Barman Cloud plugin, which needs cert-manager:

```sh
kubectl apply -f https://github.com/cert-manager/cert-manager/releases/download/v1.22.0/cert-manager.yaml
kubectl apply -f https://github.com/cloudnative-pg/plugin-barman-cloud/releases/download/v0.16.0/manifest.yaml
kubectl -n ibn-sina create secret generic ibn-sina-s3 --from-literal=ACCESS_KEY_ID=... --from-literal=ACCESS_SECRET_KEY=...
helm upgrade --install ibn-sina deploy/helm/ibn-sina -n ibn-sina -f deploy/helm/ibn-sina/values-replicated-db.yaml \
  --set replicatedPostgresql.objectStore.enabled=true \
  --set replicatedPostgresql.objectStore.destinationPath=s3://my-bucket/ibn-sina/ \
  --set replicatedPostgresql.objectStore.s3Secret=ibn-sina-s3      # plus endpointURL for a store that isn't AWS
```

Leave `s3Secret` empty to use the pod's cloud role instead of keys. Backups older than `retention` (30 days) are
deleted. To rebuild on a new cluster, install the same way with `replicatedPostgresql.restore.enabled=true`,
`restore.serverName` set to the old database's name (`ibn-sina-pg` unless you changed `objectStore.serverName`), and
a new `objectStore.serverName` so the new database doesn't write over the archive it reads. `restore.targetTime`
stops the replay at a point in time, for example just before a bad change.

## Only signed images

A cluster can be made to run Ibn Sina's own image only when this repository's workflows signed it and attested
its SBOM. `deploy/helm/image-policy` is a Kyverno ClusterPolicy that checks the Sigstore keyless signature at
admission and pins each admitted pod to the digest it verified, so a tag that has been moved since cannot slip
through. Install Kyverno, then the policy:

```
helm upgrade --install kyverno oci://ghcr.io/kyverno/charts/kyverno -n kyverno --create-namespace
helm upgrade --install image-policy deploy/helm/image-policy
```

`values.yaml` names the images it covers (`ghcr.io/forhad-h/ibn-sina-api*`). Everything the deployment runs
beside the API, such as Postgres, Keycloak, vLLM, Caddy and the object store, comes from other people and is left
untouched; the policy never blocks them. `failureAction: Audit` reports instead of refusing, for a first run.
Kyverno reaches Rekor and Fulcio over the network, so an air-gapped cluster should verify the image before it is
carried across (docs/deploy.md) rather than rely on this policy.

## Tested

CI (`kubernetes` job): the chart passes `helm lint --strict` and its rendered output passes kubeconform with
the trial, production and GPU values; every overlay builds and passes `kubeconform -strict` against Kubernetes 1.31; both
production overlays pass `ibn-sina check-config` in the real image; and the dev overlay is deployed on a kind
cluster and checked by `scripts/k8s_smoke.sh`: two API replicas ready, running as uid 1000 with a read-only root
filesystem; ready and healthy through the Service; samples ingested and a cited answer; a signed briefing rendered
by one replica that each replica downloads and verifies; and a rolling restart after which the documents are still
there. The job then removes that deployment, installs the Helm chart instead and runs the same checks on it.

CI's `image-policy` job puts the admission policy on a kind cluster of its own with a registry on the kind
network: an image this workflow signed runs and its pod is pinned to the verified digest, an unsigned copy of the
same image is refused by the policy, and an image the policy does not cover still runs. The
haytham-platform and majid-platform builds run the same check on theirs.

The kind cluster has a control plane and three worker machines in two zones, two in zone-a and one in zone-b
(`deploy/kind/multi-node.yaml`), so spreading over machines alone could leave every replica in zone-a. After
installing the chart, `scripts/k8s_spread_drill.sh` checks the API's replicas run on different machines and in
both zones, then empties (drains) the
machine with an API replica but not the database while ten analysts keep asking questions from a pod on the other
machine. The PodDisruptionBudget must allow the eviction without the API going down, the replica must come back
ready elsewhere, at least 99% of requests must succeed, and once the machine returns the API must spread out again
over machines and zones.

The spread rules: across machines it is a rule (`DoNotSchedule`) that counts each rollout's replicas among
themselves and leaves out machines the API can't run on; across zones (`topology.kubernetes.io/zone`) it is a
preference, because with a rule machines without a zone label couldn't take replicas at all. Where every machine
has a zone, set `zoneSpread.whenUnsatisfiable=DoNotSchedule` (Helm) to make it a rule too.

At the end of the job `scripts/k8s_zone_outage_drill.sh` switches off a whole zone (stops the kind machines in
the zone that runs an API replica but not the database) while ten analysts keep asking from the database's
machine. At least 90% of their requests must succeed across the outage, the lost replicas must be replaced and
ready in the surviving zone (API replicas wait `nodeFailure.tolerationSeconds`, 60 by default, on a machine that
stopped answering, instead of Kubernetes' five minutes), every request must succeed once it has recovered, and the
zone is switched back on. The database is a single replica in this job, so losing its zone takes the API down
until it returns; production should use a managed or replicated Postgres.

CI's `kubernetes-db` job installs the chart with the replicated database on a kind cluster with three workers,
runs the same end-to-end check, then `scripts/k8s_db_failover_drill.sh`: it checks three instances on three
machines, a synchronous standby and pgvector, writes a marker row, and crashes the primary while ten analysts keep
asking. A standby must be promoted within two minutes, the marker row must be on it, at least 90% of requests must
succeed across the failover and every request afterwards, and the old primary must rejoin as a standby.
Before that the job takes a backup from the backup CronJob and restores it into a fresh database as the app user
(`scripts/k8s_restore_drill.sh`, which works with either database; restoring as a non-superuser is what a managed
database allows). After it, `scripts/k8s_db_machine_loss_drill.sh` switches off the primary's whole machine while
analysts ask from another one: a standby must be promoted within four minutes (Kubernetes first has to notice the
machine is gone), the marker row must survive, every request must succeed once it has failed over with the machine
still off, and when the machine comes back its instance must rejoin as a standby.
Last, `scripts/k8s_db_object_store_drill.sh` checks the object storage backups against an in-cluster RustFS bucket
(`deploy/kind/rustfs.yaml`): logs must be archiving, a base backup must finish, and a marker row written after it
must reach the archive. Then a second install in a new namespace rebuilds its database from the bucket alone. It must
have the same documents, chunks, briefings, briefing files and audit records, the marker row (replayed from the
logs, not the base backup), an audit chain that verifies through its API, and it must archive its own logs. The
drill then makes a "bad change" (deletes the marker row and writes another) and rebuilds a third install with
`restore.targetTime` set to a moment before it: that one must have the marker row and not the bad change, while the
rebuild to the latest point has the bad change.

Last, `scripts/k8s_autoscale_drill.sh` checks the autoscaler on the Helm install: it adds metrics-server to kind,
waits until the HPA reads the API's CPU, runs Ibn Sina's own load test from a pod inside the cluster against the
Service (120 analysts for four minutes, one-second pauses), and checks that the HPA asked for more than its
minimum, that the added replicas became ready and answered questions, and that at least 99% of requests
succeeded while it scaled. With the load gone it waits out the five-minute scale-down window and checks the HPA
returns to its minimum (not sooner than the window) and the API still answers. The drill prints CPU and replica
counts as it goes and the HPA's events.
Then `scripts/k8s_egress_drill.sh` checks the egress policy on kind, whose network plugin enforces NetworkPolicy:
from an API pod the internet is reachable, `helm upgrade --set networkPolicy.egress.enabled=true` turns the policy
on, and then the internet is blocked while DNS, the database and the Service (a cited answer) still work.

## Not tested yet

The production overlays have not run on a real cluster (no ingress controller, Keycloak or managed Postgres in
CI), the replicated database has lost its primary pod and its primary's machine on kind (not a cloud zone), its
object storage backups have been checked against RustFS (not AWS S3, Google Cloud Storage or Azure, or with a cloud
role instead of keys), scaling and zones have been seen only on kind, with zones as node labels (not with the cluster autoscaler adding
nodes, or a cloud zone failing, which can differ from switched-off machines), the egress policy has been checked with kind's network plugin, Calico and
Cilium (CI's `kubernetes-cni` job) but not a cloud provider's own plugin, and the GPU components have never started
(no GPUs). The admission policy has been proven on kind against an image CI signed, not against a real registry
deploy with Kyverno reading signatures over the internet. The chart is not
published to a chart repository; install it from the repository.

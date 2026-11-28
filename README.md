# Agent Gateway for GKE demo

This repo runs an e-commerce support demo on GKE and Cloud Run, with Agent Gateway for GKE on the ingress and egress paths. It holds the apps, the manifests, and two scripts that test the gateway policies.

- **Egress Agent Gateway** `agw-demo-egress` runs on Secure Web Proxy. It checks outbound calls from the `agents` namespace with Identity-Aware Proxy (IAP), IAM Unified Access Policies (UAP), and Model Armor.
- **Ingress Agent Gateway** `agw-demo-ingress` runs on a regional external Application Load Balancer. It checks inbound MCP calls with `GCPAuthzPolicy` and Model Armor.

> [!NOTE]
> As of November 2026, Agent Gateway for GKE is in Preview and supports `us-central1` and `europe-west1`.

## Architecture

![Architecture of the Agent Gateway for GKE demo](images/agent-gateway-architecture.jpg)

Solid blue arrows show request paths. Their numbers match this table:

| Path | Route | Gateway controls | Tests |
|---|---|---|---|
| 1 | External client to `orders-mcp` on GKE, through `agw-demo-ingress` | `GCPAuthzPolicy` allows `tools/list` and `get_order_status`. Model Armor screens requests and responses | Ingress checks A to F |
| 2 | `support-agent` to Vertex AI | Secure Web Proxy inspects TLS. The host sits outside the IAP match list | Egress check 6 |
| 3 | `support-agent` to `agw-orders-mcp` | IAP and UAP decide per MCP tool. Model Armor screens requests and responses | Egress checks 4, 5, and 7 to 9 |
| 4 | `support-agent` and `plain-client` to `agw-shipping-agent` | IAP and UAP decide per caller identity | Egress checks 1 and 2 |
| 5 | `support-agent` to `agw-unregistered-svc` | IAP denies a host with no Agent Registry entry | Egress check 3 |

Egress checks 10 and 11 run the ADK agent, which calls Gemini on path 2 and its tools on paths 3 and 4.

Paths 2 to 5 leave the `agents` namespace through `gke-ambient-proxy`. `GCPEgressPolicy` redirects outbound traffic from the namespace to that node-level DaemonSet, which tunnels it over mTLS to Secure Web Proxy. `agw-demo-egress` runs its checks there, so the Pods need no proxy sidecar. The policy excludes cluster-internal ranges (`10.0.0.0/8` and the Service range), and a Pod-to-Service call inside the cluster skips the gateway. For that reason the egress targets run on Cloud Run.

Dashed arrows show calls that a gateway makes while it handles a request: red for policy, green for telemetry. Their letters are unrelated to checks A to F in `scripts/test-ingress.sh`.

| Label | Call |
|---|---|
| A | Both gateways send payloads to Model Armor template `agw-demo-safety`. On egress, the binding matches the `agw-orders-mcp` host |
| B | `agw-demo-egress` asks IAP to authorize calls to the three Cloud Run hosts. IAP evaluates the access policy `agw-demo-uap` |
| C | IAP looks up the destination in Agent Registry. The policy conditions use its resource type, MCP method, and tool name |
| D | Both gateways report to Google Cloud Observability. See [Logs and telemetry](#logs-and-telemetry) |

Setup deploys six workloads:

| Workload | Platform | Role |
|---|---|---|
| `orders-mcp` | GKE, `agents` namespace | FastMCP server behind `agw-demo-ingress` |
| `support-agent` | GKE, `agents` namespace | Google ADK agent with an Agent Identity. Its Pod has a `curl` container for raw egress checks |
| `plain-client` | GKE, `agents` namespace | `curl` Pod without an Agent Identity |
| `agw-orders-mcp` | Cloud Run | External MCP server, in Agent Registry as `MCP_SERVER` |
| `agw-shipping-agent` | Cloud Run | External A2A agent, in Agent Registry as `AGENT` |
| `agw-unregistered-svc` | Cloud Run | External service with no Agent Registry entry |

See [apps/README.md](apps/README.md) for the three services and their local development commands.

## Prerequisites

- `gcloud`, `kubectl`, `curl`, `bash`, `uuidgen`, and `/usr/bin/openssl` on your workstation.
- A Google Cloud project, its project number, and the ID of its organization.
- IAM Owner on the project, or admin roles that cover GKE, IAM Access Policies, Network Services, Network Security, Private CA, Certificate Manager, Model Armor, and Agent Registry.

Run the commands in this README from the repository root.

## Set up

### 1. Configure `.env` and render the manifests

```bash
cp .env.example .env
# Edit .env with your PROJECT_ID, PROJECT_NUMBER, and ORG_ID, then load it:
source scripts/env.sh
```

Set `PROJECT_ID`, `PROJECT_NUMBER`, and `ORG_ID` yourself. The other variables have defaults:

| Variable | Default |
|---|---|
| `REGION` | `us-central1` (the other choice is `europe-west1`) |
| `CLUSTER_NAME` | `agw-gke-demo` |
| `SERVICES_CIDR` | `34.118.224.0/20` |
| `AR_REPO` | `agw-demo` |
| `IMAGE_TAG` | `v1` |

[scripts/env.sh](scripts/env.sh) exports these variables along with `KUBE_CONTEXT`, `RENDERED_DIR`, and the hostnames and URLs of the three Cloud Run services. It writes the derived values back to `.env`, then renders the templates in [manifests/](manifests/) and [manifests/gcp/](manifests/gcp/) into `.rendered/manifests/`. The setup commands read these variables, so source the script again in each new shell.

> [!NOTE]
> Pick a `CLUSTER_NAME` that no deleted cluster in the project has used. App Hub GKE discovery stops registering workloads on a cluster that reuses a deleted cluster's name.

### 2. Provision the network, certificates, and Egress Agent Gateway

Enable the APIs.

```bash
gcloud services enable \
    agentregistry.googleapis.com \
    aiplatform.googleapis.com \
    artifactregistry.googleapis.com \
    certificatemanager.googleapis.com \
    cloudbuild.googleapis.com \
    cloudtrace.googleapis.com \
    container.googleapis.com \
    gkehub.googleapis.com \
    iap.googleapis.com \
    modelarmor.googleapis.com \
    networksecurity.googleapis.com \
    networkservices.googleapis.com \
    privateca.googleapis.com \
    run.googleapis.com \
    serviceextensions.googleapis.com \
    trafficdirector.googleapis.com \
    --project="${PROJECT_ID}"
```

Create the VPC, the GKE subnet, the proxy-only subnet, Cloud Router, and Cloud NAT.

```bash
gcloud compute networks create agw-demo-vpc --subnet-mode=custom --project="${PROJECT_ID}"
gcloud compute networks subnets create agw-demo-gkesubnet --network=agw-demo-vpc --region="${REGION}" \
    --range=10.64.0.0/20 --project="${PROJECT_ID}"
gcloud compute networks subnets create agw-demo-proxy-only --purpose=REGIONAL_MANAGED_PROXY --role=ACTIVE \
    --region="${REGION}" --network=agw-demo-vpc --range=10.64.16.0/24 --project="${PROJECT_ID}"
gcloud compute routers create agw-demo-router --network=agw-demo-vpc --region="${REGION}" \
    --project="${PROJECT_ID}"
gcloud compute routers nats create agw-demo-nat --router=agw-demo-router --region="${REGION}" \
    --nat-all-subnet-ip-ranges --auto-allocate-nat-external-ips --project="${PROJECT_ID}"
```

Generate self-signed TLS certificates for the ingress gateway and Secure Web Proxy, then upload both to Certificate Manager.

```bash
mkdir -p certs
/usr/bin/openssl req -x509 -newkey rsa:2048 -nodes -keyout certs/ingress.key -out certs/ingress.crt \
    -days 365 -subj "/CN=agent.agw-demo.example.com" -addext "subjectAltName=DNS:agent.agw-demo.example.com"
/usr/bin/openssl req -x509 -newkey rsa:2048 -nodes -keyout certs/swp.key -out certs/swp.crt \
    -days 365 -subj "/CN=swp.agw-demo.internal" -addext "subjectAltName=DNS:swp.agw-demo.internal"
gcloud certificate-manager certificates create agw-demo-ingress-cert --location="${REGION}" \
    --certificate-file=certs/ingress.crt --private-key-file=certs/ingress.key --project="${PROJECT_ID}"
gcloud certificate-manager certificates create agw-demo-swp-cert --location="${REGION}" \
    --certificate-file=certs/swp.crt --private-key-file=certs/swp.key --project="${PROJECT_ID}"
```

Secure Web Proxy re-signs certificates during TLS inspection and needs a Private CA for that. Create the CA pool and root CA, grant the Network Security service agent access, download `certs/swp-ca.pem`, and source `scripts/env.sh` again so it renders `trust-config.yaml`.

```bash
gcloud privateca pools create agw-demo-ca-pool --location="${REGION}" --tier=devops --project="${PROJECT_ID}"
gcloud privateca roots create agw-demo-root-ca --pool=agw-demo-ca-pool --location="${REGION}" \
    --subject="CN=agw-demo-swp-ca, O=AGW Demo" --key-algorithm=rsa-pkcs1-4096-sha256 --max-chain-length=1 \
    --auto-enable --project="${PROJECT_ID}"
gcloud beta services identity create --service=networksecurity.googleapis.com --project="${PROJECT_ID}"
gcloud privateca pools add-iam-policy-binding agw-demo-ca-pool --location="${REGION}" \
    --member="serviceAccount:service-${PROJECT_NUMBER}@gcp-sa-networksecurity.iam.gserviceaccount.com" \
    --role=roles/privateca.certificateManager --project="${PROJECT_ID}"
gcloud privateca pools get-ca-certs agw-demo-ca-pool --location="${REGION}" \
    --output-file=certs/swp-ca.pem --project="${PROJECT_ID}"
source scripts/env.sh
```

Import the TLS inspection policy, the trust config, the Secure Web Proxy policy and its rule, and the server TLS policy.

```bash
gcloud network-security tls-inspection-policies import agw-demo-tls-inspection --location="${REGION}" \
    --source="${RENDERED_DIR}/gcp/tls-inspection.yaml" --project="${PROJECT_ID}"
gcloud certificate-manager trust-configs import agw-demo-trust-config --location="${REGION}" \
    --source="${RENDERED_DIR}/gcp/trust-config.yaml" --project="${PROJECT_ID}"
gcloud network-security gateway-security-policies import agw-demo-swp-policy --location="${REGION}" \
    --source="${RENDERED_DIR}/gcp/swp-policy.yaml" --project="${PROJECT_ID}"
gcloud network-security gateway-security-policies rules import allow-all --gateway-security-policy=agw-demo-swp-policy \
    --location="${REGION}" --source="${RENDERED_DIR}/gcp/swp-rule.yaml" --project="${PROJECT_ID}"
gcloud network-security server-tls-policies import agw-demo-swp-server-tls --location="${REGION}" \
    --source="${RENDERED_DIR}/gcp/server-tls.yaml" --project="${PROJECT_ID}"
```

Create Secure Web Proxy `agw-demo-swp` and attach Egress Agent Gateway `agw-demo-egress` to it.

```bash
gcloud network-services gateways import agw-demo-swp --source="${RENDERED_DIR}/gcp/swp.yaml" \
    --location="${REGION}" --project="${PROJECT_ID}"
gcloud beta network-services agent-gateways import agw-demo-egress \
    --source="${RENDERED_DIR}/gcp/egress-agent-gateway.yaml" \
    --location="${REGION}" --project="${PROJECT_ID}"
```

Create the Model Armor template `agw-demo-safety`, grant roles to the Service Extensions and Agent Gateway service agents, and bind IAP and Model Armor to `agw-demo-egress`.

```bash
gcloud beta services identity create --service=networkservices.googleapis.com --project="${PROJECT_ID}"
gcloud model-armor templates create agw-demo-safety --location="${REGION}" \
    --basic-config-filter-enforcement=enabled \
    --pi-and-jailbreak-filter-settings-enforcement=enabled \
    --pi-and-jailbreak-filter-settings-confidence-level=MEDIUM_AND_ABOVE --project="${PROJECT_ID}"
gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
    --member="serviceAccount:service-${PROJECT_NUMBER}@gcp-sa-dep.iam.gserviceaccount.com" \
    --role="roles/modelarmor.calloutUser" --condition=None
gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
    --member="serviceAccount:service-${PROJECT_NUMBER}@gcp-sa-dep.iam.gserviceaccount.com" \
    --role="roles/serviceusage.serviceUsageConsumer" --condition=None
gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
    --member="serviceAccount:service-${PROJECT_NUMBER}@gcp-sa-dep.iam.gserviceaccount.com" \
    --role="roles/modelarmor.user" --condition=None
gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
    --member="serviceAccount:service-${PROJECT_NUMBER}@gcp-sa-agentgateway.iam.gserviceaccount.com" \
    --role="roles/cloudtrace.agent" --condition=None
gcloud beta service-extensions extension-bindings import agw-demo-egress-iap \
    --source="${RENDERED_DIR}/gcp/iap-binding.yaml" \
    --location="${REGION}" --project="${PROJECT_ID}"
gcloud beta service-extensions extension-bindings create agw-demo-egress-model-armor --location="${REGION}" \
    --project="${PROJECT_ID}" --producer-extension="modelarmor.${REGION}.rep.googleapis.com" \
    --target-resources="//networkservices.googleapis.com/projects/${PROJECT_ID}/locations/${REGION}/agentGateways/agw-demo-egress" \
    --fail-open --match-conditions="${RENDERED_DIR}/gcp/model-armor-match.yaml" \
    --producer-metadata=model_armor_settings="[{\"request_template_id\":\"projects/${PROJECT_ID}/locations/${REGION}/templates/agw-demo-safety\",\"response_template_id\":\"projects/${PROJECT_ID}/locations/${REGION}/templates/agw-demo-safety\"}]"
```

Register the targets in Agent Registry, create and bind the access policy `agw-demo-uap`, and turn on Cloud Trace and Log Analytics.

```bash
gcloud agent-registry services create agw-demo-orders-mcp --project="${PROJECT_ID}" \
    --location="${REGION}" --display-name="Orders MCP server (agw-demo)" --mcp-server-spec-type=tool-spec \
    --mcp-server-spec-content="${RENDERED_DIR}/gcp/orders-toolspec.json" \
    --interfaces=url=https://agent.agw-demo.example.com/,protocolBinding=jsonrpc
gcloud agent-registry services create agw-demo-external-orders-mcp --project="${PROJECT_ID}" \
    --location="${REGION}" --display-name="External Orders MCP (agw-demo)" --mcp-server-spec-type=tool-spec \
    --mcp-server-spec-content="${RENDERED_DIR}/gcp/orders-toolspec.json" \
    --interfaces=url="${ORDERS_MCP_URL}",protocolBinding=jsonrpc
gcloud agent-registry services create agw-demo-shipping-agent --project="${PROJECT_ID}" \
    --location="${REGION}" --display-name="Shipping Agent (agw-demo)" --agent-spec-type=a2a-agent-card \
    --agent-spec-content="${RENDERED_DIR}/gcp/shipping-agent-card.json"
gcloud iam access-policies create agw-demo-uap --location=global \
    --display-name="AGW Demo Egress UAP" --details-rules="${RENDERED_DIR}/gcp/uap-rules.json" \
    --project="${PROJECT_ID}"
gcloud iam policy-bindings create agw-demo-uap-binding --location=global --policy-kind=ACCESS \
    --policy="projects/${PROJECT_ID}/locations/global/accessPolicies/agw-demo-uap" \
    --target-resource="//cloudresourcemanager.googleapis.com/projects/${PROJECT_NUMBER}" \
    --project="${PROJECT_ID}"
gcloud beta network-services telemetry-policies import agw-demo-tracing \
    --source="${RENDERED_DIR}/gcp/tracing-policy.yaml" --location="${REGION}" \
    --project="${PROJECT_ID}"
gcloud logging buckets update _Default --location=global --enable-analytics \
    --project="${PROJECT_ID}"
```

> [!NOTE]
> Agent Registry cannot change the spec type of an existing entry. If `agw-demo-shipping-agent` exists from an earlier run with `--agent-spec-type=no-spec`, delete it with the command below and repeat its `create` command.

```bash
gcloud agent-registry services delete agw-demo-shipping-agent --project="${PROJECT_ID}" \
    --location="${REGION}" --quiet
```

### 3. Build the images and deploy the Cloud Run targets

Create the Artifact Registry repository, grant the Compute Engine default service account its build roles, and build the three images with Cloud Build.

```bash
gcloud artifacts repositories create "${AR_REPO}" --repository-format=docker --location="${REGION}" \
    --description="Agent Gateway for GKE demo images" --project="${PROJECT_ID}"
gcloud artifacts repositories add-iam-policy-binding "${AR_REPO}" --location="${REGION}" \
    --member="serviceAccount:${PROJECT_NUMBER}-compute@developer.gserviceaccount.com" \
    --role="roles/artifactregistry.writer" --project="${PROJECT_ID}"
gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
    --member="serviceAccount:${PROJECT_NUMBER}-compute@developer.gserviceaccount.com" \
    --role="roles/cloudbuild.builds.builder" --condition=None
bash scripts/build-app.sh "${IMAGE_TAG}"
```

To rebuild one image later, add `--app=<orders-mcp|shipping-agent|support-agent>`. Add `--deploy` to apply `01-agent.yaml` and restart `orders-mcp` and `support-agent` on GKE after the build.

Grant `roles/cloudtrace.agent` to the Cloud Run runtime service account, then deploy the three services.

```bash
gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
    --member="serviceAccount:${PROJECT_NUMBER}-compute@developer.gserviceaccount.com" \
    --role="roles/cloudtrace.agent" --condition=None
gcloud run deploy agw-orders-mcp \
    --image="${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/orders-mcp:${IMAGE_TAG}" \
    --region="${REGION}" --platform=managed --port=8080 \
    --min-instances=0 --max-instances=1 --no-invoker-iam-check \
    --set-env-vars="MCP_ALLOWED_HOSTS=${ORDERS_MCP_HOST},OTEL_TO_CLOUD=true,OTEL_EXPORTER_GCP_TRACE_RESOURCE_REGEX=service.name,LOG_FORMAT=json,GOOGLE_CLOUD_PROJECT=${PROJECT_ID}" \
    --project="${PROJECT_ID}" --quiet
gcloud run deploy agw-shipping-agent \
    --image="${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/shipping-agent:${IMAGE_TAG}" \
    --region="${REGION}" --platform=managed --port=8080 \
    --min-instances=0 --max-instances=1 --no-invoker-iam-check \
    --set-env-vars="ENABLE_LEGACY_REST=true,PUBLIC_URL=https://${SHIPPING_AGENT_HOST},OTEL_TO_CLOUD=true,OTEL_EXPORTER_GCP_TRACE_RESOURCE_REGEX=service.name,LOG_FORMAT=json,GOOGLE_CLOUD_PROJECT=${PROJECT_ID}" \
    --project="${PROJECT_ID}" --quiet
gcloud run deploy agw-unregistered-svc \
    --image="${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/shipping-agent:${IMAGE_TAG}" \
    --region="${REGION}" --platform=managed --port=8080 \
    --min-instances=0 --max-instances=1 --no-invoker-iam-check \
    --set-env-vars="PUBLIC_URL=https://${UNREGISTERED_SVC_HOST},OTEL_TO_CLOUD=true,OTEL_EXPORTER_GCP_TRACE_RESOURCE_REGEX=service.name,LOG_FORMAT=json,GOOGLE_CLOUD_PROJECT=${PROJECT_ID}" \
    --project="${PROJECT_ID}" --quiet
```

> [!WARNING]
> `--no-invoker-iam-check` leaves the three `*.run.app` URLs open to the internet. A call that does not pass through `agw-demo-egress` skips IAP, UAP, and Model Armor. Outside a demo, keep the Cloud Run invoker check on and send an identity token.

### 4. Create the GKE cluster and deploy the workloads

Create the cluster with ambient networking, Dataplane V2, fleet registration, and Gateway API, then fetch credentials.

```bash
gcloud beta container clusters create "${CLUSTER_NAME}" --project="${PROJECT_ID}" --location="${REGION}" \
    --machine-type=e2-standard-4 --num-nodes=1 --enable-ambient-networking --enable-dataplane-v2 --enable-fleet \
    --gateway-api=standard --release-channel=rapid --cluster-version=1.37.2-gke.1042000 \
    --workload-pool="${PROJECT_ID}.svc.id.goog" --network=agw-demo-vpc --subnetwork=agw-demo-gkesubnet \
    --enable-ip-alias --enable-private-nodes --shielded-secure-boot --shielded-integrity-monitoring \
    --enable-dns-access --no-enable-ip-access
gcloud container clusters get-credentials "${CLUSTER_NAME}" --location="${REGION}" \
    --dns-endpoint --project="${PROJECT_ID}"
```

Check that the project's Workload Identity pool has `useDefaultSharedCa: true`. Run the update if the field is missing or `false`; it takes about 15 minutes.

```bash
gcloud iam workload-identity-pools describe "${PROJECT_ID}.svc.id.goog" \
    --location=global --project="${PROJECT_ID}" \
    --format="yaml(inlineCertificateIssuanceConfig)"

# Run only if useDefaultSharedCa: true is missing or false above:
gcloud iam workload-identity-pools update "${PROJECT_ID}.svc.id.goog" --location=global \
    --use-default-shared-ca --project="${PROJECT_ID}"
```

Read the cluster's Services CIDR. If it differs from `SERVICES_CIDR` in `.env`, update `.env` and run `source scripts/env.sh` again.

```bash
gcloud container clusters describe "${CLUSTER_NAME}" --location="${REGION}" --project="${PROJECT_ID}" \
    --format="value(ipAllocationPolicy.servicesIpv4Cidr)"
```

Grant `support-agent` access to Vertex AI, and let `support-agent` and `orders-mcp` write spans to Cloud Trace.

```bash
gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
    --member="principal://agents.global.org-${ORG_ID}.system.id.goog/resources/container/projects/${PROJECT_NUMBER}/locations/${REGION}/clusters/${CLUSTER_NAME}/ns/agents/sa/support-agent-sa" \
    --role="roles/aiplatform.user" --condition=None
gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
    --member="principal://agents.global.org-${ORG_ID}.system.id.goog/resources/container/projects/${PROJECT_NUMBER}/locations/${REGION}/clusters/${CLUSTER_NAME}/ns/agents/sa/support-agent-sa" \
    --role="roles/cloudtrace.agent" --condition=None
gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
    --member="principal://agents.global.org-${ORG_ID}.system.id.goog/resources/container/projects/${PROJECT_NUMBER}/locations/${REGION}/clusters/${CLUSTER_NAME}/ns/agents/sa/orders-mcp-sa" \
    --role="roles/cloudtrace.agent" --condition=None
```

Wait until the `gke-ambient-proxy` DaemonSet reports its three Pods ready. Then apply the workloads, the `swp-ca` ConfigMap, the ingress gateway, and the policies.

```bash
kubectl --context="${KUBE_CONTEXT}" get daemonset gke-ambient-proxy -n gke-managed-ambient
kubectl --context="${KUBE_CONTEXT}" apply -f "${RENDERED_DIR}/01-agent.yaml"
kubectl --context="${KUBE_CONTEXT}" -n agents create configmap swp-ca \
    --from-file=swp-ca.pem=certs/swp-ca.pem --dry-run=client -o yaml \
    | kubectl --context="${KUBE_CONTEXT}" apply -f -
kubectl --context="${KUBE_CONTEXT}" apply \
    -f "${RENDERED_DIR}/02-ingress-gateway.yaml" \
    -f "${RENDERED_DIR}/03-agent-gateway.yaml" \
    -f "${RENDERED_DIR}/04-authz-policy.yaml" \
    -f "${RENDERED_DIR}/05-model-armor-binding.yaml" \
    -f "${RENDERED_DIR}/06-swp-backend.yaml" \
    -f "${RENDERED_DIR}/07-egress-policy.yaml"
```

Confirm that `Gateway/agw-demo-ingress` shows `PROGRAMMED: True`, then wait 4 minutes for the load balancer policies to propagate.

```bash
kubectl --context="${KUBE_CONTEXT}" -n agents \
    get gateway,httproute,healthcheckpolicy,gcpagentgateway,gcpauthzpolicy,gcpextensionbinding,gcpbackend,gcpegresspolicy
```

List the Agent Registry entries. The agent list returns `support-agent` from GKE discovery and `shipping-agent` from the registration in step 2. The MCP server list holds the two registrations from step 2 plus the `orders-mcp` entry that GKE discovery adds.

```bash
gcloud agent-registry agents list --location="${REGION}" \
    --project="${PROJECT_ID}" \
    --filter="displayName=support-agent OR displayName:Shipping"
gcloud agent-registry mcp-servers list --location="${REGION}" \
    --project="${PROJECT_ID}"
```

## Run the tests

Both scripts source `scripts/env.sh` themselves, so they run in a fresh shell. Each check prints `HTTP=<status>` under a label that names the expected status. The scripts do not exit with an error on a mismatch, so compare the two values yourself.

### Egress

```bash
bash scripts/test-egress.sh
```

[scripts/test-egress.sh](scripts/test-egress.sh) runs `kubectl exec` into the `curl` containers of `support-agent` and `plain-client`, so your workstation needs access to the cluster. Those Pods trust one CA, the Secure Web Proxy CA at `/etc/swp-ca/swp-ca.pem`. An HTTPS success proves that Secure Web Proxy inspected the connection.

Section 1 lists the containers in each Pod and the issuer of the certificate that `support-agent` receives. Expect no proxy sidecar and the `agw-demo-swp-ca` issuer:

```text
== 1. Sidecar-less mTLS & Secure Web Proxy TLS inspection ==
Pod container lists (no sidecar proxy container)
  POD                             CONTAINERS
  orders-mcp-6c8f7d9b54-4k2lm     orders-mcp
  plain-client-59f958cd66-rtlqt   curl
  support-agent-959b95c95-96gjt   curl,support-agent
Certificate presented to support-agent for https://agw-shipping-agent-123456789012.us-central1.run.app/healthz
  -> *  issuer: O=AGW Demo; CN=agw-demo-swp-ca
```

Sections 2 to 4 run eleven checks:

| Check | Call | Control under test | Expected |
|---|---|---|---|
| 1 | `plain-client` to `agw-shipping-agent`, `GET /shipping/A-1001` | IAP rejects a caller without an Agent Identity | `401`, IAP error code 1200 |
| 2 | `support-agent` to `agw-shipping-agent`, `GET /shipping/A-1001` | UAP allows a registered `AGENT` | `200` with `CloudFreight` tracking |
| 3 | `support-agent` to `agw-unregistered-svc`, `GET /healthz` | IAP denies a host with no Agent Registry entry | `403` |
| 4 | `support-agent` to `agw-orders-mcp`, `tools/call get_order_status` | UAP allows the read-only tool | `200` with order `A-1001` |
| 5 | `support-agent` to `agw-orders-mcp`, `tools/call cancel_order` | UAP denies the destructive tool | `403` |
| 6 | `support-agent` to `aiplatform.googleapis.com` | Host outside the IAP match list | `200` |
| 7 | `get_order_status` with a card number in the arguments | Model Armor sensitive data filter | `403`, `sensitive data not allowed` |
| 8 | `get_order_status` with a prompt injection in the arguments | Model Armor prompt injection filter | `403`, `Security Policy Violation` |
| 9 | `get_order_status` for order `A-1002` | Passes IAP and Model Armor | `200` with order `A-1002` |
| 10 | Agent query: order status and shipping carrier for `A-1001` | ADK agent uses the allowed MCP tool and the A2A agent | `200` with status and tracking number |
| 11 | Agent query: cancel order `A-1001` | UAP blocks `cancel_order` inside the agent run | `200`; the reply reports the `403` |

After check 9 the script prints `Trace ID for Cloud Trace / gateway_requests correlation: <id>`. Keep that ID for the [Traces](#traces) section.

Checks 10 and 11 post to `/agent/query` on `support-agent`, which calls Gemini on Vertex AI. The wording of the reply changes between runs.

### Ingress

```bash
bash scripts/test-ingress.sh
```

[scripts/test-ingress.sh](scripts/test-ingress.sh) reads the address of `Gateway/agw-demo-ingress` with `kubectl`, then sends six requests to `https://agent.agw-demo.example.com` with `curl --resolve`. Run it from a machine that reaches the load balancer, in the checkout that holds `certs/ingress.crt` from setup step 2.

| Check | Request | Control under test | Expected |
|---|---|---|---|
| A | `tools/call get_order_status` for order `A-1001` | `GCPAuthzPolicy` allows the tool | `200` with order `A-1001` |
| B | `get_order_status` with a card number in the arguments | Model Armor request screening | `403`, `sensitive data not allowed` |
| C | `get_order_status` with a prompt injection in the arguments | Model Armor prompt injection filter | `403`, `Security Policy Violation` |
| D | `get_order_status` on `/leak-card`, where the Pod returns a card number | Model Armor response screening | `403`, `sensitive data not allowed` |
| E | `tools/call cancel_order` | Tool missing from the `GCPAuthzPolicy` allow list | `403`, `RBAC: access denied` |
| F | `tools/list` | `GCPAuthzPolicy` allows the method | `200` with both tools |

## Logs and telemetry

Setup turns on three sources. The telemetry policy `agw-demo-tracing` samples 100% of requests on `agw-demo-egress` for Cloud Trace. The apps export OpenTelemetry spans (`OTEL_TO_CLOUD=true`) and write JSON logs (`LOG_FORMAT=json`).

The commands below read the variables from `source scripts/env.sh`.

### Gateway request logs

Egress Agent Gateway writes a request log with an `agentGatewayInfo` block to Cloud Logging. This query returns the requests that resolved to an Agent Registry resource:

```bash
gcloud logging read "logName=\"projects/${PROJECT_ID}/logs/networkservices.googleapis.com%2Fgateway_requests\" AND jsonPayload.agentGatewayInfo.agentRegistryResource!=\"\"" \
    --project="${PROJECT_ID}" --limit=5 \
    --format="yaml(timestamp,httpRequest.requestUrl,httpRequest.status,jsonPayload.agentGatewayInfo,trace)"
```

Each entry shows the Agent Registry resource, the destination URN, the MCP tool parameters, and the trace ID. Remove the `agentRegistryResource` clause to list the other entries in that log.

### Application logs

Read the GKE workloads with `kubectl`:

```bash
kubectl --context="${KUBE_CONTEXT}" -n agents logs deploy/support-agent -c support-agent --tail=50
kubectl --context="${KUBE_CONTEXT}" -n agents logs deploy/orders-mcp --tail=50
```

Read a Cloud Run service from Cloud Logging. Swap in `agw-shipping-agent` or `agw-unregistered-svc` for the other two:

```bash
gcloud logging read "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"agw-orders-mcp\"" \
    --project="${PROJECT_ID}" --limit=20 \
    --format="value(timestamp,severity,jsonPayload.message)"
```

### Logs for one trace

The apps add `logging.googleapis.com/trace` to each JSON record they write inside a span, and the gateway log carries a `trace` field. Filter on a trace ID to read the gateway and app entries for one request together:

```bash
TRACE_ID="<trace ID from scripts/test-egress.sh>"
gcloud logging read "trace=\"projects/${PROJECT_ID}/traces/${TRACE_ID}\"" \
    --project="${PROJECT_ID}" --limit=20 \
    --format="yaml(timestamp,logName,httpRequest.requestUrl,httpRequest.status,jsonPayload.agentGatewayInfo)"
```

### Traces

Open Trace Explorer in the Google Cloud console.

**Checks 7 to 9.** Paste the trace ID that `scripts/test-egress.sh` prints. The trace holds three `POST https://${ORDERS_MCP_HOST}/*` spans from `agw-demo-egress`, one per check. Each has `grpc` and `envoy.service.ext_proc.v3.ExternalProcessor/Process` callout spans below it. Agent Gateway sets no service name on its spans, so the Service/workload column stays empty and the `cloud.resource.id` attribute names `agw-demo-egress`. The top row reads `(Missing span ID ...)` because the script invents a parent span ID to tie the three calls into one trace.

**Check 10.** Search for the span name `invoke_agent`. `support-agent` passes its trace context on each outgoing call, so one trace holds the ADK spans, the `agw-demo-egress` spans, and the spans from `agw-orders-mcp` and `agw-shipping-agent`. App spans show a service name (`support-agent`, `orders-mcp`, `shipping-agent`) because the workloads set `OTEL_EXPORTER_GCP_TRACE_RESOURCE_REGEX=service.name`.

![Trace of an agent query in Trace Explorer](images/trace.png)

### Metrics

Both gateways publish metrics to Cloud Monitoring. In Metrics Explorer, select `networkservices.googleapis.com/https/request_count`.

# kube-chatops

[한국어](README.md)

A Slack ChatOps bot that investigates Kubernetes incidents and runs a fix only after a person approves it. The read-only MCP server it uses can also be installed on its own.

- Every tool the agent can call is read-only.
- Restarts and pod quarantine run only after an operator presses a button in Slack. A `ValidatingAdmissionPolicy` limits what the action account can change, even if something upstream is compromised.
- Reads are scoped to the namespaces you list. The chart creates one namespaced `Role` per namespace and no `ClusterRole`. Secrets and ConfigMaps are never readable.

> Bot messages, workflow text and most documentation are in Korean.

## Install

Requires Kubernetes 1.30+ and Helm 3.8+.

### MCP server only

Gives an MCP client such as Claude Code access to pod status, events, rollouts, PromQL and logs.

```sh
helm install kc oci://ghcr.io/uheejoon/kube-chatops/charts/kube-chatops -n shop
```

With no values it reads the namespace it is installed in and connects to Prometheus and Loki if it finds them in `monitoring`. To cover more, add `--set 'observe.namespaces={shop,payments}'`.

Set `observe.prometheusUrl` or `observe.lokiUrl` if yours live elsewhere. An endpoint without a backend is not served.

| Endpoint | Tools |
|---|---|
| `/k8s/mcp` | `get_pod_status`, `get_events`, `describe_deployment`, `rollout_history` |
| `/prometheus/mcp` | `query_instant`, `query_range`, `list_firing_alerts`, `get_alert_rule` |
| `/loki/mcp` | `search_logs`, `error_summary`, and, when a log selector is set, `security_events`, `waf_blocks`, `runtime_judgements` |

PromQL is parsed, and a query is rejected unless every selector is pinned to an allowed namespace.

### Slack ChatOps

Adds the agent, Slack gateway, runbook search, n8n and PostgreSQL (about 3 GiB of memory).

1. Create a Slack app from [`docs/slack-app-manifest.yaml`](docs/slack-app-manifest.yaml) and get the app token (`xapp-`) and bot token (`xoxb-`).
2. Install with at least these values:

   ```yaml
   observe:
     namespaces: [shop]
   chatops:
     enabled: true
   slack:
     alertChannel: C0123456789
     operators: [U0123456789]
   actions:
     namespaces: [shop]   # leave empty to investigate and suggest only
   secrets:
     anthropicApiKey: ...
     slackAppToken: ...
     slackBotToken: ...
   ```

3. Follow the printed notes: create the n8n owner account right away (the first visitor becomes the owner) and add the Alertmanager webhook.
4. Annotate each Deployment that may be restarted with `kube-chatops.io/actions: "restart"`.

### What it looks at

| Value | Meaning | Default |
|---|---|---|
| `observe.namespaces` | Namespaces it may read. List several to investigate all of them | the release namespace |
| `agent.namespaces` | Narrower scope for alert investigations and Slack users without a linked KubeScope account | all of the above |
| `alerts.namespaces` | Accept alerts from these namespaces only. Alerts without a `namespace` label are always accepted | accept all |
| `demo.enabled` | Install a practice app you can break on purpose, and add it to the scope | `false` |

If you deploy through `helm template` (Argo CD does), create the Secret yourself and set `secrets.existingSecret`. The [Korean README](README.md) lists the keys.

## Good to know

- Pod status, events, logs and metrics read during an investigation are **sent to the Claude API**. Mask personal data and secrets in your logs first.
- Anomaly detection, policy learning, runtime judgement and automated fix PRs are in this repository but not in the chart.
- Scaling and rollback commit to a Git repository, so they need a GitHub App and `github.connections`.
- n8n is distributed under the [Sustainable Use License](https://docs.n8n.io/sustainable-use-license/).

See [SECURITY.md](SECURITY.md) to report a vulnerability and [CONTRIBUTING.md](CONTRIBUTING.md) to build and test.

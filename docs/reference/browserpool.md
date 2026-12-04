# BrowserPool reference

| | |
| --- | --- |
| Group and version | `chrome-cell.peterrauscher.dev/v1alpha1` |
| Kind | `BrowserPool` |
| Scope | Namespaced. Pools must be in the operator's namespace, `chrome-cell`. |
| Short name | `bpool` |
| Subresources | `status`, and `scale` (on `spec.replicas`, `status.replicas`, `status.selector`) |

The Go types are in [`operator/api/v1alpha1/browserpool_types.go`](../../operator/api/v1alpha1/browserpool_types.go). The generated CRD is [`operator/config/crd/bases/chrome-cell.peterrauscher.dev_browserpools.yaml`](../../operator/config/crd/bases/chrome-cell.peterrauscher.dev_browserpools.yaml).

```yaml
apiVersion: chrome-cell.peterrauscher.dev/v1alpha1
kind: BrowserPool
metadata:
  name: agents
  namespace: chrome-cell
spec:
  replicas: 3                     # ignored when autoscaling is set
  autoscaling:
    minReplicas: 1
    maxReplicas: 20
    minIdle: 2
    scaleDownDelaySeconds: 60
  cell:
    image: ghcr.io/peterrauscher/chrome-cell:latest
    imagePullPolicy: IfNotPresent
    imagePullSecrets: []
    resources:
      requests: {cpu: 500m, memory: 2Gi}
      limits: {cpu: "2", memory: 4Gi}
    env:
    - name: TZ
      value: UTC
    shmSize: 1Gi
    profile:
      size: 5Gi
      storageClassName: standard
    chromeSandbox: false
    runtimeClassName: gvisor
    nodeSelector: {}
    tolerations: []
```

## metadata

| Field | Validation |
| --- | --- |
| `metadata.name` | A DNS-1035 label of at most 52 characters: lowercase letters, digits and `-`, starting with a letter, not ending with `-`. It names the headless Service, the cell pods (`<name>-<ordinal>`) and the profile claims (`config-<name>-<ordinal>`). |

## spec

| Field | Type | Default | Validation and behavior |
| --- | --- | --- | --- |
| `replicas` | integer | 1 | 0 to 1000. The fixed number of cells. Ignored when `autoscaling` is set. 0 pauses the pool. |
| `autoscaling` | object | unset | When set, the pool is sized from its leases. See below. |
| `cell` | object | required | The cell pods. See below. |

## spec.autoscaling

The target size is `clamp(leased + minIdle, minReplicas, maxReplicas)`, where `leased` counts cells with a lease annotation (expired or not) that are not terminating.

| Field | Type | Default | Validation and behavior |
| --- | --- | --- | --- |
| `minReplicas` | integer | 0 | 0 to 1000. Must not exceed `maxReplicas`. |
| `maxReplicas` | integer | required | 1 to 1000. |
| `minIdle` | integer | 1 | 1 to 1000. Idle cells kept warm beyond the leased ones. At least 1, so a pool always grows as its cells are leased. |
| `scaleDownDelaySeconds` | integer | 60 | 0 to 86400. How long the target must stay below the desired size before the pool shrinks. Growth is never delayed. |

Rule across fields: `minReplicas` must not exceed `maxReplicas`. Lowering `maxReplicas` shrinks the pool without waiting for `scaleDownDelaySeconds`.

## spec.cell

| Field | Type | Default | Validation and behavior |
| --- | --- | --- | --- |
| `image` | string | required | At least 1 character. The cell image. Changing it rolls the pool. |
| `imagePullPolicy` | string | `IfNotPresent` | `Always`, `Never` or `IfNotPresent`. |
| `imagePullSecrets` | list of `{name}` | none | Atomic list. |
| `resources` | ResourceRequirements | requests `cpu: 500m, memory: 2Gi`, limits `cpu: 2, memory: 4Gi` | Setting it replaces the whole default. |
| `env` | list of EnvVar | none | At most 100 entries, unique names. Added after the operator's own variables. An entry named `PUID` or `PGID` replaces the operator's default of `1000`. Reserved names are rejected: `POD_NAME`, `SUBFOLDER`, `CHROME_SANDBOX`, `CHROME_EPHEMERAL_PROFILE`, `CHROME_PROFILE_DIR`, `CDP_PORT`, `CDP_PROXY_PORT`, `CUSTOM_PORT`, `CUSTOM_HTTPS_PORT`, `PASSWORD`, `CUSTOM_USER`. An entry with `valueFrom` must name exactly one source and no `value`. Useful variables are listed in [configuration.md](configuration.md#cell-image). |
| `shmSize` | quantity | `1Gi` | Size of the memory-backed `/dev/shm`. |
| `profile` | object | unset | Unset: an ephemeral pool. `/config` is an `emptyDir` and the profile is wiped before every browser start. Set: a persistent pool, whose cells keep ordinals `0..N-1` and shrink only from the top (see [kubernetes.md](../kubernetes.md#how-scaling-and-rollouts-behave)). Immutable: it cannot be added, removed or changed after creation. |
| `profile.size` | quantity | `5Gi` | Must be greater than zero. Size of each claim. |
| `profile.storageClassName` | string | cluster default | StorageClass of the claims. |
| `chromeSandbox` | boolean | `false` | `true` runs Chrome with its own sandbox (`CHROME_SANDBOX=1`) and the pod with seccomp `Unconfined`. Needs a namespace at Pod Security level `privileged` and nodes that allow unprivileged user namespaces. See [security.md](../security.md#chrome-sandbox). |
| `runtimeClassName` | string | unset | Passed to the pod, for runtimes such as gVisor or Kata. |
| `nodeSelector` | map | none | Passed to the pod. |
| `tolerations` | list of Toleration | none | Atomic list. Passed to the pod. |

A persistent pool creates a `ReadWriteOnce` PersistentVolumeClaim `config-<pool>-<ordinal>` for each cell if it is missing. The claim carries the pool's cell labels and no owner reference. The operator never deletes claims. They survive the cell, the pool and recreating the pool under the same name. Deleting the namespace deletes them.

## status

All counts are written even when zero.

| Field | Type | Meaning |
| --- | --- | --- |
| `desiredReplicas` | integer | The size the operator converges to: the target, held up while a scale-down waits out its delay. |
| `replicas` | integer | Cell pods that exist and are not terminating. |
| `readyReplicas` | integer | Cells whose CDP endpoint answers. |
| `idleReplicas` | integer | Cells a session can lease right now. |
| `leasedReplicas` | integer | Cells held by a session. |
| `selector` | string | Label selector of the pool's cells, for the scale subresource. |
| `scaleDown` | object | The pending scale-down, if any. |
| `scaleDown.since` | timestamp (microseconds) | When the target first dropped below the desired size. |
| `scaleDown.replicas` | integer | The highest target seen since then. The pool shrinks to it when the delay elapses. |
| `conditions` | list of Condition | See below. |

### Conditions

| Type | Status | Reason | Message |
| --- | --- | --- | --- |
| `Ready` | `True` | `CellsReady` | `x/y cells ready`: at least the desired number of cells are ready. |
| `Ready` | `False` | `CellsNotReady` | `x/y cells ready`. |
| `Ready` | `False` | `CreateFailed` | The API server rejected a cell or its profile claim (Pod Security, quota and so on). The message names the cell and the cause. |
| `Ready` | `False` | `CellNameTaken` | A pod that is not one of the pool's cells holds a cell's name (delete it), or a pod of the pool lost its cell labels (restore them or delete it). The operator checks again every 30 seconds. |
| `Ready` | `False` | `ProfileClaimTerminating` | A cell waits for its profile claim, which is being deleted, to go away. It then gets a new, empty claim. |
| `Ready` | `False` | `ProfileClaimLost` | A cell's profile claim is in phase `Lost`: its volume no longer exists. The operator deletes nothing and checks again every 30 seconds. See [operations.md](../operations.md#a-persistent-cell-stays-pending-with-profileclaimlost). |
| `UpToDate` | `True` | `AllCellsUpdated` | Every cell runs the current template. |
| `UpToDate` | `False` | `RolloutInProgress` | `<n> cells outdated; replacing <cell>`, or `<n> cells outdated; waiting for cell <cell> before replacing the next`. |
| `UpToDate` | `False` | `OutdatedCellsLeased` | Every remaining outdated cell is leased. Each is replaced when its session ends. |

### Events

Events are recorded on the pool, with the cell pod as the related object where there is one.

| Type | Reason | When |
| --- | --- | --- |
| `Normal` | `ScaledUp` | A fixed-size pool's desired size grew (after an edit of `spec.replicas`). Autoscaled pools record no scale events: their status carries the size. |
| `Normal` | `ScaledDown` | A fixed-size pool's desired size shrank. |
| `Normal` | `RemovedCell` | A cell was deleted to shrink the pool. |
| `Normal` | `ReplacingCell` | A cell was deleted to roll it to a new template. |
| `Normal` | `RecreatingCell` | A cell pod in phase `Failed` or `Succeeded` was deleted to be recreated. |
| `Warning` | `CreateFailed`, `CellNameTaken`, `ProfileClaimTerminating`, `ProfileClaimLost` | A cell could not be created or started. Same reasons and messages as the `Ready` condition. Recorded when the message changes. |

Recreating a cell after a session's release records no event.

## Printer columns

`kubectl get bpool` shows `DESIRED`, `READY`, `LEASED`, `IDLE` and `AGE`, from `status.desiredReplicas`, `status.readyReplicas`, `status.leasedReplicas`, `status.idleReplicas` and `metadata.creationTimestamp`.

## What the operator creates

For each pool, in the pool's namespace:

- A headless Service named after the pool, with ports `ui-http` (3000), `ui-https` (3001) and `cdp` (9223), applied server-side with field owner `chrome-cell-operator`.
- One pod per cell, named `<pool>-<ordinal>`, owned by the pool, with `hostname` set to the pod name and `subdomain` set to the pool. New cells take the lowest free ordinal. In an ephemeral pool a released cell's replacement does not wait for the old pod, so it can come back under another name. A persistent pool waits and reuses the ordinal, and with it the profile claim. An ephemeral pool shrinks by removing any unleased cell, outdated first. A persistent pool shrinks from its highest ordinal and stops at the first leased cell. Each pod is labeled `chrome-cell.peterrauscher.dev/profile: persistent` or `ephemeral`. Labels, annotations, environment, ports and probes are listed in [configuration.md](configuration.md#kubernetes-labels-and-annotations).
- For persistent pools, one claim per ordinal, as above.

Cell pods use a pod template rendered from `spec.cell`. Its hash, the first 16 hex characters of a SHA-256 of the rendered spec, is the pod label `chrome-cell.peterrauscher.dev/template-hash`. A pod with a different hash is outdated and gets replaced as described in [kubernetes.md](../kubernetes.md#how-scaling-and-rollouts-behave).

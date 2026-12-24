"""Render a native BatchSandbox admission policy from the operator-approved mount list."""

import argparse
import json
import tempfile
from contextlib import closing
from pathlib import Path

from kernel_lab import git_cache, git_checkout, oci, repo
from kernel_lab.config import Settings
from kernel_lab.inputs import Projection


def cel_map(fields, **expressions):
    values = {k: cel(v) for k, v in fields.items()} | expressions
    return "{" + ",".join(f"{json.dumps(k)}:dyn({v})" for k, v in values.items()) + "}"


def cel(value):
    # Explicitly type heterogeneous maps for the unstructured BatchSandbox template.
    if isinstance(value, dict):
        return cel_map(value)
    if isinstance(value, list):
        return "[" + ",".join(map(cel, value)) + "]"
    return json.dumps(value, ensure_ascii=False)


def git_patches(projection, path, options):
    uid = projection.project.pod_check.run_uid
    helper = dict(
        name=oci.CHECKOUT,
        image=projection.inputs.image,
        imagePullPolicy="IfNotPresent",
        command=["python3", "-I", "-c", Path(git_checkout.__file__).read_text()],
        volumeMounts=oci.init_mounts(),
        resources=dict(requests=dict(cpu="500m", memory="256Mi"), limits=dict(cpu="2", memory="1Gi")),
        securityContext=dict(
            runAsNonRoot=True,
            runAsUser=uid,
            runAsGroup=uid,
            allowPrivilegeEscalation=False,
            readOnlyRootFilesystem=True,
            capabilities=dict(drop=["ALL"]),
            seccompProfile=dict(type="RuntimeDefault"),
        ),
    )
    labels = "object.metadata.labels"
    revision = f"{labels}['kl-rev-a'] + {labels}['kl-rev-b']"
    args = cel(json.dumps(options, ensure_ascii=False))
    base = "" if options["developer"] else f",string({labels}['kl-base-a'] + {labels}['kl-base-b'])"
    container = cel_map(helper, args=f"[{args}, string({revision}){base}]")
    staging = cel(dict(name=oci.CHECKOUT, emptyDir={}))
    # Explicit node selection only for the operator's per-node benchmarks.
    allowed = cel(sorted(projection.cache.claims))
    return [
        f"JSONPatch{{op:'add', path:'{path}/volumes/-', value:{staging}}}",
        f"JSONPatch{{op:'add', path:'{path}/initContainers', value:"
        f"(has(variables.pod.initContainers) ? variables.pod.initContainers : []) + [{container}]}}",
    ], (
        f"('kl-node' in {labels} && {labels}['kl-node'] in {allowed} ? "
        f"[JSONPatch{{op:'add', path:'{path}/nodeSelector/kubernetes.io~1hostname',"
        f" value:{labels}['kl-node']}}] : [])"
    )


def policy(projection, developer=False):
    if projection.git_cache:
        layout, mounts, options = git_cache.layout(projection, developer)
    else:
        layout, mounts = oci.layout(projection)
    name = "kernel-lab-inputs-" + layout
    channel = projection.inputs.image_inputs
    api = "admissionregistration.k8s.io/v1beta1"
    path = "/spec/template/spec"
    # OpenSandbox 1.3.1 exposes metadata and PVCs but not image volumes. Keep
    # credentials, repositories and all mount paths out of caller-controlled metadata.
    source = json.dumps(channel.reader + "@sha256:")
    ref = f"{source} + object.metadata.labels['kl-digest-a'] + object.metadata.labels['kl-digest-b']"
    # CEL maps have homogeneous values. The CRD preserves unstructured Pod
    # templates, so use dyn for mixed string / map / boolean fields.
    volume = (
        "{'name': dyn('"
        + oci.VOLUME
        + "'), 'image': dyn({'pullPolicy': 'IfNotPresent', 'reference': "
        + ref
        + "})}"
    )
    paths = [dict(src=m["subPath"], dest=m["mountPath"], vol=m["name"]) for m in mounts]
    additions = (
        json.dumps(paths, ensure_ascii=False)
        + ".map(m, {'name': dyn(m.vol), 'mountPath': dyn(m.dest), 'subPath': dyn(m.src), 'readOnly': dyn(true)})"
    )
    patches = [
        f"JSONPatch{{op: 'add', path: '{path}/volumes/-', value: {volume}}}",
        f"JSONPatch{{op: 'add', path: '{path}/imagePullSecrets', value: variables.secrets + [{{'name': 'kernel-lab-pull'}}]}}",
        f"JSONPatch{{op: 'add', path: '{path}/containers/' + string(variables.index) + '/volumeMounts', "
        f"value: {additions} + variables.pod.containers[variables.index].volumeMounts}}",
    ]
    selector = "[]"
    if projection.git_cache:
        extra, selector = git_patches(projection, path, options)
        patches.extend(extra)
    variables = [
        dict(name="pod", expression="object.spec.template.spec"),
        dict(name="index", expression="variables.pod.containers.map(c,c.name).indexOf('sandbox')"),
        dict(
            name="secrets",
            expression="has(variables.pod.imagePullSecrets) ? variables.pod.imagePullSecrets : []",
        ),
    ]
    match = dict(
        namespaceSelector=dict(matchLabels={"kubernetes.io/metadata.name": "opensandbox"}),
        objectSelector=dict(
            matchLabels={
                "client": "kernel-lab",
                "role": "developer" if developer else "review",
                "kl-layout": layout,
            }
        ),
        resourceRules=[
            dict(
                operations=["CREATE"],
                apiGroups=["sandbox.opensandbox.io"],
                apiVersions=["v1alpha1"],
                resources=["batchsandboxes"],
            )
        ],
    )
    spec = dict(
        failurePolicy="Fail",
        reinvocationPolicy="Never",
        matchConstraints=match,
        matchConditions=[
            dict(
                name="opensandbox-server",
                expression=(
                    "request.userInfo.username == 'system:serviceaccount:opensandbox-system:opensandbox-server'"
                ),
            )
        ],
        variables=variables,
        mutations=[
            dict(
                patchType="JSONPatch",
                jsonPatch=dict(expression="[" + ",".join(patches) + "] + " + selector),
            )
        ],
    )
    return dict(
        apiVersion="v1",
        kind="List",
        items=[
            dict(apiVersion=api, kind="MutatingAdmissionPolicy", metadata=dict(name=name), spec=spec),
            dict(
                apiVersion=api,
                kind="MutatingAdmissionPolicyBinding",
                metadata=dict(name=name),
                spec=dict(policyName=name),
            ),
        ],
    )


def render(args):
    project = Settings.load(args.config).projects[args.project]
    with tempfile.TemporaryDirectory(dir=project.inputs.staging.parent) as folder:
        root = Path(folder)
        base = root / "base"
        mounts = repo.prepare(project.repo, base, repo.revision(project.repo, args.revision))
        repo.verify_inputs(base, mounts)
        with closing(Projection(project, root, base, mounts)) as projection:
            result = policy(projection)
            if projection.git_cache:
                result["items"].extend(policy(projection, developer=True)["items"])
            print(json.dumps(result, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("config", type=Path)
    parser.add_argument("project")
    parser.add_argument("revision")
    render(parser.parse_args())

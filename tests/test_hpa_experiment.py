"""Controller contract tests with fake kubectl and child scripts, not ML load."""

from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
HPA_SPEC = {
    "scaleTargetRef": {"apiVersion": "apps/v1", "kind": "Deployment", "name": "sentiment-api"},
    "minReplicas": 1, "maxReplicas": 3,
    "metrics": [{"type": "Resource", "resource": {"name": "cpu", "target": {
        "type": "Utilization", "averageUtilization": 60}}}],
    "behavior": {
        "scaleUp": {"stabilizationWindowSeconds": 0, "selectPolicy": "Max", "policies": [
            {"type": "Pods", "value": 2, "periodSeconds": 15}]},
        "scaleDown": {"stabilizationWindowSeconds": 60, "selectPolicy": "Max", "policies": [
            {"type": "Pods", "value": 1, "periodSeconds": 30}]},
    },
}

KUBECTL = r'''#!/usr/bin/env python3
import datetime, json, os, pathlib, sys
root=pathlib.Path.cwd()
args=sys.argv[1:]
with (root/'fixture-calls.jsonl').open('a') as f: f.write(json.dumps(args)+'\n')
clean=[]; i=0
while i<len(args):
    if args[i] in ('--context','-n'): i+=2
    elif args[i].startswith('--request-timeout='): i+=1
    else: clean.append(args[i]); i+=1
args=clean
mode=os.environ['FIXTURE_MODE']
def read(name): return json.loads((root/name).read_text())
if args[0]=='scale':
    (root/'fixture-count.txt').write_text(next(x.split('=')[1] for x in args if x.startswith('--replicas=')))
    print('deployment scaled'); sys.exit(0)
if args[0] in ('delete','wait','rollout'):
    print('fixture preparation completed'); sys.exit(0)
if args[0]=='apply' or args[:2]==['get','hpa/sentiment-api']:
    value=read('fixture-hpa.json')
    if args[0]=='get':
        counter=root/'fixture-hpa-reads.txt'
        n=int(counter.read_text())+1 if counter.exists() else 1
        counter.write_text(str(n))
        if mode=='preload-hpa-change' and n>=2: value['metadata']['uid']='different-hpa'
elif args[:2]==['get','pods']:
    count=int((root/'fixture-count.txt').read_text())
    value={'items':[read('fixture-pod.json') for _ in range(count)]}
elif args[:2]==['get','--raw']:
    value={'items':[{'metadata':{'name':'pod-0'},'timestamp':
        (datetime.datetime.now(datetime.timezone.utc)-datetime.timedelta(seconds=1)).isoformat(),
        'window':'1s','containers':[{'name':'api','usage':{'cpu':'3m','memory':'350Mi'}}]}]}
else:
    value={'items':[]}
print(json.dumps(value))
'''

BASELINE = r'''
import json, os, pathlib, sys, time
root=pathlib.Path(__file__).resolve().parents[1]
mode=os.environ['FIXTURE_MODE']
ids={'pod-0':{'uid':'uid-0','container_id':'container-0','image_id':'image-digest'}}
if mode=='preload-change': ids['pod-0']['uid']='other-baseline-pod'
out=root/'results/preliminary/baseline/fixture-baseline'; out.mkdir(parents=True)
passed=mode!='baseline-fail'
hpa=json.loads((root/'fixture-hpa.json').read_text())
(out/'summary.json').write_text(json.dumps({'case':'C','baseline_passed':passed,
    'validated_at_epoch_s':time.time()-1,'initial_identities':{'api':ids,'hpa':hpa}}))
(out/'reference_used.json').write_text(json.dumps({'reference':'fixture'}))
print('Results: '+str(out),flush=True)
sys.exit(0 if passed else 1)
'''

LOAD = r'''
import hashlib, json, os, pathlib, sys, time
root=pathlib.Path(__file__).resolve().parents[1]
mode=os.environ['FIXTURE_MODE']
(root/'fixture-load-launched.txt').write_text('yes')
out=root/'results/preliminary/hpa_pilot/fixture-load'; out.mkdir(parents=True)
files=['scripts/run_hpa_pilot.py','scripts/run_load_pilot.py','load/hpa_locustfile.py',
       'load/workload.json','requirements.load.txt','k8s/api-hpa.yaml']
hpa=json.loads((root/'fixture-hpa.json').read_text())
workload={'text_unit':'fixture','repetitions':1}
if mode=='payload-change': workload['text_unit']='other'
metadata={'source_hashes':{name:hashlib.sha256((root/name).read_bytes()).hexdigest() for name in files},
    'host':'http://127.0.0.1:8081','users':6,'load_seconds':180,'baseline_seconds':30,
    'cooldown_timeout_s':180,'idle_hold_seconds':20,'sample_seconds':5,
    'hpa_spec':hpa['spec'],'workload':workload}
if mode=='load-hpa-change': hpa['metadata']['uid']='another-hpa'
errors=3 if mode=='service-fail' else 0
summary={'complete':mode!='incomplete','valid':True,'functional_success':not errors,
    'measurement_issues':[],'functional_issues':['HTTP failures'] if errors else [],
    'requests':20,'errors':errors,'successful_requests_per_s_including_drain':.1}
started=0 if mode=='time-change' else time.time()
for name,data in [('metadata.json',metadata),('summary.json',summary),
    ('pods_before.json',{'items':[json.loads((root/'fixture-pod.json').read_text())]}),
    ('hpas_before.json',{'items':[hpa]}),
    ('client_timing.json',{'test_started_at_epoch_s':started})]:
    (out/name).write_text(json.dumps(data))
if mode=='source-change': (root/'load/hpa_locustfile.py').write_text('# changed during cycle\n')
print('Results: '+str(out),flush=True)
print(json.dumps(summary),flush=True)
sys.exit(1 if errors or mode=='incomplete' else 0)
'''


def source_digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class HpaExperimentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="hpa-experiment-")
        self.root = Path(self.temp.name)
        for name in ("scripts", "load", "k8s", "bin"):
            (self.root / name).mkdir()
        shutil.copyfile(ROOT / "scripts/run_fixed_experiment.py", self.root / "scripts/run_fixed_experiment.py")
        (self.root / "scripts/check_baseline.py").write_text(BASELINE)
        (self.root / "scripts/run_hpa_pilot.py").write_text(LOAD)
        (self.root / "scripts/run_load_pilot.py").write_text("# fixture shared helper\n")
        (self.root / "load/locustfile.py").write_text("# fixture fixed workload\n")
        (self.root / "load/hpa_locustfile.py").write_text("# fixture HPA workload\n")
        (self.root / "load/workload.json").write_text(json.dumps({"text_unit": "fixture", "repetitions": 1}))
        (self.root / "requirements.load.txt").write_text("# fixture dependencies\n")
        (self.root / "k8s/api-hpa.yaml").write_text(json.dumps(HPA_SPEC))
        # Pin the temporary child fixtures, while exercising the real CLI and hash guards.
        controller = (ROOT / "scripts/run_hpa_experiment.py").read_text()
        for name, pinned in (
            ("scripts/run_hpa_pilot.py", "cadb00b855a85d148a58eb118d7ea9cc1fd724091d0ff81a1231f2265f946129"),
            ("load/hpa_locustfile.py", "a3ced96735389f4001243efea85167c5ef591a8a1b7bd8ebfe5b26678ab0dfa8"),
        ):
            controller = controller.replace(pinned, source_digest(self.root / name))
        (self.root / "scripts/run_hpa_experiment.py").write_text(controller)
        at = (datetime.now(timezone.utc) - timedelta(seconds=120)).isoformat()
        self.pod = {"metadata": {"name": "pod-0", "uid": "uid-0"}, "status": {
            "phase": "Running", "conditions": [{"type": "Ready", "status": "True", "lastTransitionTime": at}],
            "containerStatuses": [{"name": "api", "restartCount": 0, "containerID": "container-0",
                "imageID": "image-digest", "state": {"running": {"startedAt": at}}}],
        }}
        (self.root / "fixture-pod.json").write_text(json.dumps(self.pod))
        self.hpa = {"kind": "HorizontalPodAutoscaler", "metadata": {
            "name": "sentiment-api", "namespace": "sen421", "uid": "hpa-uid"}, "spec": HPA_SPEC,
            "status": {"currentReplicas": 1, "desiredReplicas": 1,
                "conditions": [{"type": "AbleToScale", "status": "True"}, {"type": "ScalingActive", "status": "True"}],
                "currentMetrics": [{"type": "Resource", "resource": {"name": "cpu", "current": {"averageUtilization": 0}}}]}}
        (self.root / "fixture-hpa.json").write_text(json.dumps(self.hpa))
        (self.root / "fixture-count.txt").write_text("3")
        first = self.root / "results/preliminary/load_pilot/A1-fixture"
        first.mkdir(parents=True)
        files = ("requirements.load.txt", "load/locustfile.py", "load/workload.json", "scripts/run_load_pilot.py")
        (first / "metadata.json").write_text(json.dumps({
            "source_hashes": {name: source_digest(self.root / name) for name in files},
            "workload": {"text_unit": "fixture", "repetitions": 1}, "request_payload": {"text": "fixture"},
        }))
        self.a1_before = (first / "metadata.json").read_bytes()
        self.registry = {"planned_order": ["A1", "B1", "C1", "B2", "C2", "A2", "C3", "A3", "B3"],
                         "main_runs": {"A1": {"raw_dir": "results/preliminary/load_pilot/A1-fixture"}, "B1": {}}}
        target = self.root / "results/analysis/load_comparison/run_registry.json"
        target.parent.mkdir(parents=True)
        target.write_text(json.dumps(self.registry))
        (self.root / "results/preliminary/experiment_reference.json").write_text(json.dumps({"reference": "fixture"}))
        for name, code in (("kubectl", KUBECTL), ("git", "#!/usr/bin/env python3\nprint('fixture-source-commit')\n")):
            binary = self.root / "bin" / name
            binary.write_text(code)
            binary.chmod(0o755)
        self.env = dict(os.environ, PATH=str(self.root / "bin") + os.pathsep + os.environ["PATH"])

    def tearDown(self):
        self.temp.cleanup()

    def execute(self, mode="success", label="C1", extra=()):
        return subprocess.run([sys.executable, "scripts/run_hpa_experiment.py", "--label", label, *extra],
                              cwd=self.root, env={**self.env, "FIXTURE_MODE": mode},
                              capture_output=True, text=True, timeout=15)

    def manifest(self):
        return json.loads((self.root / "results/experiments/load_comparison/C1-attempt-1/manifest.json").read_text())

    def test_success_links_fresh_hpa_baseline_and_cycle(self):
        result = self.execute()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        data = self.manifest()
        self.assertEqual(data["phase"], "recorded")
        self.assertTrue(data["preparation_completed"] and data["baseline_passed"])
        self.assertTrue(data["execution_complete"] and data["linkage_valid"])
        self.assertTrue(all(data["linkage_checks"].values()))
        self.assertEqual(data["initial_hpa_uid"], "hpa-uid")
        self.assertEqual(data["load_dir"], "results/preliminary/hpa_pilot/fixture-load")
        calls = [json.loads(line) for line in (self.root / "fixture-calls.jsonl").read_text().splitlines()]
        create = next(i for i, args in enumerate(calls) if "apply" in args and "--dry-run=server" not in args)
        self.assertTrue(any("--replicas=0" in args for args in calls[:create]))
        self.assertTrue(any("--replicas=1" in args for args in calls[:create]))
        self.assertFalse(any("scale" in args for args in calls[create + 1:]))
        self.assertEqual((self.root / "results/preliminary/load_pilot/A1-fixture/metadata.json").read_bytes(), self.a1_before)
        self.assertEqual(json.loads((self.root / "results/analysis/load_comparison/run_registry.json").read_text()), self.registry)

    def test_failed_baseline_blocks_load_and_keeps_paths(self):
        result = self.execute("baseline-fail")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.manifest()["phase"], "baseline_failed")
        self.assertIsNotNone(self.manifest()["baseline_dir"])
        self.assertFalse((self.root / "fixture-load-launched.txt").exists())

    def test_seed_change_after_baseline_blocks_load(self):
        result = self.execute("preload-change")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertFalse(self.manifest()["preload_identity_match"])
        self.assertFalse((self.root / "fixture-load-launched.txt").exists())

    def test_hpa_change_after_baseline_blocks_load(self):
        result = self.execute("preload-hpa-change")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertFalse((self.root / "fixture-load-launched.txt").exists())
        self.assertEqual(self.manifest()["phase"], "failed")

    def test_service_failures_are_preserved_with_valid_linkage(self):
        result = self.execute("service-fail")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        data = self.manifest()
        self.assertTrue(data["execution_complete"] and data["linkage_valid"])
        self.assertTrue(data["load_result"]["valid"])
        self.assertFalse(data["load_result"]["functional_success"])
        self.assertEqual(data["load_result"]["errors"], 3)

    def test_changed_payload_fails_linkage_without_deleting_load(self):
        result = self.execute("payload-change")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertFalse(self.manifest()["linkage_checks"]["derived_payload_matches_A1"])
        self.assertTrue((self.root / self.manifest()["load_dir"] / "summary.json").is_file())

    def test_changed_hpa_in_load_metadata_fails_linkage(self):
        result = self.execute("load-hpa-change")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertFalse(self.manifest()["linkage_checks"]["hpa_identity_and_spec_match"])

    def test_source_change_during_cycle_is_detected(self):
        result = self.execute("source-change")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertFalse(self.manifest()["linkage_checks"]["load_source_unchanged_after_run"])

    def test_load_before_baseline_fails_linkage(self):
        result = self.execute("time-change")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertFalse(self.manifest()["linkage_checks"]["baseline_finished_before_load"])

    def test_incomplete_load_keeps_execution_and_raw_records(self):
        result = self.execute("incomplete")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        data = self.manifest()
        self.assertFalse(data["execution_complete"])
        self.assertEqual(data["phase"], "load_incomplete")
        self.assertTrue((self.root / data["load_dir"] / "summary.json").is_file())

    def test_repeated_command_only_reads_existing_record(self):
        first = self.execute()
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        calls = (self.root / "fixture-calls.jsonl").read_bytes()
        record = (self.root / "results/experiments/load_comparison/C1-attempt-1/manifest.json").read_bytes()
        result = self.execute()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("no preparation or load was repeated", result.stdout)
        self.assertEqual((self.root / "fixture-calls.jsonl").read_bytes(), calls)
        self.assertEqual((self.root / "results/experiments/load_comparison/C1-attempt-1/manifest.json").read_bytes(), record)

    def test_wrong_slot_and_missing_attempt_reason_do_not_call_kubernetes(self):
        result = self.execute(label="C2")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertFalse((self.root / "fixture-calls.jsonl").exists())
        result = self.execute(extra=("--attempt", "2"))
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertFalse((self.root / "fixture-calls.jsonl").exists())

    def test_changed_common_or_hpa_source_blocks_before_kubernetes(self):
        for filename in ("load/locustfile.py", "load/hpa_locustfile.py"):
            with self.subTest(filename=filename):
                path = self.root / filename
                before = path.read_bytes()
                path.write_text("# different source\n")
                result = self.execute()
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertFalse((self.root / "fixture-calls.jsonl").exists())
                path.write_bytes(before)

    def test_changed_hpa_policy_blocks_before_scaling(self):
        self.hpa["spec"] = {**HPA_SPEC, "maxReplicas": 4}
        (self.root / "fixture-hpa.json").write_text(json.dumps(self.hpa))
        result = self.execute()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        calls = [json.loads(line) for line in (self.root / "fixture-calls.jsonl").read_text().splitlines()]
        self.assertFalse(any("scale" in args or "delete" in args for args in calls))

    def test_c2_requires_registered_c1_source_hashes(self):
        first = self.execute()
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.registry["main_runs"]["C1"] = {"raw_dir": self.manifest()["load_dir"]}
        self.registry["main_runs"]["B2"] = {}
        (self.root / "results/analysis/load_comparison/run_registry.json").write_text(json.dumps(self.registry))
        path = self.root / "k8s/api-hpa.yaml"
        path.write_text(path.read_text() + "\n")
        calls = (self.root / "fixture-calls.jsonl").read_bytes()
        result = self.execute(label="C2")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("differs from registered C1", result.stderr)
        self.assertEqual((self.root / "fixture-calls.jsonl").read_bytes(), calls)

    def test_seed_metric_must_be_fresh_idle_and_post_ready(self):
        with mock.patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
            spec = importlib.util.spec_from_file_location("hpa_controller_fixture", ROOT / "scripts/run_hpa_experiment.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        clock = datetime.now(timezone.utc)
        row = {"metadata": {"name": "pod-0"}, "timestamp": (clock - timedelta(seconds=1)).isoformat(),
               "window": "1s", "containers": [{"name": "api", "usage": {"cpu": "3m", "memory": "350Mi"}}]}
        self.assertTrue(module.idle_seed_metric({"items": [self.pod]}, {"items": [row]}, clock.timestamp()))
        for change in ({"timestamp": (clock - timedelta(seconds=60)).isoformat()},
                       {"timestamp": (clock + timedelta(seconds=1)).isoformat()},
                       {"window": "5m"},
                       {"containers": [{"name": "api", "usage": {"cpu": "900m", "memory": "350Mi"}}]}):
            with self.subTest(change=change):
                self.assertFalse(module.idle_seed_metric({"items": [self.pod]}, {"items": [{**row, **change}]}, clock.timestamp()))


if __name__ == "__main__":
    unittest.main(verbosity=2)

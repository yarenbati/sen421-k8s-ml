"""Execution-record tests using fake kubectl and fake child scripts, not a cluster."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

KUBECTL = r'''#!/usr/bin/env python3
import json, os, pathlib, sys
root = pathlib.Path.cwd()
args = sys.argv[1:]
with (root/'fixture-calls.jsonl').open('a') as stream:
    stream.write(json.dumps(args)+'\n')
clean=[]; i=0
while i < len(args):
    if args[i] in ('--context', '-n'):
        i += 2
    elif args[i].startswith('--request-timeout='):
        i += 1
    else:
        clean.append(args[i]); i += 1
args=clean
if args[0] == 'scale':
    count=int(next(value.split('=')[1] for value in args if value.startswith('--replicas=')))
    (root/'fixture-count.txt').write_text(str(count))
    print('deployment scaled'); sys.exit(0)
count=int((root/'fixture-count.txt').read_text()) if (root/'fixture-count.txt').exists() else 1
if args[0] in ('delete','wait','rollout'):
    print('fixture preparation completed'); sys.exit(0)
if args[:2] == ['get','pods']:
    value={'items': [
        {'metadata':{'name':f'pod-{i}','uid':f'uid-{i}'},'status':{
            'phase':'Running','conditions':[{'type':'Ready','status':'True'}],
            'containerStatuses':[{'name':'api','restartCount':0,
                'containerID':f'container-{i}','imageID':'image-digest'}]}}
        for i in range(count)]}
elif args[:2] == ['get','--raw']:
    value={'items':[{'metadata':{'name':f'pod-{i}'},'containers':[
        {'name':'api','usage':{'cpu':'3m','memory':'350Mi'}}]} for i in range(count)]}
else:
    value={'items':[]}
print(json.dumps(value))
'''

GIT = "#!/usr/bin/env python3\nprint('fixture-source-commit')\n"

BASELINE = r'''
import json, os, pathlib, sys, time
root=pathlib.Path(__file__).resolve().parents[1]
case=sys.argv[sys.argv.index('--case')+1]
count=3 if case == 'B' else 1
ids={f'pod-{i}':{'uid':f'uid-{i}','container_id':f'container-{i}','image_id':'image-digest'} for i in range(count)}
if os.environ['FIXTURE_MODE'] == 'preload-change':
    ids['pod-0']['uid']='baseline-other-pod'
out=root/'results/preliminary/baseline/fixture-baseline'
out.mkdir(parents=True)
passed=os.environ['FIXTURE_MODE'] != 'baseline-fail'
(out/'summary.json').write_text(json.dumps({'case':case,'baseline_passed':passed,
    'validated_at_epoch_s':time.time()-1,'initial_identities':{'api':ids}}))
(out/'reference_used.json').write_text(json.dumps({'reference':'fixture'}))
print('Results: '+str(out),flush=True)
print('fixture baseline finished',flush=True)
sys.exit(0 if passed else 1)
'''

LOAD = r'''
import hashlib, json, os, pathlib, sys, time
root=pathlib.Path(__file__).resolve().parents[1]
(root/'fixture-load-launched.txt').write_text('yes')
count=int(sys.argv[sys.argv.index('--replicas')+1])
ids={f'pod-{i}':{'uid':f'uid-{i}','container_id':f'container-{i}','image_id':'image-digest'} for i in range(count)}
mode=os.environ['FIXTURE_MODE']
if mode == 'load-change':
    ids['pod-0']['uid']='load-other-pod'
out=root/'results/preliminary/load_pilot/fixture-load'
out.mkdir(parents=True)
files=['requirements.load.txt','load/locustfile.py','load/workload.json','scripts/run_load_pilot.py']
payload={'text':'fixture'}
if mode == 'payload-change':
    payload={'text':'other'}
metadata={'replicas':count,'users':6,'requested_run_time_s':180,
    'host':'http://127.0.0.1:8081','expected_pods':ids,
    'source_hashes':{name:hashlib.sha256((root/name).read_bytes()).hexdigest() for name in files},
    'workload':{'text_unit':'fixture','repetitions':1},'request_payload':payload}
started=0 if mode == 'time-change' else time.time()
errors=4 if mode == 'service-fail' else 0
summary={'complete':mode != 'incomplete','valid':True,'request_measurements_valid':True,
    'resource_measurements_valid':True,'functional_success':not errors,
    'requests':20,'errors':errors,'measurement_issues':[],
    'functional_issues':['HTTP failures'] if errors else [],
    'successful_requests_per_s_including_drain':.1,'successful_request_latency_ms':{'p95_linear':100}}
for name,data in [('metadata.json',metadata),('summary.json',summary),
                  ('client_timing.json',{'test_started_at_epoch_s':started})]:
    (out/name).write_text(json.dumps(data))
print('Results: '+str(out),flush=True)
print(json.dumps(summary),flush=True)
sys.exit(1 if errors or mode == 'incomplete' else 0)
'''


class FixedExperimentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='fixed-experiment-')
        self.root = Path(self.temp.name)
        (self.root/'scripts').mkdir()
        shutil.copyfile(ROOT/'scripts/run_fixed_experiment.py', self.root/'scripts/run_fixed_experiment.py')
        (self.root/'scripts/check_baseline.py').write_text(BASELINE)
        (self.root/'scripts/run_load_pilot.py').write_text(LOAD)
        (self.root/'load').mkdir()
        (self.root/'load/locustfile.py').write_text('# fixture load\n')
        (self.root/'load/workload.json').write_text('{}\n')
        (self.root/'requirements.load.txt').write_text('# fixture requirements\n')
        first=self.root/'results/preliminary/load_pilot/A1-fixture'
        first.mkdir(parents=True)
        files=['requirements.load.txt','load/locustfile.py','load/workload.json','scripts/run_load_pilot.py']
        metadata={'source_hashes':{name:hashlib.sha256((self.root/name).read_bytes()).hexdigest() for name in files},
                  'workload':{'text_unit':'fixture','repetitions':1},'request_payload':{'text':'fixture'}}
        (first/'metadata.json').write_text(json.dumps(metadata))
        self.a1_before=(first/'metadata.json').read_bytes()
        registry=self.root/'results/analysis/load_comparison'
        registry.mkdir(parents=True)
        self.registry={'planned_order':['A1','B1','C1','B2','C2','A2','C3','A3','B3'],
                       'main_runs':{'A1':{'raw_dir':'results/preliminary/load_pilot/A1-fixture'}}}
        (registry/'run_registry.json').write_text(json.dumps(self.registry))
        (self.root/'results/preliminary/experiment_reference.json').write_text(json.dumps({'reference':'fixture'}))
        binary=self.root/'bin'; binary.mkdir()
        for name,text in [('kubectl',KUBECTL),('git',GIT)]:
            path=binary/name; path.write_text(text); path.chmod(0o755)
        self.env=dict(os.environ, PATH=str(binary)+os.pathsep+os.environ['PATH'], FIXTURE_MODE='success')

    def tearDown(self):
        self.temp.cleanup()

    def execute(self, mode='success', label='B1', extra=()):
        env={**self.env,'FIXTURE_MODE':mode}
        return subprocess.run([sys.executable,'scripts/run_fixed_experiment.py','--label',label,*extra],
                              cwd=self.root,env=env,capture_output=True,text=True,timeout=15)

    def manifest(self):
        return json.loads((self.root/'results/experiments/load_comparison/B1-attempt-1/manifest.json').read_text())

    def test_success_links_preparation_baseline_and_load(self):
        result=self.execute()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        data=self.manifest()
        self.assertEqual(data['phase'],'recorded')
        self.assertTrue(data['preparation_completed'] and data['baseline_passed'])
        self.assertTrue(data['baseline_reference_matches'] and data['preload_identity_match'])
        self.assertTrue(data['execution_complete'] and data['linkage_valid'])
        self.assertTrue(all(data['linkage_checks'].values()))
        self.assertEqual(data['baseline_dir'],'results/preliminary/baseline/fixture-baseline')
        self.assertEqual(data['load_dir'],'results/preliminary/load_pilot/fixture-load')
        for phase in ('baseline','load'):
            self.assertTrue((self.root/data['execution_dir']/f'{phase}_console.log').is_file())
        first=self.root/'results/preliminary/load_pilot/A1-fixture/metadata.json'
        self.assertEqual(first.read_bytes(),self.a1_before)
        self.assertEqual(json.loads((self.root/'results/analysis/load_comparison/run_registry.json').read_text()),self.registry)

    def test_failed_baseline_never_launches_load(self):
        result=self.execute('baseline-fail')
        self.assertEqual(result.returncode,1,result.stdout+result.stderr)
        data=self.manifest()
        self.assertEqual(data['phase'],'baseline_failed')
        self.assertFalse(data['baseline_passed'])
        self.assertIsNone(data['load_dir'])
        self.assertFalse((self.root/'fixture-load-launched.txt').exists())

    def test_identity_change_after_baseline_blocks_load(self):
        result=self.execute('preload-change')
        self.assertEqual(result.returncode,1,result.stdout+result.stderr)
        data=self.manifest()
        self.assertTrue(data['baseline_passed'])
        self.assertFalse(data['preload_identity_match'])
        self.assertFalse((self.root/'fixture-load-launched.txt').exists())

    def test_service_failure_is_recorded_without_discarding_run(self):
        result=self.execute('service-fail')
        self.assertEqual(result.returncode,1,result.stdout+result.stderr)
        data=self.manifest()
        self.assertTrue(data['execution_complete'] and data['linkage_valid'])
        self.assertTrue(data['load_result']['request_measurements_valid'])
        self.assertFalse(data['load_result']['functional_success'])
        self.assertEqual(data['load_result']['errors'],4)
        self.assertEqual(data['load_exit_code'],1)

    def test_changed_load_identity_has_invalid_linkage_but_keeps_evidence(self):
        result=self.execute('load-change')
        self.assertEqual(result.returncode,1,result.stdout+result.stderr)
        data=self.manifest()
        self.assertEqual(data['phase'],'linkage_failed')
        self.assertFalse(data['linkage_checks']['pod_identities_match'])
        self.assertTrue((self.root/data['load_dir']/'summary.json').is_file())

    def test_changed_payload_has_invalid_linkage(self):
        result=self.execute('payload-change')
        self.assertEqual(result.returncode,1,result.stdout+result.stderr)
        self.assertFalse(self.manifest()['linkage_checks']['payload_matches_A1'])

    def test_load_before_baseline_has_invalid_linkage(self):
        result=self.execute('time-change')
        self.assertEqual(result.returncode,1,result.stdout+result.stderr)
        self.assertFalse(self.manifest()['linkage_checks']['baseline_finished_before_load'])

    def test_incomplete_load_still_has_durable_paths(self):
        result=self.execute('incomplete')
        self.assertEqual(result.returncode,1,result.stdout+result.stderr)
        data=self.manifest()
        self.assertEqual(data['phase'],'load_incomplete')
        self.assertIsNotNone(data['baseline_dir'])
        self.assertIsNotNone(data['load_dir'])
        self.assertFalse(data['execution_complete'])

    def test_repeated_command_reads_record_without_new_kubernetes_calls(self):
        self.assertEqual(self.execute().returncode,0)
        calls=(self.root/'fixture-calls.jsonl').read_bytes()
        before=(self.root/'results/experiments/load_comparison/B1-attempt-1/manifest.json').read_bytes()
        result=self.execute()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertIn('no preparation or load was repeated',result.stdout)
        self.assertEqual((self.root/'fixture-calls.jsonl').read_bytes(),calls)
        self.assertEqual((self.root/'results/experiments/load_comparison/B1-attempt-1/manifest.json').read_bytes(),before)

    def test_wrong_planned_slot_does_not_touch_kubernetes(self):
        result=self.execute(label='B2')
        self.assertEqual(result.returncode,1,result.stdout+result.stderr)
        self.assertIn('Next unregistered planned slot is B1',result.stderr)
        self.assertFalse((self.root/'fixture-calls.jsonl').exists())

    def test_changed_frozen_source_does_not_touch_kubernetes(self):
        (self.root/'load/locustfile.py').write_text('# changed source\n')
        result=self.execute()
        self.assertEqual(result.returncode,1,result.stdout+result.stderr)
        self.assertIn('Load implementation differs',result.stderr)
        self.assertFalse((self.root/'fixture-calls.jsonl').exists())

    def test_another_attempt_requires_documented_reason(self):
        result=self.execute(extra=('--attempt','2'))
        self.assertEqual(result.returncode,2,result.stdout+result.stderr)
        self.assertFalse((self.root/'fixture-calls.jsonl').exists())


if __name__=='__main__':
    unittest.main(verbosity=2)

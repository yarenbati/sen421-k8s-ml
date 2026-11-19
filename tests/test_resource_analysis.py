"""Known-answer saved-data fixtures; no cluster or inference execution."""

from datetime import datetime, timezone
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts/analyze_resources.py'
spec = importlib.util.spec_from_file_location('resource_analysis', SCRIPT)
analysis = importlib.util.module_from_spec(spec)
spec.loader.exec_module(analysis)
START = 1700000000.0


def iso(offset):
    return datetime.fromtimestamp(START + offset, timezone.utc).isoformat()


def api_spec():
    return {'name': 'api', 'image': 'sen421-ml:v1', 'resources': {
        'requests': {'cpu': '1', 'memory': '1Gi'},
        'limits': {'cpu': '1', 'memory': '1536Mi'}},
        'env': [{'name': 'APP_VERSION', 'value': 'v1'}]}


def deployment(replicas=1):
    return {'metadata': {'uid': 'deployment-uid'}, 'spec': {'replicas': replicas,
            'template': {'spec': {'containers': [api_spec()]}}}}


def hpa_snapshot():
    return {'metadata': {'uid': 'hpa-uid'}, 'spec': {
        'scaleTargetRef': {'name': 'sentiment-api', 'kind': 'Deployment', 'apiVersion': 'apps/v1'},
        'minReplicas': 1, 'maxReplicas': 3}}


def pod(name='api-a', *, ready=True, started=-300, state='running'):
    return {'metadata': {'name': name, 'uid': 'uid-' + name},
        'spec': {'containers': [api_spec()]}, 'status': {
        'phase': 'Running' if state == 'running' else 'Pending',
        'conditions': [{'type': 'Ready', 'status': 'True' if ready else 'False'}],
        'containerStatuses': [{'name': 'api', 'restartCount': 0,
            'containerID': 'container-' + name, 'imageID': 'image-digest',
            'state': {state: {'startedAt': iso(started)} if state == 'running' else {}}}]}}


def metric(name='api-a', *, stamp=30, window='30s', cpu='500m', memory='100Mi'):
    return {'metadata': {'name': name, 'namespace': 'sen421'}, 'timestamp': iso(stamp),
            'window': window, 'containers': [{'name': 'api', 'usage': {
                'cpu': cpu, 'memory': memory}}]}


def frame(collected, metrics=None, pods=None, hpa=False):
    row = {'collected_at_utc' if hpa else 'collected_at': iso(collected),
           'pod_metrics': {'items': metrics if metrics is not None else [metric()]}}
    if hpa:
        row.update(pods={'items': pods if pods is not None else [pod()]}, phase='load_process',
                   hpa=hpa_snapshot(), deployment=deployment(len(pods) if pods is not None else 1))
    return row


def default_frames():
    return [frame(-1), frame(5, [metric(stamp=-1, window='15s')]),
            frame(20, [metric(stamp=20)]), frame(35), frame(40),
            frame(55, [metric(stamp=50, window='15s', cpu='900m', memory='120Mi')]),
            frame(61, [metric(stamp=60)])]


class ResourceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='resource-analysis-')
        self.root = Path(self.temp.name)
        self.run = self.root / 'raw-run'
        self.run.mkdir()
        self.write_run()

    def tearDown(self):
        self.temp.cleanup()

    def write(self, name, value):
        (self.run/name).write_text(json.dumps(value), encoding='utf-8')

    def frames(self, values):
        (self.run/'resource_samples.jsonl').write_text(
            ''.join(json.dumps(value)+'\n' for value in values), encoding='utf-8')

    def write_run(self, case='A', rows=None):
        pods = [pod('api-'+suffix) for suffix in ('abc' if case == 'B' else 'a')]
        expected = {p['metadata']['name']: {
            'uid': p['metadata']['uid'], 'container_id': p['status']['containerStatuses'][0]['containerID'],
            'image_id': 'image-digest'} for p in pods}
        metadata = ({'protocol_version': 'hpa-pilot-1', 'initial_pod': pods[0]['metadata'],
                     'hpa_spec': hpa_snapshot()['spec']}
                    if case == 'C' else {'protocol_version': 2, 'replicas': len(pods), 'expected_pods': expected})
        self.write('metadata.json', metadata)
        self.write('client_timing.json', {'test_started_at_epoch_s': START,
            'active_generation_s': 60, 'elapsed_test_to_stop_s': 60.5,
            'test_stopped_at_epoch_s': START+60.5})
        self.write('summary.json', {'complete': True, 'valid': True,
            'request_measurements_valid': True, 'resource_measurements_valid': True,
            'functional_success': True, 'measurement_issues': [], 'functional_issues': []})
        self.write('pods_before.json', {'items': pods})
        self.write('pods_after.json', {'items': pods})
        self.write('deployment_before.json', deployment(len(pods)))
        self.write('deployment_after.json', deployment(len(pods)))
        self.write('hpas_before.json', {'items': [hpa_snapshot()] if case == 'C' else []})
        if case == 'C':
            self.write('hpa_after.json', hpa_snapshot())
        else:
            self.write('hpas_after.json', {'items': []})
        self.frames(rows if rows is not None else default_frames())

    def result(self, case='A'):
        return analysis.analyze(self.run, case)

    def test_known_mean_and_duplicate_deduplication(self):
        summary, rows = self.result()
        self.assertTrue(summary['resource_summary_available'])
        self.assertEqual(summary['collection_attempts_total'], 7)
        self.assertEqual(summary['collection_attempts_in_active_interval'], 5)
        self.assertEqual(summary['complete_aggregate_observations'], 3)
        self.assertEqual(summary['distinct_eligible_aggregates'], 2)
        self.assertAlmostEqual(summary['sampled_total_cpu_cores']['mean'], .7)
        self.assertAlmostEqual(summary['sampled_total_cpu_cores']['maximum'], .9)
        self.assertEqual(summary['sampled_total_working_set_mib'], {'mean': 110, 'maximum': 120})
        diagnostics = summary['temporal_diagnostics']
        self.assertAlmostEqual(diagnostics['complete_collection_fraction'], 3/5)
        self.assertAlmostEqual(diagnostics['excluded_collection_fraction'], 2/5)
        self.assertEqual(diagnostics['first_new_eligible_collection_offset_s'], 35)
        self.assertEqual(diagnostics['last_new_eligible_collection_offset_s'], 55)
        self.assertEqual(diagnostics['leading_gap_to_first_new_eligible_collection_s'], 35)
        self.assertEqual(diagnostics['trailing_gap_since_last_new_eligible_collection_s'], 5)
        self.assertEqual(diagnostics['largest_gap_including_boundaries_s'], 35)
        self.assertEqual(diagnostics['bins_with_new_eligible_aggregates'], 2)
        self.assertFalse(summary['full_run_time_average_available'])
        self.assertEqual(summary['temporal_representativeness'], 'not_certified')
        self.assertFalse(rows[0]['in_active_window'])
        self.assertFalse(rows[-1]['in_active_window'])
        self.assertFalse(rows[4]['distinct'])

    def test_maximum_of_totals_not_sum_of_pod_maxima(self):
        rows = [frame(35+i*5, [metric('api-'+name, stamp=30+i*5,
                    cpu='900m' if i == j else '100m')
                for j, name in enumerate('abc')]) for i in range(3)]
        self.write_run('B', rows)
        summary, _ = self.result('B')
        self.assertTrue(summary['resource_summary_available'])
        self.assertAlmostEqual(summary['sampled_total_cpu_cores']['maximum'], 1.1)
        self.assertAlmostEqual(summary['sampled_total_cpu_cores']['mean'], 1.1)
        self.assertEqual(summary['sampled_total_working_set_mib']['maximum'], 300)

    def test_hpa_running_not_ready_is_included_and_missing_is_not_zero(self):
        first = frame(35, hpa=True)
        pods = [pod(), pod('api-b', ready=False, started=32)]
        second = frame(55, [metric(stamp=50, window='15s'),
                            metric('api-b', stamp=50, window='10s', cpu='800m', memory='200Mi')], pods, True)
        incomplete = frame(58, [metric(stamp=55, window='15s')], pods, True)
        self.write_run('C', [first, second, incomplete])
        summary, rows = self.result('C')
        self.assertTrue(summary['resource_summary_available'])
        self.assertAlmostEqual(summary['sampled_total_cpu_cores']['maximum'], 1.3)
        self.assertEqual(summary['sampled_total_working_set_mib']['maximum'], 300)
        self.assertEqual(rows[1]['running_api_containers'], 2)
        self.assertFalse(rows[2]['aggregate_complete'])
        self.assertIsNone(rows[2]['total_cpu_cores'])
        self.assertIn('Missing running-container', rows[2]['reason'])
        self.assertFalse(summary['analysis_integrity_issues'])
        self.assertEqual(rows[2]['exclusion_kind'], 'unavailable_or_boundary_filtered_metric')

    def test_waiting_container_not_counted_as_running(self):
        self.write_run('C', [frame(35, hpa=True), frame(55,
            [metric(stamp=50, window='15s')], [pod(), pod('api-b', state='waiting')], True)])
        summary, rows = self.result('C')
        self.assertTrue(summary['resource_summary_available'])
        self.assertEqual(rows[1]['running_api_containers'], 1)
        self.assertAlmostEqual(summary['sampled_total_cpu_cores']['maximum'], .5)

    def test_window_predating_current_hpa_container_is_excluded(self):
        self.write_run('C', [frame(35, hpa=True), frame(55,
            [metric(stamp=50, window='15s'), metric('api-b', stamp=50, window='10s')],
            [pod(), pod('api-b', started=45)], True)])
        summary, rows = self.result('C')
        self.assertFalse(summary['resource_summary_available'])
        self.assertIn('predates current container', rows[1]['reason'])

    def test_raw_metrics_units_and_go_duration(self):
        self.assertAlmostEqual(analysis.quantity('999536799n'), .999536799)
        self.assertEqual(analysis.quantity('358400Ki') / 1024**2, 350)
        self.assertAlmostEqual(analysis.seconds('30.001s'), 30.001)
        self.assertEqual(analysis.seconds('1m2s'), 62)
        with self.assertRaises(ValueError):
            analysis.quantity('NaN')
        with self.assertRaises(ValueError):
            analysis.seconds('0s')

    def test_two_observations_clustered_at_end_do_not_certify_whole_run(self):
        timing = json.loads((self.run/'client_timing.json').read_text())
        timing.update(active_generation_s=180, elapsed_test_to_stop_s=180.5,
                      test_stopped_at_epoch_s=START+180.5)
        self.write('client_timing.json', timing)
        self.frames([frame(151, [metric(stamp=150, window='15s')]),
                     frame(156, [metric(stamp=155, window='15s')])])
        summary, _ = self.result()
        self.assertTrue(summary['eligible_observation_summary_available'])
        self.assertFalse(summary['full_run_time_average_available'])
        self.assertEqual(summary['temporal_representativeness'], 'not_certified')
        diagnostics = summary['temporal_diagnostics']
        self.assertEqual(diagnostics['bins_with_new_eligible_aggregates'], 1)
        self.assertEqual(diagnostics['largest_gap_including_boundaries_s'], 151)
        self.assertEqual(diagnostics['first_new_eligible_collection_offset_s'], 151)

    def test_no_observations_has_full_interval_gap(self):
        self.frames([])
        summary, _ = self.result()
        self.assertFalse(summary['eligible_observation_summary_available'])
        diagnostics = summary['temporal_diagnostics']
        self.assertIsNone(diagnostics['complete_collection_fraction'])
        self.assertEqual(diagnostics['largest_gap_including_boundaries_s'], 60)
        self.assertEqual(diagnostics['bins_with_new_eligible_aggregates'], 0)

    def test_time_bin_boundaries_do_not_double_count(self):
        self.frames([frame(30), frame(60, [metric(stamp=60, window='15s')])])
        summary, _ = self.result()
        bins = summary['temporal_diagnostics']['equal_time_bins']
        self.assertEqual(sum(row['collection_attempts'] for row in bins), 2)
        self.assertEqual(bins[3]['collection_attempts'], 1)
        self.assertEqual(bins[5]['collection_attempts'], 1)

    def hpa_good_frames(self):
        return [frame(35, hpa=True), frame(40, [metric(stamp=35)], hpa=True)]

    def test_hpa_image_mismatch_is_global_despite_two_good_observations(self):
        rows = self.hpa_good_frames()
        changed = pod('api-b', started=30)
        changed['status']['containerStatuses'][0]['imageID'] = 'different-image'
        rows.append(frame(55, [metric(stamp=50), metric('api-b', stamp=50, window='15s')],
                          [pod(), changed], True))
        self.write_run('C', rows)
        summary, timeline = self.result('C')
        self.assertEqual(summary['distinct_eligible_aggregates'], 2)
        self.assertFalse(summary['eligible_observation_summary_available'])
        self.assertTrue(any('image differs' in reason for reason in summary['analysis_integrity_issues']))
        self.assertEqual(timeline[-1]['exclusion_kind'], 'integrity_issue')

    def test_hpa_uid_change_is_global_despite_two_good_observations(self):
        rows = self.hpa_good_frames()
        changed = pod()
        changed['metadata']['uid'] = 'new-pod-uid'
        rows.append(frame(55, [metric(stamp=50)], [changed], True))
        self.write_run('C', rows)
        summary, _ = self.result('C')
        self.assertFalse(summary['resource_summary_available'])
        self.assertTrue(any('container identity changed' in reason for reason in summary['analysis_integrity_issues']))

    def test_hpa_container_change_is_global_despite_two_good_observations(self):
        rows = self.hpa_good_frames()
        changed = pod()
        changed['status']['containerStatuses'][0]['containerID'] = 'replacement'
        rows.append(frame(55, [metric(stamp=50)], [changed], True))
        self.write_run('C', rows)
        summary, _ = self.result('C')
        self.assertFalse(summary['resource_summary_available'])
        self.assertTrue(summary['analysis_integrity_issues'])

    def test_hpa_template_change_is_global(self):
        rows = self.hpa_good_frames()
        changed = frame(55, [metric(stamp=50)], hpa=True)
        changed['deployment']['spec']['template']['spec']['containers'][0]['env'][0]['value'] = 'v2'
        rows.append(changed)
        self.write_run('C', rows)
        summary, _ = self.result('C')
        self.assertFalse(summary['resource_summary_available'])
        self.assertTrue(any('pod template changed' in reason for reason in summary['analysis_integrity_issues']))

    def test_hpa_controller_configuration_change_is_global(self):
        rows = self.hpa_good_frames()
        changed = frame(55, [metric(stamp=50)], hpa=True)
        changed['hpa']['spec']['maxReplicas'] = 4
        rows.append(changed)
        self.write_run('C', rows)
        summary, _ = self.result('C')
        self.assertFalse(summary['resource_summary_available'])
        self.assertTrue(any('HPA identity or specification' in reason for reason in summary['analysis_integrity_issues']))

    def test_pod_workload_configuration_mismatch_is_global(self):
        rows = self.hpa_good_frames()
        changed = pod()
        changed['spec']['containers'][0]['resources']['limits']['cpu'] = '2'
        rows.append(frame(55, [metric(stamp=50)], [changed], True))
        self.write_run('C', rows)
        summary, _ = self.result('C')
        self.assertFalse(summary['resource_summary_available'])
        self.assertTrue(any('configuration differs' in reason for reason in summary['analysis_integrity_issues']))

    def test_fixed_template_change_is_global(self):
        changed = deployment()
        changed['spec']['template']['spec']['containers'][0]['image'] = 'sen421-ml:v2'
        self.write('deployment_after.json', changed)
        summary, _ = self.result()
        self.assertFalse(summary['resource_summary_available'])
        self.assertTrue(any('pod template changed' in reason for reason in summary['analysis_integrity_issues']))

    def test_active_hpa_in_fixed_case_is_global(self):
        self.write('hpas_after.json', {'items': [hpa_snapshot()]})
        summary, _ = self.result()
        self.assertFalse(summary['resource_summary_available'])
        self.assertTrue(any('HPA controls' in reason for reason in summary['analysis_integrity_issues']))

    def test_missing_saved_control_is_not_silently_ignored(self):
        (self.run/'deployment_after.json').unlink()
        summary, _ = self.result()
        self.assertFalse(summary['resource_summary_available'])
        self.assertTrue(any('control unavailable' in reason for reason in summary['analysis_integrity_issues']))

    def test_future_clock_beyond_existing_tolerance_is_global(self):
        self.frames([frame(35, [metric(stamp=50)]), frame(55, [metric(stamp=55)])])
        summary, _ = self.result()
        self.assertTrue(any('clock is over ten seconds' in reason for reason in summary['analysis_integrity_issues']))

    def test_future_clock_issue_not_hidden_by_active_boundary(self):
        self.frames([frame(55, [metric(stamp=70)])])
        summary, rows = self.result()
        self.assertTrue(any('clock is over ten seconds' in reason for reason in summary['analysis_integrity_issues']))
        self.assertEqual(rows[0]['exclusion_kind'], 'integrity_issue')

    def test_accepted_cpu_windows_are_exposed(self):
        _, rows = self.result()
        windows = json.loads(rows[3]['metric_windows'])
        self.assertEqual(windows[0]['cpu_window_start_offset_s'], 0)
        self.assertEqual(windows[0]['cpu_window_end_offset_s'], 30)
        self.assertEqual(windows[0]['metric_offset_s'], 30)

    def test_baseline_drain_and_cooldown_excluded(self):
        rows = default_frames()
        for collected in (-15, 60.1, 120):
            rows.append(frame(collected, [metric(cpu='999', memory='100Gi')]))
        self.frames(rows)
        summary, _ = self.result()
        self.assertAlmostEqual(summary['sampled_total_cpu_cores']['maximum'], .9)
        self.assertEqual(summary['sampled_total_working_set_mib']['maximum'], 120)

    def test_cpu_window_crossing_boundary_excluded(self):
        self.frames([frame(20, [metric(stamp=20)]), frame(35)])
        summary, rows = self.result()
        self.assertFalse(summary['resource_summary_available'])
        self.assertIn('CPU window starts before', rows[0]['reason'])
        self.assertIsNone(summary['sampled_total_cpu_cores']['mean'])

    def test_future_metric_excluded(self):
        self.frames([frame(35, [metric(stamp=40)]), frame(55)])
        summary, rows = self.result()
        self.assertFalse(summary['resource_summary_available'])
        self.assertIn('after collection', rows[0]['reason'])

    def test_stale_metric_excluded(self):
        timing = json.loads((self.run/'client_timing.json').read_text())
        timing.update(active_generation_s=180, elapsed_test_to_stop_s=180.5,
                      test_stopped_at_epoch_s=START+180.5)
        self.write('client_timing.json', timing)
        self.frames([frame(110, [metric(stamp=40)])])
        _, rows = self.result()
        self.assertIn('Stale metric', rows[0]['reason'])

    def test_conflicting_duplicate_invalidates_summary(self):
        self.frames([frame(35), frame(40, [metric(cpu='600m')]),
                     frame(55, [metric(stamp=50)])])
        summary, rows = self.result()
        self.assertFalse(summary['resource_summary_available'])
        self.assertTrue(summary['analysis_integrity_issues'])
        self.assertIn('Conflicting duplicate', rows[1]['reason'])

    def test_restart_does_not_get_false_fixed_resource_summary(self):
        after = {'items': [pod()]}
        after['items'][0]['status']['containerStatuses'][0]['restartCount'] = 1
        self.write('pods_after.json', after)
        summary, _ = self.result()
        self.assertFalse(summary['resource_summary_available'])
        self.assertIn('identity check failed', summary['analysis_integrity_issues'][0])

    def test_fixed_replacement_identity_invalidates_summary(self):
        after = {'items': [pod()]}
        after['items'][0]['metadata']['uid'] = 'replacement'
        self.write('pods_after.json', after)
        summary, _ = self.result()
        self.assertFalse(summary['resource_summary_available'])

    def test_clock_step_invalidates_window_selection(self):
        timing = json.loads((self.run/'client_timing.json').read_text())
        timing['test_stopped_at_epoch_s'] += 5
        self.write('client_timing.json', timing)
        summary, _ = self.result()
        self.assertFalse(summary['resource_summary_available'])
        self.assertEqual(summary['clock_wall_minus_monotonic_s'], 5)

    def test_missing_collection_time_is_recorded(self):
        rows = default_frames()
        rows[3].pop('collected_at')
        self.frames(rows)
        summary, _ = self.result()
        self.assertFalse(summary['resource_summary_available'])
        self.assertIn('Unknown collection time', summary['analysis_integrity_issues'][0])

    def test_semantic_service_failure_does_not_discard_resources(self):
        self.write('summary.json', {'complete': True, 'valid': True,
                   'functional_success': False, 'functional_issues': ['HTTP failures: 100']})
        summary, _ = self.result()
        self.assertTrue(summary['resource_summary_available'])
        self.assertFalse(summary['source_runner_status']['functional_success'])

    def test_wrong_case_rejected(self):
        with self.assertRaisesRegex(ValueError, 'Case B requires'):
            self.result('B')

    def test_metadata_identity_mismatch_rejected(self):
        metadata = json.loads((self.run/'metadata.json').read_text())
        metadata['expected_pods']['api-a']['uid'] = 'other'
        self.write('metadata.json', metadata)
        with self.assertRaisesRegex(ValueError, 'metadata and initial'):
            self.result()

    def test_missing_data_not_silently_zero(self):
        self.frames([frame(35, []), frame(55, [])])
        summary, rows = self.result()
        self.assertFalse(summary['resource_summary_available'])
        self.assertIsNone(summary['sampled_total_working_set_mib']['maximum'])
        self.assertTrue(all(row['total_cpu_cores'] is None for row in rows))

    def test_nginx_metrics_not_in_api_totals(self):
        rows = default_frames()
        for row in rows:
            row['pod_metrics']['items'].append(metric('nginx-proxy', cpu='999', memory='100Gi'))
        self.frames(rows)
        summary, _ = self.result()
        self.assertAlmostEqual(summary['sampled_total_cpu_cores']['maximum'], .9)

    def test_zero_usage_is_a_valid_reading(self):
        self.frames([frame(35, [metric(cpu='0', memory='0')]),
                     frame(55, [metric(stamp=50, cpu='0', memory='0')])])
        summary, _ = self.result()
        self.assertTrue(summary['resource_summary_available'])
        self.assertEqual(summary['sampled_total_cpu_cores']['mean'], 0)

    def test_cli_persists_derived_files_and_preserves_inputs(self):
        before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.run.iterdir()}
        output = self.root/'derived'
        result = subprocess.run([sys.executable, str(SCRIPT), str(self.run), '--case', 'A',
                                 '--output-dir', str(output)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = json.loads(result.stdout)
        self.assertEqual(summary, json.loads((output/'resource_summary.json').read_text()))
        self.assertTrue((output/'resource_observations.csv').is_file())
        self.assertTrue((output/'resource_time_bins.csv').is_file())
        self.assertEqual(before, {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.run.iterdir()})
        self.assertEqual(before, summary['input_sha256'])

    def test_cli_rejects_output_inside_raw_run(self):
        result = subprocess.run([sys.executable, str(SCRIPT), str(self.run), '--case', 'A',
                                 '--output-dir', str(self.run/'derived')], capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn('outside the raw run', result.stderr)
        self.assertFalse((self.run/'derived').exists())

    def test_cli_unavailable_measurements_still_write_explanations(self):
        self.frames([frame(35, [])])
        output = self.root/'unavailable'
        result = subprocess.run([sys.executable, str(SCRIPT), str(self.run), '--case', 'A',
                                 '--output-dir', str(output)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 1, result.stderr)
        summary = json.loads(result.stdout)
        self.assertTrue(summary['analysis_complete'])
        self.assertFalse(summary['resource_summary_available'])
        self.assertTrue(summary['in_window_exclusion_reasons'])


if __name__ == '__main__':
    unittest.main(verbosity=2)

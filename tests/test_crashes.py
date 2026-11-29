"""Tests for the SpringBoard crash notice.

Run from the repository root:

    python3 -m unittest discover -s tests -v

They use temporary state, configuration and report folders only. They never
touch the shared scheduler state or ~/Library/Logs/DiagnosticReports.
"""
import contextlib
import importlib.util
import json
import os
from pathlib import Path
import shlex
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from sim_manager import cli, crashes  # noqa: E402
from sim_manager.core import Manager  # noqa: E402

UDID = 'AAAAAAAA-BBBB-4CCC-8DDD-EEEEEEEEEEEE'
OTHER = '11111111-2222-4333-8444-555555555555'
XCT = '__66-[XCTAutomationSession initWithAccessibilityFramework:dataSource:]_block_invoke'
RUN_KEYS = {'resource_id', 'resource_ids', 'count', 'exit_code', 'released', 'requeues', 'requeue_required', 'mode'}
NOTICE = 'SIMULATOR CRASH during this lease'
LAG = crashes.CAPTURE_LAG_SECONDS


def stamp(epoch):
    """A capture time as macOS writes it, to a ten-thousandth of a second."""
    local = time.localtime(epoch)
    return '%s.%04d %s' % (time.strftime('%Y-%m-%d %H:%M:%S', local), int(epoch % 1 * 10000),
                           time.strftime('%z', local))


def write_report(directory, epoch, udid=UDID, process='SpringBoard', symbol=XCT,
                 image='XCTAutomationSupport', truncate=False, coalition=None, name=None):
    """Write a crash report shaped like the .ips files macOS produces."""
    body = {'procName': process,
            'coalitionName': coalition or 'com.apple.CoreSimulator.SimDevice.' + udid,
            'captureTime': stamp(epoch), 'faultingThread': 1,
            'threads': [{'frames': []}, {'triggered': True, 'frames': [{'imageIndex': 1, 'symbol': symbol}]}],
            'usedImages': [{'name': 'SpringBoard'}, {'name': image}]}
    text = json.dumps({'app_name': process, 'bug_type': '309'}) + '\n' + json.dumps(body, indent=2)
    if truncate:
        text = text[:text.index('"threads"')]
    path = Path(directory) / (name or '%s-%s.ips' % (process, time.strftime('%Y-%m-%d-%H%M%S', time.localtime(epoch))))
    path.write_text(text)
    return path


def lease(created, ended, udid=UDID, kind='ios', resource_id='ios-test', previous_release=None):
    return {'resource': {'id': resource_id, 'kind': kind, 'udid': udid}, 'resource_id': resource_id,
            'created': created, 'ended': ended, 'previous_release': previous_release,
            'session': 'task', 'project': '/project', 'pool': kind}


class Reports(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.t0 = time.time() - 300

    def test_reads_the_fields_the_notice_needs(self):
        report = crashes.read_report(write_report(self.dir, self.t0))
        self.assertEqual((report['process'], report['udid'], report['image'], report['symbol'], report['complete']),
                         ('SpringBoard', UDID, 'XCTAutomationSupport', XCT, True))
        self.assertAlmostEqual(report['captured'], self.t0, delta=.001)

    def test_a_report_still_being_written_is_identified(self):
        report = crashes.read_report(write_report(self.dir, self.t0, truncate=True))
        self.assertEqual((report['process'], report['udid'], report['symbol'], report['complete']),
                         ('SpringBoard', UDID, None, False))
        self.assertAlmostEqual(report['captured'], self.t0, delta=.001)

    def test_a_report_of_a_mac_process_is_ignored(self):
        self.assertIsNone(crashes.read_report(write_report(self.dir, self.t0, coalition='com.apple.Finder')))

    def test_scan_keeps_this_device_from_the_given_time_on(self):
        write_report(self.dir, self.t0 + 30, name='SpringBoard-inside.ips')
        write_report(self.dir, self.t0 + 200, name='SpringBoard-later.ips')
        write_report(self.dir, self.t0 + 30, udid=OTHER, name='SpringBoard-other-device.ips')
        write_report(self.dir, self.t0 - 60, name='SpringBoard-before.ips')
        write_report(self.dir, self.t0 + 30, process='backboardd', name='backboardd-inside.ips')
        (self.dir / 'SpringBoard-garbage.ips').write_text('not a report')
        found = crashes.scan([UDID.lower()], self.t0, self.dir)
        self.assertEqual([Path(r['path']).name for r in found], ['SpringBoard-inside.ips', 'SpringBoard-later.ips'])

    def test_scan_skips_files_written_before_the_lease_without_reading_them(self):
        old = write_report(self.dir, self.t0 + 30)
        os.utime(old, (self.t0 - 500, self.t0 - 500))
        with mock.patch.object(crashes, 'read_report', side_effect=AssertionError('should not be read')):
            self.assertEqual(crashes.scan([UDID], self.t0, self.dir), [])

    def test_a_missing_folder_means_no_reports(self):
        self.assertEqual(crashes.scan([UDID], self.t0, self.dir / 'absent'), [])

    @unittest.skipIf(os.geteuid() == 0, 'root can read any folder')
    def test_an_unreadable_folder_is_an_error_not_a_clean_result(self):
        locked = self.dir / 'locked'
        locked.mkdir()
        os.chmod(locked, 0)
        self.addCleanup(os.chmod, locked, 0o700)
        with self.assertRaises(crashes.Unreadable):
            crashes.scan([UDID], self.t0, locked)


class SpringBoardProcess(unittest.TestCase):
    LISTING = '\n'.join([
        '  501     1 Fri Nov 13 18:55:58 2026 launchd_sim /Users/x/Library/Developer/CoreSimulator/Devices/%s/data/var/run/launchd_bootstrap.plist' % UDID,
        '  502     1 Sat Nov 14 17:22:24 2026 launchd_sim /Users/x/Library/Developer/CoreSimulator/Devices/%s/data/var/run/launchd_bootstrap.plist' % OTHER,
        '  778   502 Sun Nov 15 09:00:00 2026 /Library/Developer/CoreSimulator/Volumes/iOS_23F77/Library/Developer/CoreSimulator/Profiles/Runtimes/iOS 26.5.simruntime/Contents/Resources/RuntimeRoot/System/Library/CoreServices/SpringBoard.app/SpringBoard',
        '  777   501 Sun Nov 29 10:01:32 2026 /Library/Developer/CoreSimulator/Volumes/iOS_23F77/Library/Developer/CoreSimulator/Profiles/Runtimes/iOS 26.5.simruntime/Contents/Resources/RuntimeRoot/System/Library/CoreServices/SpringBoard.app/SpringBoard',
        '  779   501 Sun Nov 29 10:01:40 2026 /usr/libexec/testmanagerd',
    ])

    def test_finds_the_springboard_of_the_requested_device(self):
        expected = time.mktime(time.strptime('Sun Nov 29 10:01:32 2026', '%a %b %d %H:%M:%S %Y'))
        self.assertEqual(crashes.springboard_started(UDID.lower(), self.LISTING), expected)
        expected = time.mktime(time.strptime('Sun Nov 15 09:00:00 2026', '%a %b %d %H:%M:%S %Y'))
        self.assertEqual(crashes.springboard_started(OTHER, self.LISTING), expected)

    def test_unknown_device_or_unparsable_listing_is_none(self):
        self.assertIsNone(crashes.springboard_started('99999999-0000-4000-8000-000000000000', self.LISTING))
        self.assertIsNone(crashes.springboard_started(UDID, 'garbage\n\n1 2 3'))

    def test_reads_the_real_process_list_without_error(self):
        self.assertIsNone(crashes.springboard_started('99999999-0000-4000-8000-000000000000'))


class During(unittest.TestCase):
    """One lease from t0 to end; the check starts the moment its work ends."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.t0 = time.time() - 300
        self.end = self.t0 + 60
        self.now = self.end
        self.sleeps = 0
        self.on_sleep = {}

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps += 1
        self.now += seconds
        action = self.on_sleep.get(self.sleeps)
        if action:
            action()

    def during(self, leases, started=None):
        with mock.patch.object(crashes, 'springboard_started', return_value=started):
            return crashes.during(leases, directory=self.dir, sleep=self.sleep, clock=self.clock)

    def names(self, leases, started=None):
        return [Path(r['path']).name for r in self.during(leases, started)]

    def test_devices_that_are_not_ios_are_not_checked(self):
        write_report(self.dir, self.t0 + 30)
        with mock.patch.object(crashes, 'springboard_started', side_effect=AssertionError('not for android')):
            self.assertEqual(crashes.during([lease(self.t0, self.end, kind='android')], directory=self.dir), [])

    def test_a_crash_during_the_lease_is_returned_with_its_resource(self):
        write_report(self.dir, self.t0 + 30)
        found = self.during([lease(self.t0, self.end)], started=self.t0 + 29)
        self.assertEqual([(r['resource_id'], r['process']) for r in found], [('ios-test', 'SpringBoard')])
        self.assertEqual(self.sleeps, 0)

    def test_no_restart_means_no_waiting(self):
        self.assertEqual(self.during([lease(self.t0, self.end)], started=self.t0 - 5000), [])
        self.assertEqual(self.during([lease(self.t0, self.end)], started=None), [])
        self.assertEqual(self.sleeps, 0)

    def test_a_restart_long_ago_without_a_report_is_not_waited_for(self):
        self.assertEqual(self.during([lease(self.t0, self.end)], started=self.t0 + 5), [])
        self.assertEqual(self.sleeps, 0)

    def test_waits_for_a_report_macos_has_not_finished_writing(self):
        crash = self.end - 5
        self.on_sleep[3] = lambda: write_report(self.dir, crash)
        found = self.during([lease(self.t0, self.end)], started=crash - 1)
        self.assertEqual(len(found), 1)
        self.assertEqual(self.sleeps, 3)

    def test_gives_up_when_no_report_arrives(self):
        started = self.end - 2
        self.assertEqual(self.during([lease(self.t0, self.end)], started=started), [])
        self.assertGreater(self.sleeps, 0)
        self.assertLessEqual(self.now, started + crashes.REPORT_DELAY_SECONDS + crashes.POLL_SECONDS)

    def test_a_second_crash_is_waited_for_even_when_the_first_is_known(self):
        write_report(self.dir, self.t0 + 10, name='SpringBoard-first.ips')
        second = self.end - 3
        self.on_sleep[2] = lambda: write_report(self.dir, second, name='SpringBoard-second.ips')
        self.assertEqual(self.names([lease(self.t0, self.end)], started=second),
                         ['SpringBoard-first.ips', 'SpringBoard-second.ips'])

    def test_an_unfinished_report_is_read_again_until_it_is_complete(self):
        crash = self.end - 5
        write_report(self.dir, crash, truncate=True, name='SpringBoard-x.ips')
        self.on_sleep[2] = lambda: write_report(self.dir, crash, name='SpringBoard-x.ips')
        found = self.during([lease(self.t0, self.end)], started=crash - 1)
        self.assertEqual([r['symbol'] for r in found], [XCT])
        self.assertEqual(self.sleeps, 2)

    def test_a_report_that_never_completes_is_still_reported(self):
        crash = self.end - 5
        write_report(self.dir, crash, truncate=True)
        found = self.during([lease(self.t0, self.end)], started=crash - 1)
        self.assertEqual([r['symbol'] for r in found], [None])
        self.assertGreater(self.sleeps, 0)
        self.assertLessEqual(self.now, crash + crashes.REPORT_DELAY_SECONDS + crashes.POLL_SECONDS)

    def test_a_crash_before_this_borrower_took_the_device_is_not_theirs(self):
        write_report(self.dir, self.t0 - 30)
        self.assertEqual(self.during([lease(self.t0, self.end)], started=self.t0 - 31), [])
        self.assertEqual(self.sleeps, 0)

    def test_a_crash_captured_just_after_the_work_ended_is_still_theirs(self):
        # The capture time trails the crash, so the last moments of the work show up slightly late.
        write_report(self.dir, self.end + LAG / 2, name='SpringBoard-late-capture.ips')
        write_report(self.dir, self.end + LAG + 1, name='SpringBoard-someone-elses.ips')
        self.now = self.end + LAG + 2
        self.assertEqual(self.names([lease(self.t0, self.end)]), ['SpringBoard-late-capture.ips'])

    def test_a_crash_at_a_handover_goes_to_the_previous_borrower_only(self):
        first = lease(self.t0, self.t0 + 50)
        released = self.t0 + 50.05
        second = lease(self.t0 + 50.2, self.end, previous_release=released)
        write_report(self.dir, self.t0 + 50.4)  # crashed in the first lease's last moment, captured after the handover
        self.assertEqual(len(self.during([first])), 1)
        self.assertEqual(self.during([second]), [])
        self.assertEqual(self.sleeps, 0)

    def test_without_a_recent_release_the_lease_owns_its_first_moments(self):
        write_report(self.dir, self.t0 + .4)
        self.assertEqual(len(self.during([lease(self.t0, self.end, previous_release=self.t0 - 600)])), 1)
        self.assertEqual(len(self.during([lease(self.t0, self.end)])), 1)

    def test_repeated_attempts_on_one_device_report_each_crash_once(self):
        attempts = [lease(self.t0, self.t0 + 20),
                    lease(self.t0 + 20.1, self.end, previous_release=self.t0 + 20.05)]
        write_report(self.dir, self.t0 + 10, name='SpringBoard-first-attempt.ips')
        write_report(self.dir, self.t0 + 21, name='SpringBoard-between.ips')
        write_report(self.dir, self.t0 + 40, name='SpringBoard-second-attempt.ips')
        self.assertEqual(self.names(attempts),
                         ['SpringBoard-first-attempt.ips', 'SpringBoard-between.ips', 'SpringBoard-second-attempt.ips'])

    def test_a_restart_explained_by_someone_elses_report_ends_the_wait(self):
        # The next borrower crashed SpringBoard right after taking over; its report is not ours.
        self.now = self.end + LAG
        theirs = self.end + LAG + .3
        self.on_sleep[2] = lambda: write_report(self.dir, theirs)
        self.assertEqual(self.during([lease(self.t0, self.end)], started=self.end + LAG - .1), [])
        self.assertEqual(self.sleeps, 2)

    def test_an_interrupt_during_the_wait_keeps_what_was_already_found(self):
        write_report(self.dir, self.t0 + 10, name='SpringBoard-first.ips')

        def interrupted(seconds):
            raise KeyboardInterrupt

        with mock.patch.object(crashes, 'springboard_started', return_value=self.end - 3):
            try:
                found = crashes.during([lease(self.t0, self.end)], directory=self.dir, sleep=interrupted,
                                       clock=self.clock)
            except KeyboardInterrupt:
                self.fail('the interrupt escaped, so what was already found is lost')
        self.assertEqual([Path(r['path']).name for r in found], ['SpringBoard-first.ips'])

    def test_without_waiting_it_reads_what_is_on_disk_and_returns(self):
        write_report(self.dir, self.t0 + 10)
        with mock.patch.object(crashes, 'springboard_started', side_effect=AssertionError('only needed to wait')):
            found = crashes.during([lease(self.t0, self.end)], directory=self.dir, sleep=self.sleep,
                                   clock=self.clock, wait=False)
        self.assertEqual(len(found), 1)
        self.assertEqual(self.sleeps, 0)

    def test_the_documented_limits(self):
        # The README and the usage reference quote these figures.
        self.assertEqual((crashes.CAPTURE_LAG_SECONDS, crashes.REPORT_DELAY_SECONDS), (2, 20))

    def test_each_device_of_a_group_uses_its_own_report(self):
        write_report(self.dir, self.t0 + 20, udid=OTHER, name='SpringBoard-b.ips')
        found = self.during([lease(self.t0, self.end, UDID, resource_id='ios-a'),
                             lease(self.t0, self.end, OTHER, resource_id='ios-b')], started=self.t0 - 5000)
        self.assertEqual([r['resource_id'] for r in found], ['ios-b'])


class Wording(unittest.TestCase):
    def record(self, **changes):
        report = {'path': '/reports/SpringBoard-x.ips', 'process': 'SpringBoard', 'udid': UDID,
                  'captured': time.time(), 'image': 'XCTAutomationSupport', 'symbol': XCT, 'resource_id': 'ios-test'}
        report.update(changes)
        return crashes.describe(report)

    def test_the_known_defect_is_named(self):
        record = self.record()
        self.assertIn('XCTAutomationSupport', record['known_defect'])
        self.assertEqual(record['crashed_in'], 'XCTAutomationSupport: ' + XCT)
        text = '\n'.join(crashes.notice([record]))
        for expected in (NOTICE, 'ios-test', '/reports/SpringBoard-x.ips', 'not the app under test'):
            self.assertIn(expected, text)
        json.dumps(record)

    def test_an_unknown_crash_is_reported_without_a_diagnosis(self):
        record = self.record(image='UIKitCore', symbol='-[UIView layoutSubviews]')
        self.assertIsNone(record['known_defect'])
        self.assertIn('crashed in: UIKitCore: -[UIView layoutSubviews]', '\n'.join(crashes.notice([record])))
        record = self.record(image=None, symbol=None)
        self.assertIsNone(record['crashed_in'])
        self.assertNotIn('crashed in', '\n'.join(crashes.notice([record])))

    def test_no_records_means_no_output(self):
        self.assertEqual(crashes.notice([]), [])


class PreviousRelease(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE events(time REAL, event TEXT, resource TEXT)')
        self.db.executemany('INSERT INTO events VALUES(?,?,?)', [
            (100, 'released', 'ios-a'), (150, 'acquired', 'ios-a'), (160, 'stale-reaped', 'ios-a'),
            (170, 'released', 'ios-b'), (180, 'simulator-crash', 'ios-a'), (300, 'released', 'ios-a')])

    def previous(self, resource_id, created):
        return cli.previous_release(mock.Mock(db=self.db), {'resource_id': resource_id, 'created': created})

    def test_it_is_the_last_release_of_that_device_before_the_lease(self):
        self.assertEqual(self.previous('ios-a', 120), 100)
        # A reaped lease counts. Another device's release, later releases and other events do not.
        self.assertEqual(self.previous('ios-a', 200), 160)
        self.assertEqual(self.previous('ios-b', 200), 170)
        self.assertIsNone(self.previous('ios-a', 50))
        self.assertIsNone(self.previous('ios-c', 200))

    def test_a_failing_lookup_means_unknown(self):
        self.db.execute('DROP TABLE events')
        self.assertIsNone(self.previous('ios-a', 200))


class Scheduler(unittest.TestCase):
    """A throwaway scheduler state with one iOS device and one GUI lane."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.state, self.reports, self.project = self.base / 'state', self.base / 'reports', self.base / 'project'
        for folder in (self.state, self.reports, self.project):
            folder.mkdir()
        self.config = self.base / 'config.json'
        self.write_config({'ios': {'capacity': 1, 'resources': [{'id': 'ios-test', 'kind': 'ios', 'udid': UDID}]},
                           'gui': {'capacity': 1, 'resources': [{'id': 'gui-test', 'kind': 'generic'}]}})
        # These tests are about the crash notice, not about the host this suite runs on: admission
        # must not depend on its memory, load or disk. The other scheduler tests do the same.
        manager = Manager(self.state, self.config)
        with manager.transaction():
            manager.db.execute("INSERT OR REPLACE INTO meta VALUES('controller',?)",
                               (json.dumps({'stage': 3, 'pressure': 'healthy', 'sampled_at': time.time() + 3600}),))
        manager.close()
        # A command that "crashes SpringBoard": it writes a report captured at that moment.
        self.crash = [sys.executable, str(Path(__file__).resolve()), '--write-report', str(self.reports), UDID]
        self.task = ('--session', 'task', '--project', str(self.project), '--timeout', '5')

    def write_config(self, pools):
        self.config.write_text(json.dumps({
            'version': 1, 'global_capacity': 2, 'lease_seconds': 30, 'poll_seconds': .05, 'mode': 'traditional',
            'monitor': {'daemon': False, 'sample_seconds': 1000, 'high_load_ratio': 1000, 'critical_load_ratio': 2000,
                        'low_memory_percent': .01, 'critical_memory_percent': .001,
                        'low_disk_gib': .001, 'critical_disk_gib': .0001},
            'pools': pools}))

    def env(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith('SIM_MANAGER_')}
        env['SIM_MANAGER_CRASH_REPORT_DIR'] = str(self.reports)
        return env

    def argv(self, *args, command=None):
        argv = [*args, '--state-dir', str(self.state), '--config', str(self.config)]
        return argv + ['--', *command] if command else argv

    def events(self):
        db = sqlite3.connect(self.state / 'state.sqlite3')
        try:
            return db.execute("SELECT resource,session,detail,project,pool FROM events WHERE event='simulator-crash'").fetchall()
        finally:
            db.close()


class CommandLine(Scheduler):
    """The real CLI, in its own process."""

    def cli(self, *args, command=None, **streams):
        return subprocess.run([sys.executable, str(ROOT / 'bin/sim-manager'), *self.argv(*args, command=command)],
                              text=True, timeout=120, env=self.env(), **(streams or {'capture_output': True}))

    def run_pool(self, pool, command, *extra, **streams):
        return self.cli('run', pool, *self.task, *extra, command=command, **streams)

    def test_a_run_without_a_crash_keeps_its_exact_result(self):
        write_report(self.reports, time.time() - 60)  # someone else's, a minute before this lease
        done = self.run_pool('ios', ['true'], '--json')
        self.assertEqual(done.returncode, 0, done.stderr)
        result = json.loads(done.stdout)
        self.assertEqual(set(result), RUN_KEYS)
        self.assertEqual((result['resource_id'], result['exit_code'], result['released']), ('ios-test', 0, True))
        self.assertEqual(done.stderr, '')
        self.assertEqual(self.events(), [])

    def test_a_crash_during_the_run_reaches_the_borrower(self):
        done = self.run_pool('ios', self.crash, '--json')
        self.assertEqual(done.returncode, 0, done.stderr)
        result = json.loads(done.stdout)
        self.assertEqual(set(result), RUN_KEYS | {'simulator_crashes'})
        crash, = result['simulator_crashes']
        self.assertEqual((crash['resource_id'], crash['process']), ('ios-test', 'SpringBoard'))
        self.assertTrue(Path(crash['report']).is_file())
        self.assertIn('XCTAutomationSupport', crash['known_defect'])
        self.assertIn(NOTICE + ': SpringBoard on ios-test', done.stderr)
        self.assertIn(crash['report'], done.stderr)
        self.assertEqual(self.events(), [('ios-test', 'task', 'SpringBoard ' + Path(crash['report']).name,
                                          str(self.project.resolve()), 'ios')])

    def test_the_next_borrower_is_not_told_about_it(self):
        first = self.run_pool('ios', self.crash, '--json')
        self.assertEqual(len(json.loads(first.stdout)['simulator_crashes']), 1)
        second = self.cli('run', 'ios', '--session', 'another-task', '--project', str(self.project),
                          '--timeout', '5', '--json', command=['true'])
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(set(json.loads(second.stdout)), RUN_KEYS)
        self.assertEqual(second.stderr, '')
        self.assertEqual(len(self.events()), 1)

    def test_a_failing_command_keeps_its_exit_status(self):
        done = self.run_pool('ios', ['sh', '-c', shlex.join(self.crash) + '; exit 7'], '--json')
        self.assertEqual(done.returncode, 7)
        result = json.loads(done.stdout)
        self.assertEqual((result['exit_code'], len(result['simulator_crashes'])), (7, 1))

    def test_without_json_the_notice_is_on_stderr_only(self):
        done = self.run_pool('ios', self.crash)
        self.assertEqual((done.returncode, done.stdout), (0, ''))
        self.assertIn(NOTICE, done.stderr)

    def test_repeated_attempts_get_one_notice_after_the_last_attempt(self):
        again = shlex.quote(str(self.base / 'second-attempt'))
        script = 'if [ -e %s ]; then exit 0; fi; touch %s; %s; exit 75' % (again, again, shlex.join(self.crash))
        done = self.run_pool('ios', ['sh', '-c', script], '--json', '--requeue-on-yield', '--max-requeues', '1')
        self.assertEqual(done.returncode, 0, done.stderr)
        result = json.loads(done.stdout)
        self.assertEqual((result['requeues'], len(result['simulator_crashes'])), (1, 1))
        self.assertEqual(done.stderr.count(NOTICE), 1)
        self.assertLess(done.stderr.index('rejoining the FIFO queue'), done.stderr.index(NOTICE))
        self.assertEqual(len(self.events()), 1)

    def test_every_device_of_a_group_is_checked(self):
        self.write_config({'ios': {'capacity': 2, 'resources': [{'id': 'ios-a', 'kind': 'ios', 'udid': UDID},
                                                                {'id': 'ios-b', 'kind': 'ios', 'udid': OTHER}]}})
        done = self.run_pool('ios', [*self.crash[:-1], OTHER], '--json', '--count', '2')
        self.assertEqual(done.returncode, 0, done.stderr)
        result = json.loads(done.stdout)
        self.assertEqual((result['count'], [crash['resource_id'] for crash in result['simulator_crashes']]),
                         (2, ['ios-b']))

    def test_a_lease_that_is_not_an_ios_device_is_not_checked(self):
        done = self.run_pool('gui', self.crash, '--json')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(set(json.loads(done.stdout)), RUN_KEYS)
        self.assertEqual(done.stderr, '')

    @unittest.skipIf(os.geteuid() == 0, 'root can read any folder')
    def test_a_failed_check_never_changes_the_run(self):
        os.chmod(self.reports, 0)
        self.addCleanup(os.chmod, self.reports, 0o700)
        done = self.run_pool('ios', ['sh', '-c', 'exit 3'], '--json')
        self.assertEqual(done.returncode, 3)
        result = json.loads(done.stdout)
        self.assertEqual(set(result), RUN_KEYS)
        self.assertEqual((result['exit_code'], result['released']), (3, True))
        self.assertIn('SpringBoard crash check skipped (Unreadable', done.stderr)

    def test_a_reader_that_stopped_listening_to_stderr_never_changes_the_run(self):
        reader, writer = os.pipe()
        os.close(reader)
        try:
            done = self.run_pool('ios', self.crash, '--json', stdout=subprocess.PIPE, stderr=writer)
        finally:
            os.close(writer)
        self.assertEqual(done.returncode, 0)
        self.assertEqual(len(json.loads(done.stdout)['simulator_crashes']), 1)

    def test_manual_release_reports_a_crash_too(self):
        def acquire():
            got = self.cli('acquire', 'ios', *self.task, '--owner-pid', str(os.getpid()), '--json')
            self.assertEqual(got.returncode, 0, got.stderr)
            return json.loads(got.stdout)['token']

        token = acquire()
        write_report(self.reports, time.time())
        loud = self.cli('release', token, '--json')
        self.assertEqual(loud.returncode, 0, loud.stderr)
        result = json.loads(loud.stdout)
        self.assertEqual((result['released'], len(result['simulator_crashes'])), (True, 1))
        self.assertIn(NOTICE, loud.stderr)

        again = self.cli('release', token, '--json')
        self.assertEqual(json.loads(again.stdout), {'released': False, 'reason': 'unknown-or-already-released'})
        self.assertEqual(again.stderr, '')

        quiet = self.cli('release', acquire(), '--json')
        self.assertEqual(json.loads(quiet.stdout), {'released': True, 'resource_id': 'ios-test'})
        self.assertEqual(quiet.stderr, '')


class InsideTheCommandLine(Scheduler):
    """The CLI in this process, for what cannot be seen from outside it."""

    def main(self, *args, command=None):
        for number in (signal.SIGTERM, signal.SIGHUP):  # main() installs its own handlers
            self.addCleanup(signal.signal, number, signal.getsignal(number) or signal.SIG_DFL)
        with open(self.base / 'stdout', 'w+') as out, open(self.base / 'stderr', 'w+') as err:
            with mock.patch.dict(os.environ, self.env(), clear=True), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(self.argv(*args, command=command))
            out.seek(0)
            err.seek(0)
            return code, out.read(), err.read()

    def leases_now(self):
        db = sqlite3.connect(self.state / 'state.sqlite3')
        try:
            return db.execute('SELECT COUNT(*) FROM leases').fetchone()[0]
        finally:
            db.close()

    def test_the_check_runs_after_release_and_knows_the_previous_release(self):
        seen = []

        def check(leases, **_):
            seen.append((self.leases_now(), leases))
            return []

        with mock.patch.object(crashes, 'during', side_effect=check):
            code, _, _ = self.main('run', 'ios', *self.task, '--json', command=['true'])
            self.assertEqual(code, 0)
            code, out, _ = self.main('acquire', 'ios', *self.task, '--owner-pid', str(os.getpid()), '--json')
            self.assertEqual(code, 0)
            self.assertEqual(self.leases_now(), 1)
            code, _, _ = self.main('release', json.loads(out)['token'], '--json')
            self.assertEqual(code, 0)
        self.assertEqual([held for held, _ in seen], [0, 0])
        (run_lease,), (manual_lease,) = (leases for _, leases in seen)
        self.assertIsNone(run_lease['previous_release'])
        self.assertLessEqual(run_lease['created'], run_lease['ended'])
        self.assertLessEqual(run_lease['ended'], manual_lease['previous_release'])
        self.assertLessEqual(manual_lease['previous_release'], manual_lease['created'])
        self.assertLessEqual(manual_lease['created'], manual_lease['ended'])

    def test_a_run_asks_for_the_previous_release_while_it_holds_the_lease(self):
        # The event log keeps only recent entries, so the answer must not wait until the check.
        held, real = [], cli.previous_release

        def asked(manager, lease):
            held.append(self.leases_now())
            return real(manager, lease)

        with mock.patch.object(cli, 'previous_release', side_effect=asked):
            code, _, _ = self.main('run', 'ios', *self.task, '--json', command=['true'])
        self.assertEqual((code, held), (0, [1]))

    def test_repeated_attempts_are_checked_once_after_the_last_one(self):
        checks = []
        with mock.patch.object(crashes, 'during', side_effect=lambda leases, **_: checks.append(leases) or []):
            code, out, _ = self.main('run', 'ios', *self.task, '--json', '--requeue-on-yield', '--max-requeues', '1',
                                     command=['sh', '-c', 'exit 75'])
        self.assertEqual((code, json.loads(out)['requeues']), (75, 1))
        self.assertEqual([len(leases) for leases in checks], [2])

    def test_without_any_stderr_the_notice_stays_out_of_the_result(self):
        # A process started with stderr closed has sys.stderr set to None, and print() would then use stdout.
        with open(self.base / 'stdout', 'w+') as out:
            with contextlib.redirect_stdout(out), mock.patch.object(sys, 'stderr', None):
                cli.say(['sim-manager: ' + NOTICE])
            out.seek(0)
            self.assertEqual(out.read(), '')

    def test_a_yielded_attempt_is_still_reported_when_the_next_one_never_starts(self):
        real_acquire, real_during, acquired, waited = cli.Manager.acquire, crashes.during, [], []

        def acquire(manager, *args, **options):
            acquired.append(args)
            if len(acquired) > 1:
                raise cli.ManagerError('Timed out in the queue')
            return real_acquire(manager, *args, **options)

        def during(leases, **options):
            waited.append(options.get('wait', True))
            return real_during(leases, **options)

        with mock.patch.object(cli.Manager, 'acquire', acquire), \
                mock.patch.object(crashes, 'during', side_effect=during):
            code, out, err = self.main('run', 'ios', *self.task, '--json', '--requeue-on-yield', '--max-requeues', '1',
                                       command=['sh', '-c', shlex.join(self.crash) + '; exit 75'])
        self.assertNotEqual(code, 0)
        self.assertIn('Timed out in the queue', json.loads(out)['error'])
        self.assertIn(NOTICE, err)
        self.assertEqual(waited, [False])
        self.assertEqual(self.leases_now(), 0)

    def test_interrupted_work_is_still_checked_without_waiting(self):
        def interrupted(*args, **options):
            write_report(self.reports, time.time())
            raise KeyboardInterrupt

        with mock.patch.object(cli, 'execute', side_effect=interrupted):
            code, _, err = self.main('run', 'ios', *self.task, '--json', command=['true'])
        self.assertEqual(code, 130)
        self.assertIn(NOTICE, err)
        self.assertEqual(self.leases_now(), 0)

    def test_an_interrupt_while_printing_keeps_the_crash_in_the_result(self):
        with mock.patch.object(cli, 'say', side_effect=KeyboardInterrupt):
            code, out, _ = self.main('run', 'ios', *self.task, '--json', command=self.crash)
        self.assertEqual((code, len(json.loads(out)['simulator_crashes'])), (0, 1))

    def test_an_interrupt_during_the_check_still_returns_the_result(self):
        with mock.patch.object(crashes, 'during', side_effect=KeyboardInterrupt):
            code, out, err = self.main('run', 'ios', *self.task, '--json', command=['sh', '-c', 'exit 7'])
        self.assertEqual(code, 7)
        result = json.loads(out)
        self.assertEqual((set(result), result['exit_code'], result['released']), (RUN_KEYS, 7, True))
        self.assertIn('SpringBoard crash check skipped (KeyboardInterrupt', err)
        self.assertEqual(self.leases_now(), 0)


class Bridge(Scheduler):
    """The MCP bridge in front of the real CLI: what a Codex task receives."""

    def setUp(self):
        super().setUp()
        spec = importlib.util.spec_from_file_location('simulator_manager_mcp_for_crash_tests',
                                                      ROOT / 'plugins/simulator-manager/scripts/mcp_server.py')
        self.mcp = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.mcp)
        launcher = self.base / 'sim-manager'
        launcher.write_text('#!/bin/sh\nexec %s "$@"\n' % shlex.join([sys.executable, str(ROOT / 'bin/sim-manager')]))
        launcher.chmod(0o755)
        (self.state / 'config.json').write_text(self.config.read_text())  # the bridge passes only the state folder
        self.environment = dict(self.env(), SIM_MANAGER_CLI=str(launcher), SIM_MANAGER_STATE_DIR=str(self.state))

    def tool(self, command, **options):
        with mock.patch.dict(os.environ, self.environment, clear=True):
            return self.mcp.invoke_tool('simulator_manager_run', {
                'platform': 'ios', 'session': 'task', 'project': str(self.project), 'boot': False,
                'queue_timeout_seconds': 5, 'command': command, **options})

    def test_a_passing_command_returns_the_crash_and_the_notice(self):
        result = self.tool(self.crash)
        self.assertEqual((result['exit_code'], len(result['simulator_crashes'])), (0, 1))
        self.assertIn(NOTICE, result['workload_output'])

    def test_a_long_failing_retried_command_still_ends_with_the_notice(self):
        # The crash is in the first attempt; the second prints more than the bridge keeps, then fails.
        again = shlex.quote(str(self.base / 'second-attempt'))
        script = ('if [ -e %s ]; then head -c %d /dev/zero | tr "\\0" x; echo; exit 9; fi; touch %s; %s; exit 75'
                  % (again, self.mcp.MAX_CAPTURE + 8000, again, shlex.join(self.crash)))
        with self.assertRaises(self.mcp.ToolError) as failed:
            self.tool(['sh', '-c', script], restartable=True, max_requeues=1)
        self.assertIn(NOTICE, str(failed.exception))
        self.assertEqual(len(self.events()), 1)


if __name__ == '__main__':
    if sys.argv[1:2] == ['--write-report']:
        write_report(sys.argv[2], time.time(), udid=sys.argv[3])
    else:
        unittest.main()

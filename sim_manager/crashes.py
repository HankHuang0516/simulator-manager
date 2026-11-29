"""Tell a borrower when SpringBoard crashed on its leased iOS Simulator.

SpringBoard is the simulator's home-screen process. When it crashes, the system
prompts it was showing disappear, so a UI test fails or times out in a way that
looks unrelated to any crash. macOS writes a report and shows a dialog on the
desktop, but nothing tells the task that was running the test. After leases are
released the CLI asks this module for reports captured while they were held.

A released device goes to the next borrower at once, so each report is given to
one lease only: the one whose work was under way when the crash was captured.

Everything here is read-only and best-effort. The CLI calls it only after
release and guards the call, so a failure cannot change a run's exit status,
its normal output or the release itself.
"""
import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import time

PROCESSES = ('SpringBoard',)
# A report's capture time trails the crash itself. In the reports this was
# written against, SpringBoard had already been relaunched 0.2 to 0.6 seconds
# before the capture time. A lease therefore keeps the crashes captured this
# long after its work ended, and leaves the ones captured this soon after the
# previous borrower's release to that borrower.
CAPTURE_LAG_SECONDS = 2
# `ps` start times, and modification times on some file systems, are whole seconds.
COARSE_SECONDS = 2
# A SpringBoard start this close to a report's capture time is that crash's relaunch.
RELAUNCH_SECONDS = 5
# macOS has been seen to take 11 seconds to finish writing a report.
REPORT_DELAY_SECONDS = 20
POLL_SECONDS = .5
# (image, part of the symbol, what it is) for crashes that are already understood.
KNOWN = (
    ('XCTAutomationSupport', 'XCTAutomationSession',
     "a known defect in the simulator runtime's XCTAutomationSupport, seen with the iOS 26.5 runtime "
     "and hit when a UI test queries SpringBoard, for example to handle a system permission alert"),
)
EFFECT = ("SpringBoard is the simulator's home-screen process, not the app under test. System prompts "
          "it was showing disappear when it crashes, so UI steps around that time can fail or time out "
          "for reasons unrelated to the app. Compare the failure time with the report and repeat the "
          "affected steps before concluding anything about the app.")


class Unreadable(Exception):
    """The crash-report folder exists but this process may not read it."""


def report_dir():
    # macOS has one fixed location; the override exists for tests.
    return Path(os.environ.get('SIM_MANAGER_CRASH_REPORT_DIR') or
                Path.home() / 'Library/Logs/DiagnosticReports')


def _epoch(text):
    for pattern in ('%Y-%m-%d %H:%M:%S.%f %z', '%Y-%m-%d %H:%M:%S %z'):
        try:
            return datetime.datetime.strptime(text.strip(), pattern).timestamp()
        except (AttributeError, ValueError):
            continue
    return None


def read_report(path):
    """Describe one .ips crash report of a simulator process, or return None."""
    path = Path(path)
    body = path.read_text(encoding='utf-8', errors='replace').partition('\n')[2]  # line 1 is a separate summary
    try:
        data = json.JSONDecoder().raw_decode(body.lstrip())[0]
    except ValueError:
        data = None  # still being written, or truncated
    complete = isinstance(data, dict)
    if not complete:
        data = {}

    def field(name):
        value = data.get(name)
        if isinstance(value, str):
            return value
        found = re.search(r'"%s"\s*:\s*"([^"]*)"' % name, body)
        return found.group(1) if found else None

    device = re.search(r'CoreSimulator\.SimDevice\.([0-9A-Fa-f-]{36})', field('coalitionName') or '')
    if not device:
        return None  # not a simulator process
    captured = _epoch(field('captureTime') or '')
    if captured is None:
        captured = path.stat().st_mtime
    image = symbol = None
    try:
        frame = data['threads'][data['faultingThread']]['frames'][0]
        symbol = frame.get('symbol')
        image = data['usedImages'][frame['imageIndex']].get('name')
    except (KeyError, IndexError, TypeError, AttributeError):
        pass
    return {'path': str(path), 'process': field('procName') or path.name.split('-')[0],
            'udid': device.group(1).upper(), 'captured': captured, 'image': image, 'symbol': symbol,
            'complete': complete}


def scan(udids, since, directory=None):
    """Reports for these simulator UDIDs captured at or after `since`, oldest first."""
    wanted = {str(u).upper() for u in udids if u}
    directory = Path(directory) if directory else report_dir()
    if directory.exists() and not os.access(directory, os.R_OK | os.X_OK):
        raise Unreadable(str(directory))
    found = []
    for process in PROCESSES:
        for path in sorted(directory.glob(process + '-*.ips')):
            try:
                if path.stat().st_mtime < since - COARSE_SECONDS:
                    continue  # a report is written after its capture, so this one is too old
                report = read_report(path)
            except OSError:
                continue
            if report and report['udid'] in wanted and report['captured'] >= since:
                found.append(report)
    return sorted(found, key=lambda r: r['captured'])


def springboard_started(udid, listing=None):
    """Start time of this simulator's SpringBoard process, or None if unknown."""
    if listing is None:
        try:
            listing = subprocess.run(['/bin/ps', '-axo', 'pid=,ppid=,lstart=,command='], capture_output=True,
                                     text=True, timeout=10, env={**os.environ, 'LC_ALL': 'C'}).stdout
        except (OSError, subprocess.SubprocessError):
            return None
    # pid, ppid, five lstart fields ("Sun Nov 29 10:01:32 2026"), then the command line.
    rows = [r for r in (line.split(None, 7) for line in listing.splitlines()) if len(r) == 8]
    marker = '/devices/%s/' % str(udid).lower()
    parents = {r[0] for r in rows if 'launchd_sim' in r[7] and marker in r[7].lower()}
    for r in rows:
        if r[1] in parents and r[7].endswith('/SpringBoard.app/SpringBoard'):
            try:
                return time.mktime(time.strptime(' '.join(r[2:7]), '%a %b %d %H:%M:%S %Y'))
            except (ValueError, OverflowError):
                return None
    return None


def during(leases, directory=None, sleep=time.sleep, clock=time.time, wait=True):
    """Crash reports captured on the iOS devices of these leases while they were held.

    Each lease is a result of Manager.acquire with two additions: 'ended', the
    time its work stopped, and optionally 'previous_release', the time the same
    device was last released before this lease began. Call this after releasing
    the leases.

    macOS finishes writing a report several seconds after the crash. If
    SpringBoard on one of the devices started around the time it was held and
    no report explains that yet, or a report is still incomplete, this waits
    for macOS, at most REPORT_DELAY_SECONDS after the event in question.
    Without `wait`, or once interrupted, it returns what is already on disk.
    """
    now = clock()
    held = {}
    for lease in leases:
        resource = lease.get('resource') or {}
        if resource.get('kind') != 'ios' or not resource.get('udid'):
            continue
        start = lease['created']
        if lease.get('previous_release') is not None:
            start = max(start, lease['previous_release'] + CAPTURE_LAG_SECONDS)
        held.setdefault(str(resource['udid']).upper(), []).append(
            (start, lease.get('ended', now) + CAPTURE_LAG_SECONDS, lease['resource_id']))
    if not held:
        return []
    earliest = min(start for spans in held.values() for start, _, _ in spans)

    def look():
        # Slightly older reports are read too: they can explain a restart without being ours.
        return scan(held, earliest - RELAUNCH_SECONDS - COARSE_SECONDS, directory)

    def mine(reports):
        found = []
        for report in reports:
            for start, end, resource_id in held[report['udid']]:
                if start <= report['captured'] <= end:
                    found.append(dict(report, resource_id=resource_id))
                    break
        return found

    restarts = {}

    def outstanding(reports):
        """The latest time worth waiting until, or None when nothing more is expected."""
        waits = [started + REPORT_DELAY_SECONDS for udid, started in restarts.items()
                 if not any(r['udid'] == udid and abs(r['captured'] - started) <= RELAUNCH_SECONDS for r in reports)]
        waits += [r['captured'] + REPORT_DELAY_SECONDS for r in mine(reports) if not r['complete']]
        return max(waits) if waits else None

    reports = look()
    try:
        for udid, spans in held.items() if wait else ():
            started = springboard_started(udid)
            if started is not None and any(start - COARSE_SECONDS <= started <= end for start, end, _ in spans):
                restarts[udid] = started
        # A restart with no report may also be a boot or a deliberate relaunch, so the wait is bounded.
        for _ in range(int(REPORT_DELAY_SECONDS / POLL_SECONDS) + 1 if wait else 0):
            deadline = outstanding(reports)
            if deadline is None or clock() >= deadline:
                break
            sleep(POLL_SECONDS)
            reports = look()
    except KeyboardInterrupt:
        pass  # Asked to stop: say what is already known instead of waiting for more.
    return mine(reports)


def describe(report):
    """A JSON-ready record of one report returned by `during`."""
    known = next((note for image, part, note in KNOWN
                  if report['image'] == image and part in (report['symbol'] or '')), None)
    return {'resource_id': report['resource_id'], 'process': report['process'],
            'captured': time.strftime('%Y-%m-%d %H:%M:%S %z', time.localtime(report['captured'])),
            'report': report['path'],
            'crashed_in': ': '.join(v for v in (report['image'], report['symbol']) if v) or None,
            'known_defect': known}


def notice(records):
    """Lines for stderr, written for whoever reads the run's output."""
    lines = []
    for r in records:
        lines.append(f"sim-manager: SIMULATOR CRASH during this lease: {r['process']} on "
                     f"{r['resource_id']} crashed at {r['captured']} and relaunched.")
        lines.append(f"sim-manager:   report: {r['report']}")
        if r['crashed_in']:
            lines.append(f"sim-manager:   crashed in: {r['crashed_in']}" +
                         (f" ({r['known_defect']})" if r['known_defect'] else ''))
    if records:
        lines.append('sim-manager:   ' + EFFECT)
    return lines

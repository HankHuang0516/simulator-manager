import argparse
import json
import os
from pathlib import Path
import shlex
import signal
import sqlite3
import sys
import time
from .core import Manager, ManagerError, positive
from .execution import execute, execute_group, validate_runtime_command
from . import providers, __version__


def output(result, fmt):
    if fmt == 'json':
        print(json.dumps(result, ensure_ascii=False))
    elif fmt == 'shell':
        if 'leases' in result:
            leases = result['leases']
            values = {'SIM_MANAGER_COUNT':len(leases),
                      'SIM_MANAGER_TOKENS':','.join(r['token'] for r in leases),
                      'SIM_MANAGER_RESOURCE_IDS':','.join(r['resource_id'] for r in leases),
                      'SIM_MANAGER_UDIDS':','.join(r['resource'].get('udid','') for r in leases),
                      'SIM_MANAGER_SERIALS':','.join(f'emulator-{r["resource"]["port"]}' if r['resource']['kind']=='android' else '' for r in leases)}
            for key, value in values.items():
                print(f'export {key}={shlex.quote(str(value))}')
        elif 'token' in result:
            r = result['resource']
            values = {'SIM_MANAGER_TOKEN':result['token'], 'SIM_MANAGER_RESOURCE_ID':result['resource_id'],
                      'SIM_MANAGER_POOL':result['pool'], 'SIM_MANAGER_SESSION':result['session'],
                      'SIM_MANAGER_UDID':r.get('udid',''),
                      'SIM_MANAGER_SERIAL':f'emulator-{r["port"]}' if r['kind']=='android' else '',
                      'SIM_MANAGER_AVD':r.get('avd',''),
                      'SIM_MANAGER_HARD_EXPIRES':result['hard_expires'],
                      'SIM_MANAGER_EXPIRES':result['expires'],'SIM_MANAGER_YIELD_BY':result['yield_by'] or '',
                      'SIM_MANAGER_MODE':result['mode']}
            for key, value in values.items():
                print(f'export {key}={shlex.quote(str(value))}')
        else:
            print('SIM_MANAGER_RESULT=' + shlex.quote(json.dumps(result, ensure_ascii=False)))
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))


def parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--state-dir', default=argparse.SUPPRESS)
    common.add_argument('--config', default=argparse.SUPPRESS)
    common.add_argument('--json', dest='format', action='store_const', const='json', default=argparse.SUPPRESS)
    common.add_argument('--shell', dest='format', action='store_const', const='shell', default=argparse.SUPPRESS)
    p = argparse.ArgumentParser(description='Shared macOS FIFO resource scheduler', parents=[common])
    p.add_argument('--version',action='version',version='sim-manager '+__version__)
    subs = p.add_subparsers(dest='action', required=True)
    for name in ('acquire','run'):
        s = subs.add_parser(name, parents=[common])
        s.add_argument('pool')
        s.add_argument('--session')
        s.add_argument('--project')
        s.add_argument('--mode',choices=['auto','dynamic','traditional'],default='auto')
        s.add_argument('--budget-seconds',type=float)
        s.add_argument('--count',type=int,default=1,help='Acquire this many same-platform devices atomically')
        s.add_argument('--foreground',action='store_true',help='Serialize use of the shared desktop GUI')
        s.add_argument('--timeout', type=float, default=300, help='Queue wait seconds; 0 means try once')
        if name == 'acquire':
            s.add_argument('--owner-pid', type=int, help='Long-lived session/shell PID; default parent PID')
            s.add_argument('--lease-seconds', type=float)
        else:
            s.add_argument('--requeue-on-yield',action='store_true',help='Only for checkpointed/restartable commands')
            s.add_argument('--max-requeues',type=int,default=3)
            s.add_argument('--boot', action='store_true')
            s.add_argument('--boot-timeout', type=float, default=180)
            s.add_argument('--command-timeout', type=float, default=2400)
            # Commands must follow --. Parse separately so options before -- work.
    for name in ('release','renew','boot','repair-android-target'):
        s = subs.add_parser(name, parents=[common])
        s.add_argument('token', nargs='?', default=os.environ.get('SIM_MANAGER_TOKEN'))
        if name == 'renew':
            s.add_argument('--lease-seconds', type=float)
        if name == 'boot':
            s.add_argument('--timeout', type=float, default=180)
    s = subs.add_parser('enable',parents=[common])
    s.add_argument('--session')
    s.add_argument('--project')
    s.add_argument('--owner-pid',type=int)
    s.add_argument('--prepare',action='store_true',help='Create dedicated shutdown devices from installed SDK components')
    s = subs.add_parser('setup',parents=[common])
    s.add_argument('kind',choices=['ios','android','all'],default='all',nargs='?')
    s.add_argument('--count',type=int,default=1,help='Prepare this many warm shared devices per platform')
    for name in ('status','cleanup','validate-config','switch-shared','prune-private'):
        subs.add_parser(name, parents=[common])
    s = subs.add_parser('audit',parents=[common],help='Detect unmanaged simulator commands and return session-specific coaching')
    s.add_argument('--session')
    s.add_argument('--acknowledge',action='store_true')
    s = subs.add_parser('ui',parents=[common],help='Open the native macOS floating dashboard')
    s.add_argument('--build-only',action='store_true',help='Build the local app without opening it')
    s.add_argument('--install-app',action='store_true',help='Install a Finder/Launchpad entry in ~/Applications')
    s.add_argument('--onboarding',action='store_true',help='Open the step-by-step Quick Start guide')
    s = subs.add_parser('watch',parents=[common])
    s.add_argument('--once',action='store_true')
    s.add_argument('--stop',action='store_true')
    s = subs.add_parser('_create',parents=[common],help=argparse.SUPPRESS)
    s.add_argument('token')
    s = subs.add_parser('discover', parents=[common])
    s.add_argument('kind', choices=['ios','android'])
    # Used only by gated provider workers, never invokes shutdown.
    s = subs.add_parser('_provider', parents=[common], help=argparse.SUPPRESS)
    s.add_argument('token')
    s.add_argument('--timeout', type=float, required=True)
    return p


def boot_command(m, token, timeout, fmt):
    return execute(m, token, [sys.executable, '-m', 'sim_manager', '_provider', token,
                             '--state-dir',str(m.state_dir),'--config',str(m.config_path.resolve()),
                             '--timeout',str(timeout)], timeout=timeout+5, operation='boot',
                   stdout=sys.stderr, stderr=sys.stderr)


def say(lines):
    """Print lines on stderr. A missing, closed or broken stderr must not change the run."""
    if not lines or sys.stderr is None:
        return  # With no stderr, print() would fall back to stdout and corrupt a JSON result.
    try:
        print('\n'.join(lines), file=sys.stderr, flush=True)
    except (OSError, ValueError):
        try:
            # Python flushes stderr again at exit. Point it at nothing so that cannot fail and set the exit status.
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stderr.fileno())
        except (OSError, ValueError):
            pass


def previous_release(m, lease):
    """When this lease's device was last released before the lease began, or None if unknown.

    The event log keeps only recent entries, so `run` asks as soon as it has the lease.
    """
    try:
        return m.db.execute("SELECT MAX(time) FROM events WHERE resource=? AND time<=? "
                            "AND event IN ('released','stale-reaped')",
                            (lease['resource_id'], lease['created'])).fetchone()[0]
    except Exception:
        return None


def simulator_crashes(m, leases, wait=True):
    """Tell the borrower if SpringBoard crashed on the iOS devices it has just released.

    A test cannot see such a crash; it only sees a system prompt vanish or a step
    time out. Each lease carries 'ended', the time its work stopped. Call this once,
    after every lease is released and no work remains: it never raises, and an
    interrupt only ends the check early, so the caller still reports its result.
    Without `wait` it reads the reports already on disk and returns at once.
    """
    records = []
    try:
        from . import crashes
        held = [lease if 'previous_release' in lease else dict(lease, previous_release=previous_release(m, lease))
                for lease in leases]
        records = [crashes.describe(r) for r in crashes.during(held, wait=wait)]
        lines = crashes.notice(records)
    except (Exception, KeyboardInterrupt) as e:
        records, lines = [], [f'sim-manager: SpringBoard crash check skipped ({type(e).__name__}: {e})']
    try:
        say(lines)
        if records:
            with m.transaction():
                for r in records:
                    m.event('simulator-crash', r['resource_id'], leases[0]['session'],
                            r['process']+' '+Path(r['report']).name, leases[0]['project'], leases[0]['pool'])
    except (Exception, KeyboardInterrupt):
        pass  # The dashboard entry is a convenience.
    return records


def main(argv=None):
    os.umask(0o077)
    # Child workers must find this installation even from unrelated projects.
    root = str(Path(__file__).resolve().parent.parent)
    os.environ['PYTHONPATH'] = root + (os.pathsep+os.environ['PYTHONPATH'] if os.environ.get('PYTHONPATH') else '')
    argv = list(sys.argv[1:] if argv is None else argv)
    command = []
    if '--' in argv:
        at = argv.index('--')
        argv, command = argv[:at], argv[at+1:]
    p = parser()
    a = p.parse_args(argv)
    for key, value in [('format','text'),('state_dir',None),('config',None)]:
        if not hasattr(a,key):
            setattr(a,key,value)
    if a.action == 'run' and not command:
        p.error('run requires -- COMMAND [ARG ...]')
    if a.action != 'run' and command:
        p.error('Only run accepts a command after --')
    m = None
    def interrupted(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGHUP, interrupted)
    try:
        if a.action == 'run':
            validate_runtime_command(command)
        if a.action == 'ui':
            from .dashboard import launch
            output(launch(a.state_dir,a.build_only,install_app=a.install_app,onboarding=a.onboarding),a.format)
            return 0
        m = Manager(a.state_dir, a.config, allow_saved_config=a.action in ('release','renew','status','cleanup','boot','repair-android-target','_provider','_create','watch'))
        if a.action == 'enable':
            result = m.enable(a.session,a.project,a.owner_pid)
            if a.prepare:
                from .provision import prepare
                result['platforms'] = prepare(m)
                from .watchdog import ensure
                result['watcher'] = ensure(m)
        elif a.action == 'setup':
            from .provision import prepare
            result = {'platforms':prepare(m, ('ios','android') if a.kind=='all' else (a.kind,), a.count)}
        elif a.action == 'acquire':
            result = m.acquire(a.pool,a.session,a.project,a.owner_pid,a.timeout,a.lease_seconds,a.mode,a.budget_seconds,a.foreground,a.count)
        elif a.action == 'run':
            positive(a.command_timeout, 'command-timeout')
            positive(a.boot_timeout, 'boot-timeout')
            if a.max_requeues<0:
                raise ManagerError('max-requeues must be nonnegative')
            from .watchdog import ensure
            if m.config['mode']=='dynamic':
                ensure(m)
            attempts = 0
            held = []
            try:
                while True:
                    acquired = m.acquire(a.pool,a.session,a.project,os.getpid(),a.timeout,None,a.mode,a.budget_seconds,a.foreground,a.count)
                    leases = acquired['leases'] if 'leases' in acquired else [acquired]
                    tokens = [lease['token'] for lease in leases]
                    before = [None] * len(leases)
                    rc = 1
                    try:
                        before = [previous_release(m, lease) for lease in leases]
                        rc = 0
                        if a.boot:
                            for token in tokens:
                                rc = boot_command(m,token,a.boot_timeout,a.format)
                                if rc:
                                    break
                        if rc==0:
                            r = leases[0]['resource']
                            env = {**os.environ,'SIM_MANAGER_TOKEN':tokens[0],
                                   'SIM_MANAGER_RESOURCE_ID':r['id'],'SIM_MANAGER_POOL':a.pool,
                                   'SIM_MANAGER_SESSION':leases[0]['session'],'SIM_MANAGER_UDID':r.get('udid',''),
                                   'SIM_MANAGER_SERIAL':f'emulator-{r["port"]}' if r['kind']=='android' else '',
                                   'SIM_MANAGER_AVD':r.get('avd',''),'SIM_MANAGER_HARD_EXPIRES':str(leases[0]['hard_expires']),
                                   'SIM_MANAGER_COUNT':str(len(leases)),
                                   'SIM_MANAGER_TOKENS':','.join(tokens),
                                   'SIM_MANAGER_RESOURCE_IDS':','.join(lease['resource_id'] for lease in leases),
                                   'SIM_MANAGER_UDIDS':','.join(lease['resource'].get('udid','') for lease in leases),
                                   'SIM_MANAGER_SERIALS':','.join(f'emulator-{lease["resource"]["port"]}' if lease['resource']['kind']=='android' else '' for lease in leases)}
                            runner = execute_group if len(tokens)>1 else execute
                            rc = runner(m,tokens if len(tokens)>1 else tokens[0],command,env,a.command_timeout,
                                        stdout=sys.stderr if a.format=='json' else None)
                    finally:
                        ended = time.time()
                        for token in tokens:
                            m.release(token)
                        held += [dict(lease, ended=ended, previous_release=b) for lease, b in zip(leases, before)]
                    if rc!=75 or not a.requeue_on_yield or attempts>=a.max_requeues:
                        break
                    attempts += 1
                    print('sim-manager: yielded safely; rejoining the FIFO queue',file=sys.stderr)
            except BaseException:
                # The work was cut short, or a later attempt never got its device. Still tell what the
                # released attempts saw, from the reports already on disk and without waiting for more.
                if held:
                    simulator_crashes(m, held, wait=False)
                raise
            # Once, after the last attempt: an interrupt here cannot restart work, and the notice is printed last.
            crashed = simulator_crashes(m, held)
            if a.format=='json':
                result = {'resource_id':leases[0]['resource_id'],
                          'resource_ids':[lease['resource_id'] for lease in leases], 'count':len(leases),
                          'exit_code':rc,'released':True,'requeues':attempts,
                          'requeue_required':rc==75,'mode':leases[0]['mode']}
                if crashed:
                    # Present only when a crash was found, so an ordinary result keeps its exact shape.
                    result['simulator_crashes'] = crashed
                output(result,a.format)
            return rc
        elif a.action == '_create':
            from .dynamic import provision_environment
            provision_environment(m,a.token)
            return 0
        elif a.action == 'watch':
            from .watchdog import watch,stop
            result = stop(m) if a.stop else watch(m,a.once)
        elif a.action in ('release','renew','boot','repair-android-target','_provider'):
            if not a.token:
                raise ManagerError('Pass a lease token or set SIM_MANAGER_TOKEN')
            if a.action == 'release':
                held = None
                try:
                    held = dict(m.lease_result(m.get_lease(a.token, True)), ended=time.time())
                except Exception:
                    pass  # Unknown or already released; release() reports that itself.
                result = m.release(a.token)
                if held and result.get('released'):
                    crashed = simulator_crashes(m, [held])
                    if crashed:
                        result['simulator_crashes'] = crashed
            elif a.action == 'renew':
                result = m.renew(a.token, a.lease_seconds)
            elif a.action == 'repair-android-target':
                from .provision import repair_leased_android_target
                result = repair_leased_android_target(m,a.token)
            elif a.action == '_provider':
                r = m.get_lease(a.token)
                providers.boot(m, json.loads(r['spec']), a.timeout)
                return 0
            else:
                positive(a.timeout, 'boot timeout')
                # Refuse a token already used by another active operation.
                rc = 1
                try:
                    rc = boot_command(m, a.token, a.timeout, a.format)
                finally:
                    if rc:
                        m.release(a.token)
                if rc:
                    output({'booted':False,'error':'Provider boot failed; see stderr','code':rc}, a.format)
                    return rc
                result = {'booted':True, 'resource_id':m.get_lease(a.token)['resource']}
        elif a.action == 'status':
            result = m.status()
        elif a.action == 'cleanup':
            result = m.cleanup()
        elif a.action == 'switch-shared':
            from .shared import switch_shared
            result = switch_shared(m)
        elif a.action == 'prune-private':
            from .shared import prune_private
            result = prune_private(m)
        elif a.action == 'audit':
            from . import compliance
            if a.acknowledge:
                if not a.session:
                    raise ManagerError('--acknowledge requires --session')
                compliance.acknowledge(m,a.session)
            result = compliance.audit(m,a.session)
        elif a.action == 'validate-config':
            result = {'valid':True,'config':str(m.config_path)}
        else:
            result = providers.discover(m, a.kind)
        output(result, a.format)
        return 0
    except KeyboardInterrupt:
        if a.format == 'json':
            output({'error':'Interrupted','code':130}, 'json')
        else:
            print('sim-manager: interrupted', file=sys.stderr)
        return 130
    except (ManagerError, OSError, ValueError, sqlite3.Error) as e:
        code = getattr(e, 'code', 1)
        if a.format == 'json':
            output({'error':str(e),'code':code}, 'json')
        else:
            print(f'sim-manager: {e}', file=sys.stderr)
        return code
    finally:
        if m:
            m.close()

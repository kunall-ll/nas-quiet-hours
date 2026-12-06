#!/usr/bin/env python3
"""Opt-in Linux process and Docker quiet-hours scheduler."""
import argparse
import datetime as dt
import fcntl
import json
import logging
import os
from pathlib import Path
import signal
import time
from zoneinfo import ZoneInfo

LOG = logging.getLogger('quiet-hours')


def parse_time(value):
    return dt.time.fromisoformat(value)


def is_quiet(now, start, end):
    if start == end:
        return False
    current = now.time().replace(tzinfo=None)
    return start <= current < end if start < end else current >= start or current < end


def load_config(path):
    cfg = json.loads(Path(path).read_text())
    start, end = parse_time(cfg['quiet_start']), parse_time(cfg['quiet_end'])
    if start == end:
        raise ValueError('Quiet start and end must differ')
    ZoneInfo(cfg['timezone'])
    interval = cfg.get('check_seconds', 30)
    if isinstance(interval, bool) or not isinstance(interval, int) or interval < 5:
        raise ValueError('check_seconds must be an integer >= 5')
    rules = cfg.get('process_rules', [])
    if not isinstance(rules, list):
        raise ValueError('process_rules must be a list')
    for rule in rules:
        for field in ('comm', 'command_contains'):
            if not isinstance(rule.get(field), str) or not rule[field].strip():
                raise ValueError(f'Each rule requires a nonempty {field}')
    for field in ('pause_containers', 'protected_containers'):
        items = cfg.get(field, [])
        if not isinstance(items, list) or any(not isinstance(v, str) or not v.strip() for v in items):
            raise ValueError(f'{field} must be a list of nonempty container names or IDs')
    return cfg


def proc_info(pid, root=Path('/proc')):
    p = root / str(pid)
    try:
        raw = (p / 'stat').read_text()
        # The comm field can contain spaces and parentheses; split after its last ).
        end = raw.rfind(')')
        fields = raw[end+2:].split()
        return {'comm': (p/'comm').read_text().strip(),
                'cmd': (p/'cmdline').read_bytes().replace(b'\0', b' ').decode(errors='replace'),
                'state': fields[0], 'parent': int(fields[1]), 'start': fields[19]}
    except (OSError, IndexError, ValueError):
        return None


def matches_rule(info, rules):
    return any(info['comm'] == r['comm'] and r['command_contains'] in info['cmd'] for r in rules)


def load_state(path):
    try:
        state = json.loads(path.read_text())
    except FileNotFoundError:
        return {'processes': {}, 'containers': []}
    if not isinstance(state.get('processes'), dict) or not isinstance(state.get('containers'), list):
        raise ValueError('Invalid state file; refusing to discard tracked resources')
    return state


def save_state(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        json.dump(state, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


class Controller:
    def __init__(self, cfg, state, path, client=None, proc_root=Path('/proc'), dry_run=False):
        self.cfg, self.state, self.path = cfg, state, path
        self.client, self.proc_root, self.dry_run = client, proc_root, dry_run

    def persist(self):
        if not self.dry_run:
            save_state(self.path, self.state)

    def suspend(self):
        rules = self.cfg.get('process_rules', [])
        if not rules:
            return
        excluded = {0, 1, os.getpid()}
        parent = os.getppid()
        while parent > 1 and parent not in excluded:
            excluded.add(parent)
            info = proc_info(parent, self.proc_root)
            parent = info['parent'] if info else 0
        for entry in self.proc_root.iterdir():
            if not entry.name.isdigit() or int(entry.name) in excluded:
                continue
            pid = int(entry.name)
            info = proc_info(pid, self.proc_root)
            if not info or info['state'] in ('T', 't', 'Z', 'X') or not matches_rule(info, rules):
                continue
            if self.dry_run:
                LOG.info('Would suspend PID %d', pid)
                continue
            # Recheck identity immediately before signalling.
            current = proc_info(pid, self.proc_root)
            if not current or current['start'] != info['start'] or current['state'] in ('T', 't', 'Z', 'X') or not matches_rule(current, rules):
                continue
            try:
                os.kill(pid, signal.SIGSTOP)
                self.state['processes'][str(pid)] = info['start']
                self.persist()
                LOG.info('Suspended PID %d', pid)
            except ProcessLookupError:
                continue
            except PermissionError:
                LOG.warning('Permission denied for PID %d', pid)

    def resume(self):
        for key, start in list(self.state['processes'].items()):
            pid = int(key)
            info = proc_info(pid, self.proc_root)
            if self.dry_run:
                LOG.info('Would check/resume tracked PID %d', pid)
                continue
            if info and info['start'] == start and info['state'] in ('T', 't'):
                try:
                    os.kill(pid, signal.SIGCONT)
                    LOG.info('Resumed PID %d', pid)
                except ProcessLookupError:
                    pass
                except PermissionError:
                    LOG.warning('Resume permission denied for PID %d; retaining state', pid)
                    continue
            del self.state['processes'][key]
            self.persist()

    def protected_ids(self):
        import docker
        ids = set()
        for name in self.cfg.get('protected_containers', []):
            try:
                ids.add(self.client.containers.get(name).id)
            except docker.errors.NotFound:
                continue
        return ids

    def pause(self):
        if not self.client:
            return
        import docker
        protected = self.protected_ids()
        for name in self.cfg.get('pause_containers', []):
            if name in self.cfg.get('protected_containers', []):
                continue
            try:
                container = self.client.containers.get(name)
                container.reload()
                if container.id in protected or container.status != 'running' or container.attrs.get('State', {}).get('Paused'):
                    continue
                if self.dry_run:
                    LOG.info('Would pause configured container %s', name)
                    continue
                container.pause()
                if container.id not in self.state['containers']:
                    self.state['containers'].append(container.id)
                self.persist()
                LOG.info('Paused configured container %s', name)
            except docker.errors.NotFound:
                continue
            except docker.errors.DockerException:
                LOG.warning('Could not pause configured container %s', name)

    def unpause(self):
        if not self.client:
            return
        import docker
        for cid in list(self.state['containers']):
            if self.dry_run:
                LOG.info('Would check/unpause tracked container %s', cid[:12])
                continue
            try:
                container = self.client.containers.get(cid)
                container.reload()
                if container.id == cid and container.attrs.get('State', {}).get('Paused'):
                    container.unpause()
            except docker.errors.NotFound:
                pass
            except docker.errors.DockerException:
                LOG.warning('Could not unpause tracked container; retaining state')
                continue
            self.state['containers'].remove(cid)
            self.persist()

    def tick(self, now):
        if is_quiet(now, parse_time(self.cfg['quiet_start']), parse_time(self.cfg['quiet_end'])):
            self.suspend()
            self.pause()
        else:
            self.resume()
            self.unpause()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--state', type=Path, default=Path('.state/state.json'))
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--dry-run', action='store_true', help='Preview current actions without signalling or pausing')
    modes.add_argument('--resume', action='store_true', help='Resume tracked resources and exit; stop other instances first')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    cfg = load_config(args.config)
    args.state.parent.mkdir(parents=True, exist_ok=True)
    with args.state.with_suffix('.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error('Another controller holds the state lock')
        state = load_state(args.state)
        client = None
        if cfg.get('pause_containers') or state['containers']:
            import docker
            client = docker.from_env()
        controller = Controller(cfg, state, args.state, client, dry_run=args.dry_run)
        if args.resume:
            controller.resume()
            controller.unpause()
            return
        tz = ZoneInfo(cfg['timezone'])
        if args.dry_run:
            controller.tick(dt.datetime.now(tz))
            return
        stopping = False
        def stop(*_):
            nonlocal stopping
            stopping = True
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        try:
            while not stopping:
                controller.tick(dt.datetime.now(tz))
                time.sleep(cfg.get('check_seconds', 30))
        finally:
            controller.resume()
            controller.unpause()


if __name__ == '__main__':
    main()

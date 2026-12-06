# NAS Quiet Hours

A small, opt-in Linux scheduler for temporarily suspending selected background processes and pausing selected Docker containers during configurable quiet hours. It is intended for self-hosters who want to reduce activity during periods of rest without shutting down their entire server.

## Features

- Configurable local-time window, including schedules that span midnight.
- Explicit process and container allowlists, empty by default.
- Protected Docker containers and tracking by container ID.
- Linux process identity checks to reduce the risk of resuming a reused PID.
- Persistent local state, single-instance lock, and retry of failed resume operations.
- Dry-run preview and an explicit recovery command.
- Standard-library Python for process scheduling; optional Docker SDK integration.

## Getting started

Requires Linux and Python 3.10+ with timezone data. Clone the repository, then:

```sh
cp config.example.json config.json
python3 quiet.py --config config.json --dry-run
```

For Docker management, install the optional dependency into a virtual environment:

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
```

Edit `config.json` to set a timezone, schedule and explicitly selected workloads. For a process rule, supply both its exact Linux `comm` name and a specific command-line substring. Example rule for a hypothetical worker: `{"comm":"python3","command_contains":"example_batch_worker.py"}`. For containers, add exact names or IDs to `pause_containers`; `protected_containers` is an additional exclusion list. The example configuration does nothing to workloads until you opt in.

Run the preview again, then start the controller:

```sh
python3 quiet.py --config config.json
```

Run as a supervised service if desired; use a stable writable state location and consistent configuration. The operating account needs permission to signal selected processes and, if enabled, access to Docker. Use the least privilege practical. Docker socket access is effectively host-level administrative access; do not expose it to untrusted clients or workloads.

To recover after an interruption, stop the controller first, then run with the same state path:

```sh
python3 quiet.py --config config.json --resume
```

## Important limitations

This controls scheduling, not power usage directly. A suspended process may hold database locks, open files or network connections; a paused container may still make dependent applications unavailable. Only select workloads known to tolerate suspension. Do not target critical system, storage, networking, security, backup or database processes without understanding their behaviour. State stores process identifiers and container IDs locally; keep it private. External actors may change process state, and a crash between suspension and persisting state can require manual recovery. PID identity checks reduce but do not eliminate races. This tool does not guarantee crash-atomic suspension or application-level consistency. No automatic hardware detection or NAS-vendor-specific integration is included.

## Development

```sh
python3 -m unittest discover -s tests -v
```

Initial public edition: portable configuration and safety improvements. Future work may include graceful application-level suspension hooks, more robust crash recovery, observability and deployment guides. Contributions and reproducible bug reports are welcome.

# Plan: exabgpcli, the 4.2 command line

**Status:** ✅ Completed
**Created:** 2026-12-16
**Last Updated:** 2026-12-16

## Problem

Programs written for 4.2 run `exabgpcli <command>` and parse what it prints. Andrisoft Wanguard
runs `exabgpcli show neighbor summary` for its health check. On main:

- the name was not installed any more (4.2: `setup.cfg`, `exabgpcli = exabgp.application:run_cli`; 5.0 had already
  dropped it, keeping `exabgp cli <command>`)
- `exabgp cli <command>` is a usage error, one-shot commands having moved to `exabgp run`
- `exabgp run` answers in JSON, the CLI helper being held to API v6
- the text summary had gained a last column, `#pfx_in`. Wanguard takes the state as the third
  word from the right. API 4 helpers were written that column too

## Behaviour

| | `exabgpcli` | `exabgp run` (unchanged) |
|---|---|---|
| Arguments | all of them are the command | options, then the command |
| Answer | 5.x text | v6 JSON |
| Transport | named pipes, else the Unix socket | Unix socket |
| Exit code | 0 once the command is sent, 1 without a daemon | 1 on an error |
| No command | sends `help`, as 5.0 | usage, exit 1 |

It is deprecated. The warning is on stderr, and written before the answer: a program which
merges the two outputs reads it above the header, where Wanguard skips it. After the table it
would have as many words as a row.

## Design

- **Name** (`application/main.py`): `argv[0]` is compared with `exabgpcli`, after the CLI
  subprocess block, before `server` is assumed. A symlink to the zipapp or the binary is enough.
- **Installation** (`exabgp shell install|uninstall exabgpcli [--directory DIR]`): the symlink is
  only made when asked for, as the name is deprecated. It never replaces or removes a file which
  is not a link to this program. `[project.scripts]` and `sbin/` do not have the name. The Red Hat package asks for it, in
  `%install`: its spec listed the file, which nothing made any more.
- **Checkout** (`bin/exabgpcli`): the old wrapper was still there, starting `cli.py`, which is
  the interactive CLI on main. It runs `exabgpcli.py`. Nothing installs it.
- **Client** (`application/exabgpcli.py`): expands the command and sends it with the transports
  of `run.py`.
- **Text answers** (`reactor/api/__init__.py`): a command of ExaBGP's own CLI helper which
  starts with `text` is answered as API 4. Said with each command, as one helper serves every
  client; before it, as what follows may be a route. From an operator's helper it is unknown.
- **Summary** (`bgp/neighbor/neighbor.py`): `#pfx_in` removed. Only API 4 text reached it.

## Known differences with 5.x

- A refused command prints why, as a JSON line, before the error on stderr. 5.x printed nothing.
- 4.2's `--root` is refused, naming `EXABGP_ROOT`.

## Not done

- `exabgp-cli <command>`, which 5.0 took, is still the interactive CLI.
- The name is not backported to 5.0, where `exabgp cli <command>` answers in text.
- The one-file binary was not tried through a symlink.
- The Red Hat package was not built: only its `%install` step was tried, on macOS.

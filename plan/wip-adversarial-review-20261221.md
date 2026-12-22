# Adversarial review of the whole tree

**Status:** ✅ Merged into `main` and pushed on 2026-12-22, the CI is green on `b04c474a2`
~~🔄 WIP: every fix is on the branch, the questions wait for Thomas~~
**Created:** 2026-12-21
**Base:** `3605085d8`

## Rules (Thomas, 2026-12-21)

- Review every module, fix what is broken, one commit per fix. Nothing pushed.
- Tests, including fuzzing, may be added freely.
- **Backward compatibility with 5.x matters. Ask before changing any behaviour.**

What goes ahead without asking: a crash, a hang, a leak, lost or corrupted state, an exception
where the protocol wants a `Notify`, on input which does not work today.
What waits for an answer: anything which changes what working input gives today, meaning an accepted
configuration or API command, JSON or text output, bytes on the wire, a default, an exit code.

## Method

1. Finders, one per area, read only: a finding is a test which fails on the base.
2. Each finding is checked against the source, `qa/old` and `plan/wip-audit-bugs-20261007.md`.
3. One fix at a time per file set, one commit each, with its test.
4. `./qa/bin/test_everything` before calling it done.

## Findings

| # | Area | File | Finding | State |
|---|---|---|---|---|
| 1 | nlrisub | `nlri/bgpls/nlri.py:112` | A BGP-LS VPN route (SAFI 72) says it is SAFI 71: prefix-limit, adj-rib-in, EoRR and End-of-RIB miss it | fixed: b257eecf1 |
| 2 | nlrisub | `rib/cache.py:74` | `in_cache` ignores the NLRI bytes: a T1ST with a new TEID/QFI/endpoint, or a new label, is never sent (October leftover, same root) | fixed: 749dd0261 |
| 3 | nlrisub | `protocol/ip/port.py:59` | 77 port names with `_` or a capital can never match | fixed: 7a6831225 |
| 4 | tlvattributes | `bgpls/node/isisarea.py:69` | An IS-IS area over 4300 digits raises `ValueError` from `json()`: a peer resets its session through the API writer | fixed: 6ae45efbf |
| 5 | tlvattributes | `tunnel_encap/tlv.py:235` | `GenericSubTLV` has no `__str__`: text output and `index()` hold a memory address (October 3.7, incomplete) | fixed: 4a21bb087 |
| 6 | nlri | `nlri/flow.py:1446` | `Flow.prefix_index()` missing: each ADD-PATH path of a flow counts as a prefix (prefix-limit, PATHS-LIMIT) | fixed: 960b5d628 |
| 7 | nlri | `nlri/flow.py`, `rib/outgoing.py:647` | `Flow.carries_path_info()`/`with_path_info()` missing: withdrawing one path removes the other from a peer without ADD-PATH | fixed: 57e8caab4 |
| 8 | nlri | `nlri/rtc.py:93` | an accepted RTC NLRI raises `Notify` from `json()`/`str()` | fixed: d1ddb800c |
| 9 | nlri | `nlri/label.py:371` | API 4 JSON invalid for a labelled route with no label and no path-information. 5.0 is valid | fixed: e94d837da |
| 10 | nlri | `nlri/flow.py:1446` | received flows differing only in ignored bits get two RIB keys: the withdraw misses | fixed: 61e642cc1 |
| 11 | open | `bgp/neighbor/session.py:93` | `local-address auto` stops being auto once connected: reloading an unchanged file resets the session. Regression from 5.0 | fixed: f63a10d33 |
| 12 | open | `open/capability/hostname.py:38` | decoding a peer's Hostname capability blocks the event loop on DNS | fixed: 807c65686 |
| 13 | open | `reactor/protocol.py:459` | an AS our OPEN cannot carry raises ValueError, no NOTIFICATION. 5.0 sent 6/0 | fixed: 5358ac1ea |
| 14 | open | `open/capability/negotiated.py:188` | 4-octet local AS: the retry without capabilities dies with KeyError | fixed: 5b1f5d28d |
| 15 | open | `open/capability/negotiated.py:419` | `require` plus that retry hits an assert, no 2/7 | fixed: 50d305e08 |
| 16 | open | `bgp/timer.py` | hold and keepalive timers use the wall clock: a clock step drops every session | fixed: 8d031499b |
| 17 | attributes | `attribute/collection.py:425`, `rib/outgoing.py:363` | watchdog markers popped from a shared collection: only the first peer or route is held. Regression from 5.0 | fixed: 41c741e72 |
| 18 | attributes | `attribute/collection.py:382` | `add()` mutates the group's shared extended communities: every route gets every route target | fixed: 6754e1812 |
| 19 | attributes | `attribute/collection.py:582` | `as-path [ ]` and no as-path share one RIB index. Regression from 5.0 | fixed: f708e3f50 |
| 20 | attributes | `attribute/collection.py:526` | flow route with a generic NEXT_HOP raises AttributeError when sent, on every reconnect | fixed: 1c5c53a52 |
| 21 | attributes | `community/extended/communities.py` | different extended communities share a RIB index: the change is never sent | fixed: 3a92f51e9 |
| 22 | attributes | `bgp/neighbor/neighbor.py:474` | a generic AS_PATH attribute stops the configuration loading. Regression from 5.0 | fixed: c1c166f83 |
| 23 | attributes | `attribute/collection.py:446` | `route_targets()` raises on generic extended communities | fixed: 23056668e |
| 24 | attributes | `attribute/generic.py:136` | a value over 65535 octets raises struct.error when sent | fixed: 2b60dc735 |
| 25 | attributes | `update/collection.py:749` | an attributes-only UPDATE is not held to the message size | fixed: 157d5ab0a |
| 26 | cli | `run/api-ddos-flowspec.run:89` | an IPv6 scope carries a newline: a webhook client runs any API command | fixed: 1552fc774 |
| 27 | cli | `cli/persistent_connection.py:475` | a refused command is shown as accepted | fixed: 8079fdbfe |
| 28 | cli | `cli/persistent_connection.py:384,679` | a reconnect runs a command already reported failed, or runs one twice | fixed: cd5cc83f5 |
| 29 | cli | `cli/persistent_connection.py:470,511,689` | answers are not matched to commands: a pong, a late or a joined answer goes to the wrong one | fixed: c1ef6242a |
| 30 | cli | `cli/persistent_connection.py:243` | a slow ping in a reconnect kills the reader thread silently | fixed: b7edf7182 |
| 31 | cli | `cli/history.py:177` | a malformed history file stops `exabgp cli` at every start | fixed: b2dc965f7 |
| 32 | cli | `cli/history.py:194` | a transient read error deletes the history | fixed: cd7acb88b |
| 33 | cli | `cli/completer.py:365` | TAB rewrites a complete peer address into another's | fixed: 35d635239 |
| 34 | cli | `run/api-ddos-flowspec.run:71` | answers "mitigating" for protocols the flow refuses | fixed: ad63c3e7b |
| 35 | cli | `run/api-ddos-flowspec.run:255` | JSON of another shape drops the connection, no 400 | fixed: 7c5525369 |
| 36 | cli | `run/example-api-program.run` | Python 2 code, dies at start | fixed: ecc5a99ea |
| 37 | cli | `run/api-blocklist.run:86,124,137` | documented file URL exits, a cut download ends the thread, negative sleep | fixed: 7c6b062c5 |
| 38 | cli | `run/dynamic-1.pl`, `dynamic-1.sh` | no newline after commands; a flow with literal `\\n` | fixed: 3340ad29c |
| 39 | conftree | `configuration/configuration.py:469` | a refused reload has already changed the live RIBs: `install()` runs before `api_error()` | fixed: 8e7bf2c84 |
| 40 | conftree | `bgp/neighbor/neighbor.py`, `rib/__init__.py` | each reload leaks a `disabled-<uid>` RIB per neighbour | fixed: c0657c6ca |
| 41 | processes | `api/processes.py:948` | a helper which has exited loses all but 16 KB of what it wrote. Same in 5.x | fixed: a0772c681 |
| 42 | processes | `api/processes.py:407` | helpers are never sent `shutdown`, nor what was queued. Regression from 5.x | fixed: 28b3c2d6e |
| 43 | processes | `api/processes.py:703` | `_broken` is never cleared: one past helper failure stops every peer started later | fixed: 30060295a |
| 44 | processes | `api/processes.py:628,670` | a full reload kills a `respawn false` helper and never starts it again. Same in 5.x | fixed: c8438c600 |
| 45 | processes | `api/processes.py:692` | SIGUSR1 then SIGUSR2 after one edit leaves the old helper running. Regression from 5.x | fixed: a7f488385 |
| 46 | processes | `api/processes.py:1443` | one busy helper starves the writes of the others | fixed: 2b45a6667 |
| 47 | processes | `api/processes.py:628` | sync mode survives a respawn | fixed: bb8ec368f |
| 48 | processes | `api/processes.py:1366` | the guard on a helper which does not read misses a partly written answer | fixed: 04027a24e |
| 49 | processes | `api/processes.py:369`, `loop.py` | a group opened after its helper died swallows the successor's routes | fixed: ce31ed7a8 |
| 50 | processes | `api/processes.py:369`, `loop.py` | a respawned helper receives its predecessor's answers | fixed: cfec43ab5 |
| 51 | conftypes | `grammar/types/bgp.py:226` | a raw attribute code or flag above 0xff is accepted, then raises on every send and reconnect. Same in 5.0 | fixed: d0ac27da2 |
| 52 | conftypes | `types/word.py`, `types/bgp.py`, `types/flow.py` | seven bad values raise OSError, KeyError or struct.error: a group loses its good routes | fixed: a775fa1da |
| 53 | conftypes | `types/bgp.py:822` | `redirect-to-nexthop-ietf <ipv6>` is offered and always refused late; a short hex community gives struct.error | fixed: bd5a81af1 |
| 54 | conftypes | `tree/flow.py:341` | `decode --command` raises IndexError on a zero bitmask operand | fixed: d14076231 |
| 55 | rib | `rib/flow_validation.py` | a flow the peer withdrew comes back when its unicast route does | fixed: 177a5d146 |
| 56 | rib | `logger/option.py` | an unusable log file crashes the daemon, 5.0 fell back to stdout | fixed: 384e0e6de |
| 57 | rib | `rib/__init__.py` | with an adj-rib off, a reload which changes nothing loses prefix counts, owners and the batch being sent | fixed: 0c3532c9c |
| 58 | rib | `reactor/listener.py` | a peer of a range which was away during a reload gets the old routes; its RIB leaks | fixed: b0f56b4fe |
| 59 | rib | `environment/config.py` | a malformed environment file gives a traceback | fixed: d18c7b771 |
| 60 | rib | `rib/outgoing.py` | watchdog tables: a stale copy is announced; a dead helper frees a route configured withdrawn | fixed: ecd7e41de, 7fa55906b |
| 61 | application | `application/healthcheck.py` | two `--neighbor` options announce nothing (regression) | fixed: 27577d468 |
| 62 | application | `application/healthcheck.py` | SIGTERM waits for acks or re-enters the read: loopback addresses stay | fixed: 9cf3def78 |
| 63 | application | `application/unixsocket.py` | a client connecting just after another left is refused | fixed: a0b86ecf9 |
| 64 | application | `application/unixsocket.py` | a partial send drops the rest of the line | fixed: 6fa08699e |
| 65 | application | `application/unixsocket.py, pipe.py` | the 1 MiB command cap applies to the answers and kills the CLI helper | fixed: d5b8f1344 |
| 66 | application | `application/unixsocket.py` | a queued answer drains at about 1 KiB a second | fixed: 8c917bfd4 |
| 67 | application | `application/unixsocket.py` | answers go to the wrong client | fixed: 03d900aa9 |
| 68 | application | `pyproject.toml` | `exabgp-cli` script fails with ImportError | fixed: be8103e22 |
| 69 | application | `application/migrate.py` | `migrate api` leaves v4 commands which v6 refuses | fixed: b94fe4a16, 411f440d7 |
| 70 | application | `application/migrate.py` | SIGTERM orphans the wrapped program | fixed: 33b02ab62 |
| 71 | application | `application/healthcheck.py` | the checker dies if the alarm fires as the command ends | fixed: 6f47b9523 |
| 72 | application | `application/pipe.py` | the helper runs for ever when it cannot open its FIFO (fixed on 5.0 only) | fixed: 51c3366f5 |
| 73 | application | `application/unixsocket.py, pipe.py` | on macOS the helper outlives a killed daemon at full CPU | fixed: ed5490261 |
| 74 | application | `application/main.py, cli.py` | `exabgp cli` ignores `exabgp.api.socketname` | fixed: fe69300c3 |
| 75 | application | `application/unixsocket.py, run.py` | `exabgp_api_socketpath` works only for `<socketname>.sock` | fixed: 2fcceaf38 |
| 76 | application | `application/flow.py` | a failing `cl-acltool` is silent (fixed on 5.0 only) | fixed: ec5eb5bae |
| 77 | application | `application/healthcheck.py` | addresses it failed to remove are reported as removed | fixed: 90a5658c7 |
| 78 | application | `application/unixsocket.py` | init messages go to stdout, the daemon command input | fixed: 8534470a1 |
| 79 | reactor | `reactor/network/connection.py` | bytes read in the pass where the read deadline fires are lost: healthy sessions drop | fixed: 0e4160c09 |
| 80 | reactor | `reactor/network/connection.py` | a write the peer does not drain blocks reading, timers and teardown; two such peers deadlock | fixed: 05c38c341 |
| 81 | reactor | `reactor/peer/peer.py` | an incoming connection accepted during our own connect is never served | fixed: 157212fb2 |
| 82 | reactor | `reactor/loop.py` | every exit but SIGTERM skips shutdown(): pid file and helpers left, no Cease | fixed: 4aa92d81c |
| 83 | reactor | `reactor/peer/peer.py` | an API `announce eor` leaves before the routes given ahead of it (5.x order lost) | fixed: e18bccc43 |
| 84 | reactor | `reactor/listener.py` | a connection reset early can stop another listening socket accepting | fixed: 2c003d843 |
| 85 | reactor | `reactor/peer/peer.py` | each batch of 25 updates waits out the 0.1s read deadline | fixed: f0b881067 |
| 86 | reactor | `reactor/peer/peer.py` | with `exabgp.bgp.passive` a waiting peer spins | fixed: cf1772d8c |
| 87 | reactor | `reactor/daemon.py` | a longer stale pid file is not truncated | fixed: b773a0f85 |
| 88 | reactor | `reactor/keepalive.py` | a TCP loss found by a keepalive drops the routes graceful restart keeps | fixed: 489dc0510 |
| 89 | commands | `reactor/peer/peer.py` | a sync command waits for ever for a session which ended, and stops the reactor | fixed: fd412923e |
| 90 | commands | `reactor/api/dispatch/v4.py` | `neighbor <ip> flush/clear adj-rib` answers error, 5.x accepted it | fixed: 2082e92fc |
| 91 | commands | `reactor/api/__init__.py` | API 4 lines inside a group: neighbor lines applied early, `announce eor` lost | fixed: 0e5802e9c, 737f17880 |
| 92 | commands | `reactor/api/command/rib.py` | `rib clear out` leaves the withdrawn routes in the index store | fixed: b065448a2 |
| 93 | commands | `configuration/configuration.py` | an index shown by `routes list` is refused by `routes remove index` | fixed: c495bd4c5 |
| 94 | commands | `reactor/api/command/peer.py` | `family-allowed` refuses the families whose name has a dash | fixed: ce02a8edb |
| 95 | commands | `reactor/asynchronous.py` | `session reset` drops the scheduled withdrawal of a dead helper | fixed: de2e0c523 |
| 96 | rib | `rib/outgoing.py` | 95478bafa: a reload which changes nothing withdraws a route its watchdog announced | fixed: 806031f82 |
| 97 | rib | `rib/outgoing.py` | 95478bafa: a helper announcing the prefix of a configured route takes it off its watchdog | fixed: 7fe88645d |
| 98 | rib | `rib/outgoing.py` | 95478bafa: with adj-rib-out off, a reload removing a route its watchdog announced sends no withdrawal | fixed: dc74a27d0 |
| 99 | reactor | `reactor/daemon.py` | a pid file with a number too large for a pid ends the start in a traceback | fixed: 33de5cc44 |
| 100 | nlri, message | `nlri/flow.py`, `operational.py`, `refresh.py` | mypyc build: a neighbor holding a flow prefix, an OPERATIONAL or a ROUTE-REFRESH can not be copied | fixed: dcf918b61 |
| 101 | reactor | `reactor/delay.py`, `network/outgoing.py` | a clock set back holds the next connection for as long | fixed: abaf77766 |
| 102 | bgp | `neighbor/session.py` | mypyc build: no session connects, a field with no value (made by the commit of `local-address auto` on this branch) | fixed: e3f75c368 |
| 103 | application | `unixsocket.py`, `pipe.py` | mypyc build: a SIGTERM taken just before the poll is not acted on until a second one | fixed: 02b974c73 |
| 104 | packaging | `pyproject.toml` | mypyc build: `python -m exabgp` can not start | fixed: bd58b52b6 |

## Needs Thomas

### Decided by Thomas, 2026-12-22

He was sent the list as 22 questions. Items 1 to 11 are done as proposed, 12 to 15 are kept, the rest is left as it is.

| Item | Decision | Commit |
|------|----------|--------|
| T1 | JSON of 5.x again, `sr-adj-lan-sids` | 6711a5360 |
| H3 | `exabgp server --api-version`, healthcheck writes API 4 | 1e633e365, ccd4b87e3 |
| F1 | refused at load and by the API | e076f8227 |
| D6 | an error, but where API 4 or 5 is asked for | dd6a030c1 |
| D1 | closes no session | ad59ccc61 |
| L1 | messages a second, as 5.x | 1f1178f97 |
| C1 | sent to the daemon | 4e1d1fa03 |
| P1 | routes kept | 17808c33f |
| Y4 | refused | 20c678dc6 |
| Y5 | refused | 6b815c64b |
| Y6 | refused | eb449ee94 |
| K1 | kept, and fixed in 5.0 too | f53e362b9 of the 5.0 repository |
| K2, V11, V17 | kept | |
| N2, Y1, Y3, C5, P2, D2, O1, the smaller ones | left as they are | |

F1 as measured against 5.0 (live sessions, 18s each): a route with no next-hop had 5.0 reconnect for ever as well
when it was loaded, in a route block or labelled. 5.0 kept the session for four forms, now refused: `attributes ...
nlri` with no next-hop and `announce mpls-vpn` with no label (never sent), a route block with an rd and no label
(sent without one), a route block with no next-hop held back by `watchdog` and `withdraw`. Thomas was told that 5.x
refused all of F1, which is wrong for these: ~~he is to be told~~ he was told on 2026-12-22, and has not asked for a change.

In the history: ad59ccc61 has its test in dd6a030c1, and the migration test and two healthcheck tests fail from
ad59ccc61 and ccd4b87e3 until ce50c61c8 and 60c3f3820.


- (1) JSON prints a BGP-LS VPN route under `bgp-ls bgp-ls`, as 5.x does. Should 6.0 say `bgp-ls bgp-ls-vpn`?
  The fix keeps the 5.x key until answered.
- (T1) ~~`bgpls/link/lanadjacencysid.py:160`: a LAN Adjacency SID is reported as `sr-adj-lan` with its flags
  only. 5.x: `sr-adj-lan-sids` with neighbour, weight and SIDs. Regression. Also `"sid"` here, `"sids"` in 5.x.~~ Decided, see above.
- (T2) `sr_policy/segment_list.py:1601`: a segment of unknown type vanishes, the path reads as complete. No 5.x decoder.
- (T3) `sr_policy/tunnel.py:84`: a second SRv6 Binding SID writes a duplicate JSON member. No 5.x decoder.
- (T4) six BGP-LS bandwidth TLVs print `Infinity`/`NaN`, which is not JSON. Same in 5.x.
- (T5) `bgpls/node/srcap.py:160`: a repeated SR Capabilities loses every `sids`. 5.x kept the last.
- (T6) `tunnel_encap/tunnel.py:83`, `tlv.py:119,253`: repeated unknown tunnel or sub-TLV, duplicate member. No 5.x decoder.
- (T7) `sr/prefixsid.py:152,196`, `srv6/sidinformation.py:146`, `srv6/generic.py:64`: same. 5.x duplicates too.
- (N1) `flow route destination 10.0.1.5/23` is sent with its host bits and printed without them. 5.0 sends the
  same bytes and prints `10.0.1.5/23`. Mask on the wire?
- (N2) `flow-vpn` with no `rd` is accepted and sent with no RD (malformed, RFC 8955 8). Same in 5.0. Refuse?
- (N3) `tcp-flags 0`, `fragment 0`, `tcp-flags 0x800` print text which does not read back. Same in 5.0.
  Fixing only `decode -m` leaves JSON and API text alone.
- (N4) `configuration validate` refuses an IPv6 flow prefix with a non-zero offset (`destination 2001:db8:1::/64/32`): the bits before the offset are not sent, so it reads back as `0:0:1::/64/32`. Same on the base commit. Reported by the nlri agent, comparison not traced.
- (O1) `local-link-local` changed on reload is not re-sent. The option is new in 6.0. Reset the session, or re-send?
- (A1) In a group, a shared attribute beats the route's own (shared `med 10`, route `med 20`: 10 is sent). A test
  pins it, the docstring says the opposite. No inline group in 5.0.
- (C1) ~~`exabgp cli`: `clear adj-rib out` clears the screen, never the RIB. `exabgpcli` in 5.x cleared the RIB.~~ Decided, see above.
- (C2) `announce route ... watchdog s` is expanded to `summary`, `announce watchdog s` is not. 5.x expanded both.
- (C3) shortcuts expand words inside quoted text (`disable "vitamin c shortage"`). Same table in 5.x.
- (C4) TAB offers `announce route refresh`, which the daemon refuses. Two tests pin the offer.
- (C5) `api-blocklist.run:115`: one failed download withdraws every route of the list. Keep the last good one? Same in 5.0.
- (F1) ~~a configured route with no next-hop, or a labelled route with no label, loads and then resets the session for
  ever. 5.x refuses it at load. Regression, but 49 tests pin the acceptance and 5.x accepts some of those forms.~~ Decided, see above.
- (F2) = N2, `flow-vpn` with no `rd`.
- (F3) two neighbours differing only by `listen`, or two multi-session blocks sharing a family, are merged silently. Same in 5.0.
- (F4) a reload announces again a route its watchdog had withdrawn. Same in 5.0.
- (F5) `processes-match` programs hear no events. Same in 5.0.
- (F6) `announce route ... next-hop self` answered as an error may have been announced to some peers.
- (F7) `attributes ... nlri` uses the SAFI of the last prefix for all. Same in 5.0.
- (F8) a flow `next-hop` before `then { redirect }` is dropped, after it is kept. Same in 5.0.
- (F9) `static { attributes ...; }` with no `nlri` sends an UPDATE with attributes only. 5.x makes no route.
- (F10) VPLS `next-hop self` is documented and always refused. Same in 5.0.
- (F11) one prefix in a template and in its neighbour: the template's route is sent. Same in 5.0.
- (P1) ~~an API 4 helper which announces and exits at once can have its routes withdrawn (a race). The CHANGELOG and 5.x
  say they are kept, one case of `test_helper_route_ownership.py` pins the withdraw.~~ Decided, see above.
- (P2) a helper which closes its stdout and keeps running makes ExaBGP use a whole core. Stop or respawn it as 5.x
  does on Linux (by reading), or keep it receiving?
- (P3) an API 4 helper gets `error: reason` then `error` for a refused command, 5.0 sent `error` alone.
- (P4) a text helper uses up the JSON `counter` of a neighbour. 5.x does not (by reading).
- (Y1) `bgp-prefix-sid [ 4294967296 ]` is answered `done` and sent without the attribute. Same in 5.0. Refuse?
- (Y2) `path-information 1.+2.3.4` or `1_0.2.3.4` is accepted, against the ASCII digits decision. 5.0 accepts it.
- (Y3) a 9 octet hexadecimal extended community is cut to 8 on the wire. Same in 5.0. Refuse?
- (R1) `rib/outgoing.py`: an enhanced route refresh of a family with no routes is never answered (RFC 7313 4). Same in 5.0.
- (R2) a reload removing a configured prefix also deletes the held watchdog route a helper gave for it.
- ~~(R3) a reload which removes `watchdog dog` from a route, or renames it, leaves the entry in the old watchdog: `withdraw watchdog dog` can still withdraw the route. From reading, 5.x does the same. No test.~~ Settled by 95478bafa: a reload obeys a changed watchdog.
- (H1) `exabgp run` exits 0 when the daemon refused it as a second client: fail instead?
- (H2) `flow.py` (Cumulus) ignores a flow with a named protocol, and programs only the first flow of an UPDATE. Both as in 5.0.
- (H3) ~~with `exabgp.api.version=4` every command of healthcheck is refused: write the v4 form then?~~ Decided, see above.
- (H4) `python -m exabgp` exits 0 on errors the `exabgp` script exits 1 for.
- Unproven: `exabgp run --pipe` may never time out on Linux when the daemon dies mid-answer.
- (L1) ~~`neighbor { rate-limit N; }` no longer limits messages, 5.x throttled.~~ Decided, see above.
- (L2) a SIGTERM arriving before an earlier SIGUSR1 is taken is ignored. Same in 5.0, pinned by a test.
- (L3) no `down` event to the API after the last attempt `tcp.attempts` allows. Same order in 5.0.
- (L4) root's supplementary groups are kept after dropping privileges. Same in 5.0.
- (L5) TCP-AO keys look unusable on Linux: needs a 6.7+ kernel to check.
- (D1) ~~API 4 `teardown <code>` with no neighbor closes every session, 5.0 closed none.~~ Decided, see above.
- (D2) `rib clear`/`rib flush` ignore words they do not understand and act on more peers than named.
- (D3) `peer <ip> announce watchdog` acts on every neighbor. Same in 5.x.
- (D4) an operational message for a family the neighbor lacks is dropped and answered done. Same in 5.0.
- (D5) `family-allowed ipv4-garbage` creates a peer with an undefined family.
- (Y4) ~~`attribute [ 0x99 0x1c0 0x00 ]`: a flag over 0xff answers done, then resets the session at each send. Refusing it also refuses the lines where such an attribute is a duplicate and dropped today. Recommend refusing.~~ Decided, see above.
- (Y5) ~~an IPv6 address in `extended-community` (`copy-to-nexthop-ietf 2001:db8::1`) is refused alone, but sent as corrupt communities beside other odd-sized values. Recommend refusing.~~ Decided, see above.
- (Y6) ~~hexadecimal extended communities shorter than 8 octets: two of 4 octets are sent as one community. Recommend refusing.~~ Decided, see above.
- (D6) ~~API 4 `clear adj-rib` with no neighbor and no direction cleared the adj-rib-out of every peer in 5.0, and answers `error` here. Recommend taking it as 5.0 did.~~ Decided, see above.
- (V1) told, not asked: with `local-address auto` and `md5-ip`, a reconnection is no longer bound to the md5-ip. The first connection never was, and 5.0 never binds there.
- (V2) told, not asked: 77 service names of the port registry which were refused are now accepted in a flow route.
- (V3) told, not asked: two IBGP routes which differ only by an explicit `as-path [ ]` leave in two UPDATEs, as in 5.0.
- (V4) told, not asked: after `rib clear out`, `routes remove index` for a route the clear withdrew answers `removed: false` and `error`, no longer `removed: true`. The command is new in 6.0.
- (V5) told, not asked: `exabgp cli` after a command which timed out sends two pings first. If the daemon is still busy after 5 seconds the new command is not sent, and `Error: Not sent, still waiting for the answer to the previous command` is printed. Before, it was written and could run later.
- (V6) told, not asked: `exabgp cli` shows a refused command as `Error: <reason>`. A malformed history file is renamed to `cli_history.json.corrupt`, where it was deleted.
- (V7) told, not asked: TAB in `exabgp cli` no longer changes a complete address, the value after a route keyword, or a word inside a list.
- (V8) told, not asked: `routes remove index` (6.0 only) takes the index of any route `routes list` shows, not only those given by `routes add`.
- (V9) told, not asked: a helper respawned is no longer given the answers to the commands its predecessor left, nor their `session ack` and `session sync`.
- (K1) ~~DONE ON THE BRANCH, to confirm: a KEEPALIVE which finds the connection lost no longer tells the helpers of a NOTIFICATION sent, says `closing connection` in the `down` event, and keeps the routes of a Graceful Restart peer. An UPDATE which found it already did. 5.x has the same defect, so this differs from it. Commit "fix: treat a connection lost while sending a KEEPALIVE as a lost connection". Recommend keeping.~~ Decided, see above.
- (V11) ~~DONE ON THE BRANCH, to confirm: routes leave without waiting for the peer between two batches of 25: some 14,500 messages a second to a quiet peer, for 250 before. `rate-limit` paces as before.~~ Decided, see above.
- (V12) told, not asked: every way out of the daemon now sends the Cease, tells and stops the helpers and removes the pid file, as in 5.x.
- (V13) told, not asked: healthcheck with several neighbors writes another command text, does not wait for acknowledgements when it exits, and with one neighbor is unchanged.
- (V14) told, not asked: the CLI socket helper gives the daemon the commands of one client at a time, can send its own `session ping text`, reports on stderr, and ends when the daemon does. `exabgp cli` follows `exabgp_api_socketname` and `exabgp_api_socketpath`.
- (K2) ~~DONE ON THE BRANCH, to confirm: with `adj-rib-out false`, routes queued before a reload are sent after it. 5.0 drops them. Commit "fix: do not empty a session's RIB on a reload when its adj-rib was off already". Recommend keeping.~~ Decided, see above.
- (V15) told, not asked: a peer of a range which connects again is also sent the routes the API gave the range while it was away.
- (V16) told, not asked: a flow route announced again in the UPDATE of its unicast route is no longer told to the API as withdrawn, nor a withdrawn one told twice. 5.0 has no flow validation.
- (V17) ~~DONE ON THE BRANCH, to confirm: the CLI helpers exit 1 when the daemon is gone, and the pipe helper when it can not open its pipe.~~ Decided, see above.
- (V18) told, not asked: with `exabgp.bgp.passive`, up to 0.1s passes between a connection and our OPEN, as with `passive true`.
- (V19) told, not asked: the exit codes of main are unchanged by V12. 5.x returned 0 for those exits.

## Known and left open

- An ended session of a range leaves its RIB in `RIB._cache`. One per address of the range at most, and Graceful Restart needs it when the peer returns.
- `_settle()` in `cli/persistent_connection.py` tells with two pings that the daemon is done, and the socket helper needs four. It takes a command which timed out after 5 seconds and a connection coming in at that moment. Not reproduced.
- An exception the main loop does not expect leaves without `shutdown()`, as in 5.x.
- ~~`qa/bin/check_reload_cleanup` was never run on the branch: it needs the loopback alias 127.0.0.2.~~ Run since, it passes.

## Verification notes

- ~~`test_everything` refuses to start without the loopback aliases 127.0.0.2 and 127.0.0.4 (sudo). Each stage was run by its own command instead.~~ The aliases are up since 2026-12-22, and it passed 28 of 28 on c7c9a05f7.
- 2026-12-22: static checks, unit and fuzz tests plain, compiled and with `-O` on 5f7be871c. The encoding, decoding, API and
  CLI suites, plain and compiled, on b431acaf0, the configuration tools and the comparisons with 5.x on 3349c3c6a: only
  tests and this file changed after bd58b52b6. All pass, but for the two tests which need 127.0.0.4.
- Row 103 is on `main` too: a full mypyc build of 95478bafa keeps running after a SIGTERM 4 times in 1200.
- Compiled, tests which replace a method are skipped, by `needs_replaceable_methods()` for those of the review.
- `qa/bin/functional` stops every process with `sbin/exabgp` in its command line, ours or not: nothing else may run then.
- ~~Three test files were left in the main checkout by an agent.~~ Deleted on 2026-12-21, with the agreement of Thomas.

## Rejected

## Failures

Baseline on `3605085d8`: 17125 passed, 2 failed both in
`test_listener_ranged_neighbor.py`: `Can't assign requested address`, a loopback alias this Mac lacks.

## Resume point

**Last worked:** 2026-12-22

All fixes are in `main`, one commit each: `git log 95478bafa..b04c474a2`. Merged by fast-forward and pushed on
2026-12-22 at the request of Thomas, and the branch `adversarial-review` deleted. The hashes of the findings table
are those of `main`. The 5.0 branch was pushed too, at `f53e362b9`.

`api-broken-flow` of 5.0 failed in the CI on `95478bafa`, and once more after the merge. `b04c474a2` fixes a route which waited 0.1s
when queued while the session was not reading, and was lost when withdrawn meanwhile. It fits that failure, which was
not reproduced here: if it comes back, the cause is another one.

~~All fixes are on the branch `adversarial-review`, one commit each: `git log 95478bafa..adversarial-review`.~~
~~Nothing is pushed or merged. The answers to "Needs Thomas" are in, one commit each. What is left is to merge the
branch into `main`, which Thomas has not been asked yet.~~
~~The findings table names commits: do not rewrite the history of the branch.~~

`main` had three regressions from 95478bafa, rows 96 to 98: the watchdog routes given by a helper are kept
apart from the configured ones, which also answers the ownership finding of the automated security review.

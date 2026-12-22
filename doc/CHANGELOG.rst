Version explained:
 - major : codebase increase on incompatible changes
 - minor : increase on risk of code breakage during a major release
 - bug   : increase on bug or incremental changes

Version 5.0.16:
 * Feature: Python 3.15 is supported. CI tests it, the zipapp is checked
   with it, and PyPI lists it.
 * Fix: a helper which asks for "send { refresh; }" is told of the BoRR
   and EoRR of an enhanced route refresh (RFC 7313). They were decoded as
   an UPDATE, which failed: the session closed with a NOTIFICATION and
   neither was sent (#1454).
   patch by: jd9091
 * Fix: a connection found lost when sending a KEEPALIVE is a lost
   connection, as when an UPDATE finds it: the "down" event says "closing
   connection". It was taken for an expired hold timer, and the helpers
   were told of a NOTIFICATION sent on a connection already gone.
 * CI: Python 3.8 and 3.9 are tested on Ubuntu 24.04, as GitHub has
   neither for the Ubuntu 26.04 its latest runner became.

Version 5.0.15:
 * CI: this release only fixes CI, ExaBGP itself is unchanged from
   5.0.14. The 5.0.14 CI failed on Linux.
 * CI: the zipapp checks pass on GitHub's Linux and macOS runners, and
   the encoding tests run against it one at a time, as 5.0 CI runs them.
 * CI: a release container image is built from its tag push and no
   longer takes the latest tag, which belongs to main.
 * CI: the unit tests run on every Python CI tests, 3.8 included, and
   pass on Linux.

Version 5.0.14:
 * Feature: every release has a zipapp attached, exabgp.pyz: ExaBGP as
   one file, run by any Python 3.8 or later, nothing to install.
   "./release binary" builds it from the wheel and checks it runs, with
   --functional to also run the functional tests against it.
 * Feature: FlowSpec supports packet-per-second rate limits with
   "rate-limit <n> packets" (RFC 8955). Existing rate limits remain in
   bytes per second; an explicit "bytes" unit is also accepted.
 * Fix: automatic local-AS sessions advertise the resolved local ASN and
   matching ASN4 capability. Unresolved identities, AS_TRANS as a local
   identity, and four-octet identities with ASN4 disabled are refused.
 * Fix: RouterID.create() constructs a RouterID and enforces its IPv4-only
   check. It returned a plain IPv4 or IPv6 object. The configuration
   already refuses a neighbour which could reach it with an IPv6 address,
   so no OPEN was affected.
 * Fix: MULTISESSION Session Ids are decoded and checked against the
   grouping capabilities. Conflicting or missing grouping capabilities
   are refused rather than accepted or raising KeyError. The first
   repeated MULTISESSION capability is retained.
 * Fix: with multi-session enabled, ExaBGP also offers the Cisco
   capability code (131), with a flags octet and no Session Id. Offering
   only the draft code (68) caused a Cisco peer offering 131 alone to be
   refused with NOTIFICATION 2/9.
 * Fix: route-refresh and multisession capability variants belong to
   each decoded OPEN. Another peer's OPEN no longer changes an existing
   session's capability descriptions in logs and JSON.
 * Fix: after a session has been established, ordinary reconnections no
   longer advertise the Graceful Restart Restart State flag. Initial
   establishment and explicit re-establishment still claim a restart.
 * Fix: unsupported OPEN optional parameters are reported as
   NOTIFICATION 2/4. Bad Message Length notifications include the two
   erroneous length octets instead of an English error message.
 * Fix: sending or receiving an OPERATIONAL message no longer raises
   KeyError on missing peer counters. Both counters reset when the
   session closes or the peer stops.
 * Fix: IPv4 multicast announcements and withdrawals use MP attributes
   rather than the IPv4 unicast encoding. MP withdrawals do not require
   a next hop.
 * Fix: UPDATE generation separates native announcements, native
   withdrawals, MP_REACH and MP_UNREACH, preserving withdrawal-before-
   reannouncement ordering within each family. Native prefixes are not
   repeated in later MP packets, and native withdrawals are not blocked
   by oversized announcement attributes.
 * Fix: suppressing initial MP withdrawals no longer emits an empty
   UPDATE mistaken for IPv4 end-of-RIB.
 * Fix: MP attribute fragments respect the available message budget.
   An individual MP NLRI which cannot fit is logged and omitted, rather
   than causing a Cease notification and repeated session resets;
   subsequent NLRI are still considered.
 * Fix: repeated route refreshes replay each route once, with its latest
   queued replacement. Pending withdrawals exclude stale refresh
   announcements.
 * Fix: decoded attribute caches are isolated by session. One peer's
   ASN4 or AIGP negotiation no longer changes how another peer's UPDATE
   is interpreted.
 * Fix: attribute parsing is iterative and checks value lengths against
   the UPDATE's attribute section, avoiding recursion-triggered resets
   and acceptance of truncated attributes.
 * Fix: malformed standard, extended and IPv6 extended communities use
   treat-as-withdraw. Malformed Prefix-SID attributes are discarded
   without resetting the session; SRGB lengths are checked, and only
   the first duplicate Label-Index or Originator SRGB TLV is retained.
 * Fix: invalid MP attribute flags and truncated MP_REACH headers or
   next hops produce Optional Attribute Error rather than losing routes
   silently or escaping as Python exceptions. Unused attribute-flag bits
   and the MP_REACH reserved octet are ignored on receipt.
 * Fix: AS_PATH/AS4_PATH reconstruction counts AS_SET and confederation
   segments correctly. AS4_AGGREGATOR is decoded on two-octet sessions
   and reconciled with AGGREGATOR; confederation segments are excluded
   from AS4_PATH. Direct AS4_PATH re-encoding also works.
 * Fix: disabling synthesized default attributes no longer suppresses
   explicitly supplied attributes.
 * Fix: EVPN, BGP-LS, MVPN, MUP, FlowSpec, VPLS and RTC decoders consume
   the path identifier when decoding with ADD-PATH enabled. This does
   not advertise ADD-PATH support for additional families.
 * COMPATIBILITY: ADD-PATH is no longer offered for "ipv4 mup" and
   "ipv6 mup": their encoder does not emit a path identifier, so offering
   it caused a peer accepting the capability to misread the NLRI.
 * Fix: EVPN MAC/IP routes require a 48-bit MAC address. MVPN source and
   group address lengths are checked exactly before reading addresses.
 * Fix: a single-label MPLS or VPN NLRI with a clear bottom-of-stack bit
   is accepted when its remaining length identifies a nonempty valid
   prefix. Ambiguous cases and deeper label stacks retain their checks.
 * Fix: invalid FlowSpec addresses, prefix lengths and IPv6 offsets are
   refused by configuration and API parsing instead of dropping match
   components. Routes with no match components are refused, preventing
   accidental all-traffic filters; empty received FlowSpec NLRI are
   also refused.
 * Fix: FlowSpec extended lengths and IPv6 prefix offsets encode and
   decode correctly, including pattern sizing, padding and offset bounds.
 * Fix: FlowSpec ignores reserved operator and fragment bits and the
   first operator's AND bit, distinguishes IPv4 and IPv6 fragment flags,
   and refuses repeated non-prefix components rather than merging them.
   Duplicate source and destination prefixes remain accepted.
 * Fix: FlowSpec protocol and IPv6 next-header values can use any legal
   operator width. Values too large for their component's encoder are
   refused before reaching the RIB, instead of failing when re-encoded.
 * Fix: non-finite FlowSpec traffic rates are refused. Negative locally
   constructed rates are refused; received negative rates are interpreted
   as zero. Reserved bits in received traffic-marking DSCP values are
   ignored.
 * Fix: BGP-LS accepts unknown Protocol-IDs and preserves unknown Node
   Descriptor sub-TLVs. Duplicate or out-of-order Node Descriptor
   sub-TLV types are refused.
 * Fix: BGP-LS Node, IPv4/IPv6 Prefix and SRv6 SID NLRI retain their
   received bytes for RIB indexing and re-encoding. Distinct routes no
   longer collapse into one RIB key or re-encode with an empty body.
   SRv6 SID routes can also be rendered and repacked.
 * Fix: BGP-LS SRv6 LAN End.X OSPFv3 SID offsets and minimum lengths are
   corrected. Overlong End.X sub-TLV payloads and invalid IP reachability
   lengths are refused before rendering; the existing IOS XR short-
   prefix workaround is retained.
 * Fix: for compatibility, BGP-LS prefix NLRI without Local Node
   Descriptors remain accepted. Missing IP Reachability Information is
   still refused.
 * Fix: end-of-RIB NLRI JSON is a complete object, including when used
   in a list. The API response builder no longer double-wraps that
   object. The public end-of-RIB API layout remains
   '"message": { "eor": {...} }'.
 * Fix: Aggregator.json() and Aggregator4.json() work for direct Python
   callers instead of raising a formatting error. Normal daemon UPDATE
   JSON did not use these methods.
 * Fix: configured operational message blocks load correctly. Route
   distinguishers require valid syntax, numeric bounds and a four-octet
   IPv4 administrator where applicable, rather than reaching the wire
   with the wrong length. Malformed static prefixes and Prefix-SID
   syntax produce contextual configuration errors.
 * Fix: offline validation resolves automatic ASNs, rejects failed or
   empty serialization and decode results, and compares complete encoded
   message lists rather than only their first message.
 * Fix: batched API commands no longer leave their final commands
   stranded in a Python input buffer. Helper output is read from the
   same raw file descriptor that the reactor polls.
 * Fix: restarting API helpers during configuration reload no longer
   counts toward the crash-respawn limit or stops ExaBGP when respawning
   is disabled. Repeated genuine helper crashes still enforce the limit.
 * Fix: reload removes idle passive peers and unused listening sockets,
   opens newly configured listen ports, and refuses connections to peers
   being removed. Sockets still needed by other neighbours are retained.
   Shutdown no longer waits indefinitely for an idle passive peer.
 * Fix: unauthenticated BGP sessions work on Linux kernels without
   TCP_MD5SIG support. Configured authentication still fails if the
   kernel cannot provide it; authentication is not silently disabled.
 * Fix: incoming-ttl applies the receive-side TTL/hop-limit minimum to
   outgoing as well as incoming sessions. Connections send with
   outgoing-ttl when set, or 255 when incoming-ttl requests TTL security.
   Unsupported IPv4 minimum-TTL protection is reported with a warning
   rather than silently omitted.
 * Fix: IPv6 listeners still request IPv6-only operation when
   SO_REUSEADDR fails. Socket-option and listener setup failures report
   their actual causes, including refused IPv6-only operation.
 * Fix: an empty source-interface no longer requests device binding.
   Invalid interface names, unsupported binding and kernel refusal are
   diagnosed separately.
 * Fix: "exabgp cli reset" returns after sending the command instead of
   waiting for an acknowledgement it will not receive. Command echoes
   are printed only when abbreviations are expanded.
 * Fix: the FIFO control process exits with an error if its receive pipe
   cannot be opened instead of forwarding commands and waiting forever
   for unreadable responses. FIFO validation failures, control
   receive-pipe open failures and CLI command-pipe open failures are
   reported on stderr. Failed CLI command-pipe opens cancel their
   timeout alarm; failed writes close the writer descriptor.
 * Fix: withdrawing a FlowSpec rule reloads Cumulus switch ACLs rather
   than only deleting the rule file. The helper reports rule-file
   deletion failures, exceptions reloading ACLs, and messages it could
   not process.
 * Fix: diagnostics identify failed API callback error notifications,
   helper shutdown notifications and helper processes that cannot be
   stopped, as well as failed control-pipe writes.
 * QA: the RIB, route-refresh, MVPN and teardown API examples use buffered
   input and wait for sent-route and neighbour-state events, not just
   command acknowledgements or sleeps. Their processes do not respawn.
 * QA: 5.0 unit CI includes a non-fuzz run without Hypothesis. Decoder
   renderability checks and regressions cover the protocol fixes, and
   the compatibility gate records intentional differences from 5.0.13.
 * Cleanup: remove the unused VyOS CLI prototype, Python-2-only JSON
   converter and experimental exabgp.conf.yang package. The supported
   exabgp-cli entry point remains.

Version 5.0.13:
 * Fix: automatic local-AS sessions advertise the resolved peer identity,
   including the correct ASN4 capability. An unresolved ASN,
   AS_TRANS as a local identity, or a four-octet identity with ASN4
   disabled is refused rather than advertised incorrectly.
 * Fix: offline negotiation resolves automatic local-AS from a known
   peer-AS, and route validation preserves a known local-AS when
   peer-AS is automatic.
 * Fix: IPv4 multicast announcements and withdrawals use MP attributes
   instead of being sent as IPv4 unicast. MP withdrawals do not require
   a next hop.
 * Fix: an UPDATE containing native and MP routes no longer repeats its
   native prefixes in subsequent MP packets.
 * Fix: suppressing MP withdrawals during initial session output no
   longer emits an empty UPDATE mistaken for IPv4 end-of-RIB.
 * Fix: MP announcement and withdrawal fragments have independent size
   budgets. Withdrawals precede announcements across packets, so a
   reannounced prefix is not left withdrawn after fragmentation.
 * Fix: repeated route refreshes replay each route once, with its latest
   queued replacement. Pending withdrawals exclude stale refresh
   announcements.
 * Fix: route validation rejects failed or empty serialization and
   compares every emitted message, not only the first.
 * SECURITY: a peer could write data of its own into the API streams:
   fields into the JSON stream through a BGP-LS attribute, and whole
   events into the text stream through its hostname, its software
   version or a shutdown message. The output stayed parseable, so a
   program reading the API acted on data no peer had sent. BGP-LS did
   not need to be negotiated. 5.0.11 closed the JSON hostname, software
   version and NOTIFICATION cases only. Upgrade if any process reads the
   API.
 * COMPATIBILITY: three BGP-LS fields of the JSON API change.
   "link-identifiers" and "sr-adj-lan-sids" were always empty and now
   carry what the peer sent. "local-te-router-ids" was published twice
   for a router announcing an IPv4 and an IPv6 TE Router ID, and a JSON
   parser keeps only the second, so the IPv4 address was lost; it is
   published once now, holding both. "remote-te-router-id" and "sr-adj"
   have the same fault and are left alone, since fixing them changes
   their type. 6.0 renames and fixes those two.
 * COMPATIBILITY: a message of an unknown type is refused with
   NOTIFICATION 1/3 Bad Message Type, where 5.0.12 sent 1/0 Unspecific
   (RFC 4271 section 6.1).
 * COMPATIBILITY: five kinds of malformed message which 5.0.12 accepted
   are now refused, because it invented the missing data and produced a
   route or a filter the peer had not sent: a FlowSpec rule whose
   operator announces a value it does not carry, a prefix whose mask is
   longer than its address family allows, a labelled route with no
   bottom of stack bit, an MCAST-VPN route announcing more than it
   carries, and a VPN next hop whose route distinguisher is not zero.
 * Fix: ADD-PATH is no longer offered for "ipv4 mup" and "ipv6 mup".
   MUP NLRI carry no path identifier on the wire, so a peer which
   accepted ADD-PATH for MUP was told to expect four octets ahead of
   every MUP NLRI which ExaBGP never sent, and mis-framed the rest of
   the NLRI field (RFC 7911 section 3). MUP returns to the ADD-PATH
   families when its encoder writes a path identifier.
 * Fix: comparing two attributes ignored their content, so any two
   BGP-LS attributes, prefix SIDs, or large or extended community sets
   compared as equal. ExaBGP does not use that comparison itself, so
   this only affects code using it as a library.
 * Fix: a peer could stop ExaBGP with a truncated message, attribute,
   capability, route, BGP-LS TLV or operational message. These are now
   refused with a NOTIFICATION.
 * Fix: a peer could stop ExaBGP as it wrote the API stream, dropping
   every session on the machine, with a FlowSpec redirect community, a
   BGP-LS route of an unknown type, an undefined ADD-PATH value or a
   valid SRv6 TLV.
 * Fix: FlowSpec, EVPN, BGP-LS VPN and AIGP routes could produce API
   output which is not valid JSON, so a consumer lost the whole line.
 * Fix: a BGP-LS attribute was refused when a reserved flag bit was set,
   and a Multi-Topology identifier with reserved bits set was read as a
   different topology. The RFCs ask for those bits to be ignored. A
   malformed BGP-LS attribute now costs the attribute and not the
   session (RFC 7752 section 5.3).
 * Fix: an IPv6 multicast route could be configured and sent, but a
   route received in that family was refused and the session dropped. A
   BGP-LS VPN route was refused on receipt whatever the peer sent.
 * Fix: a twenty byte IPv6 extended community lost its leading zeros
   when printed.
 * Fix: a PMSI tunnel attribute whose tunnel identifier is not the
   expected width was refused or silently truncated. It is printed in
   hexadecimal now.
 * Fix: a BGP prefix SID attribute holding a TLV we do not know stopped
   the parser.
 * Fix: withdrawing a route could file it in the RIB under a second key,
   so one prefix was held twice.
 * Fix: two prefixes with the same address and a different mask had no
   defined order, so the order they were packed into an UPDATE was
   arbitrary.
 * Fix: a backslash at the end of a text, and any \uXXXX escape, stopped
   the configuration parser instead of being reported.
 * Fix: the package metadata uses the SPDX license expression of PEP 639
   and ships LICENCE.txt (#1413). The wheel still installs on Python
   3.8; building the source distribution now needs 3.9.
 * QA: CI runs every test in the tree, and every change is compared
   against 5.0.12 before it is committed.

Version 5.0.12:
 * Fix: the OPEN capabilities a peer sends are validated. HostName and
   Software Version decoded peer supplied bytes without checking the
   announced length fitted inside the capability, and invalid UTF-8 left
   the parser as a UnicodeDecodeError instead of ending the session with
   a NOTIFICATION. The AS4 capability accepted a 2 octet value, which
   RFC 6793 section 3 does not allow.
 * Fix: the AIGP attribute is parsed as the sequence of TLV it is
   (RFC 7311 section 3). AIGP.unpack() applied a bitmask to a bytes
   object, so every AIGP attribute received raised a TypeError, and it
   kept only the value, so anything which had decoded would have been
   re-advertised malformed.
 * Fix: an EVPN NLRI is length checked before it is decoded. A truncated
   route left the parser as an IndexError, a ValueError or a bare
   Exception, and a short payload was often accepted in silence because
   nothing compared it to the announced length. Each route type now
   checks its own length fields against the size of the route.
 * Fix: a BGP-LS NLRI is length checked and its TLV boundaries are
   verified. Malformed input came back as a bare Exception, a
   RuntimeError, a struct.error or an AttributeError depending on where
   it fell over, and never as a NOTIFICATION. The prefix routes now
   require the Local Node Descriptors and IP Reachability TLV which
   RFC 7752 section 3.2 makes mandatory.
 * Fix: a MUP NLRI is length checked before it is decoded. The route
   type decoders read their own length fields without knowing the
   payload held them, and the announced lengths were never compared to
   the size of the route.
 * Fix: the IP part of an extended community is validated.
   "target:1.2.3:100" raised an IndexError out of the route parser
   instead of reporting a configuration error, and "1.2.3.256" was
   accepted.
 * Fix: the API and CLI command buffers are bounded by bytes. The memory
   guard in the pipe helper measured the number of sources rather than
   what those sources had queued, so it could never fire, and a source
   which never sends a newline grew the pending line without bound.
 * Fix: an ASN given in the configuration is range checked and its
   format validated. A negative value, a value above 4294967295, an
   underscore separator, a leading sign, and dotted forms such as
   "1.2.3" or "1.65536" all loaded.
 * Fix: a base64 encoded MD5 password is validated. b64decode() was
   called without validate=True, so a character outside the base64
   alphabet was discarded rather than rejected and a mistyped password
   became a different key than the one intended. A password decoding to
   nothing was accepted as well.
 * Fix: a neighbor must be given both local-as and peer-as. Leaving
   peer-as out was indistinguishable from asking for "peer-as auto" and
   quietly turned off the check that the peer announces the ASN
   expected.
 * Fix: the cumulus flow helper validates the flow fields it writes into
   an ACL. The components were concatenated into an iptables rule as
   they came, so whatever reached those fields ended up in a file handed
   to cl-acltool. Each component is now parsed and the rule rendered
   from the parsed value.
 * Fix: the cumulus flow helper exits instead of spinning when it can
   not read stdin. The read sat inside the handler which exists so that
   one malformed message does not kill the helper, but a read error does
   not recover, so every iteration failed alike and the loop spun at
   100% CPU without making progress.
 * Fix: the cumulus flow helper removes the ACL it installed when it is
   asked to stop. ACL.end was installed as the SIGTERM handler without
   accepting the arguments python passes one, so every SIGTERM raised a
   TypeError which the broad handler swallowed, and ACL.clear() deleted
   a single rule before raising RuntimeError for a dictionary changed
   during iteration.
 * Fix: the healthcheck refuses control characters in the community,
   extended community, large community and as-path options. A newline in
   any of them split a single announce into several API commands.
 * QA: the functional test runner collects the output of a test without
   blocking the loop which drives it, so the parsing and decoding suites
   report progress as they run rather than failing every test. Parsing
   gains the --timeout its two sibling suites already had.

Version 5.0.11:
 * Fix: peer-controlled HostName, Software Version, and NOTIFICATION
   strings are escaped before they are written to JSON API streams.
 * Fix: package metadata and PyPI page content. Project metadata now has
   one source of truth in pyproject.toml, declares the BSD license,
   restores keywords, fixes project URLs, and removes the stale
   exabgpcli entry point.
 * Fix: README install, zipapp, version command, GitHub release archive,
   PyPI, and changelog links now point at working commands and URLs.
 * QA: avoid functional test deadlocks when child stdout or stderr fills
   a pipe before process exit.

Version 5.0.10:
 * Fix: the package can be installed on Python 3.13 and 3.14. The
   requires-python upper bound is removed, the PyPI classifiers list
   both versions, and the CI matrix tests them. (#1392)
 * Fix: reload crashed on a neighbor that was not established. The code
   read Neighbor.routes, which does not exist, in place of
   Neighbor.changes. (#1404)
 * Fix: every named log source stayed silent whatever the configuration
   asked for. option.load() wrote the flags to option.option while
   log_enabled() reads option.enabled, so the all-False class default
   was never replaced. (#1396)
 * Fix: a NOTIFICATION carrying non-ASCII data raised UnicodeDecodeError
   when the message was formatted. Data that does not decode as ASCII is
   now shown as a hex string. (#1397)
 * Fix: the TCP MD5 socket option is now cleared when the password is
   removed. The setsockopt call that clears the key was commented out,
   so the socket kept the key set earlier. (#1388)
 * Fix: the "Non-callable log message detected" warning was written to
   stderr and bypassed the configured log destination. It now goes
   through the log handler. Seven log calls that passed a string instead
   of a lambda are also fixed. (#1378)
 * Fix: show adj-rib json output. extensive raised an exception, route
   listing only worked for inet NLRI, and the routes array never held
   more than one entry when api.chunk was above 1. (#1385)
 * Feature: api show-routes-format selects the show adj-rib json shape.
   v1 is the default and keeps the output of 5.0.9 and earlier. v2 is
   the reworked shape, which reports non-inet NLRI. (#1390)

Version 5.0.9:
 * Fix: --env-file was ignored, it is now honoured. (#1378)
 * Fix: logging to a file was silently dropped. Bare absolute paths,
   ~-expanded paths, file:<path> and host:<addr> destinations now
   work, with a warning on invalid destinations. (#1378)

Version 5.0.8:
 * Fix: handle OPEN message with zero capabilities without crashing
   Capabilities.unpack() read the parameter type byte before checking
   whether the Optional Parameters Length was zero, raising IndexError
   when a peer sent an OPEN with no optional parameters at all (a valid
   single 0x00 byte payload per RFC 4271). The early-return guard sat
   below the offending read so it never helped. Alternative to PR #1375.

Version 5.0.7:
 * Fix: send zero-length capabilities in OPEN message (#1371)
   Route Refresh (RFC 2918), Enhanced Route Refresh (RFC 7313), and
   Extended Message (RFC 8654) capabilities were silently dropped from
   the wire OPEN message despite appearing in debug logs. These are
   valid zero-length capabilities that were incorrectly filtered out
   by a too-broad check added in PR #1221 (fcf6bb029).
 * Fix: do not send empty Hostname capability when hostname is not configured
   When hostname was None, HostName.extract() returned an invalid
   zero-length payload instead of suppressing the capability entirely.
   Also hardens the parser against truncated hostname data from peers.
 * Fix: wrap log message in lambda for lazy evaluation
   The named pipes error message in server.py triggered a non-callable
   log message warning at runtime.

Version 5.0.6:
 * Feature: add --env-file flag and EXABGP_ENVFILE env var for custom env file (#1367)
   The exabgp 5.x CLI had no way to specify a custom exabgp.env file path,
   unlike the 4.x --env flag. Two override mechanisms are now available:
   exabgp --env-file /path/to/exabgp.env server config.conf
   EXABGP_ENVFILE=/path/to/exabgp.env exabgp server config.conf
 * Fix: show error details when configuration validation fails (#1367)
   Validation errors were silently swallowed with exit code 1 and no output.
   Now writes errors to stderr with the actual parse error.
 * Fix: accept wildcard * in healthcheck --neighbor option (#1367)
   The --neighbor argument rejected * which is common in 4.x config files.
   Adds neighbor_address() validator that accepts * as a wildcard.
 * Fix: show error on stderr when server can't find config file (#1367)
   The server silently exited with code 1 when given a nonexistent config
   file. Now writes the error to stderr.
 * Fix: healthcheck uses per-state as-path instead of ignoring it
   The locally-resolved as_path variable (from --up-as-path, --down-as-path,
   --disabled-as-path) was computed but never used.

Version 5.0.5:
 * Fix: healthcheck --neighbor produced doubled neighbor prefix (#1366)
 * Fix: healthcheck crash when --ip-ifname not used (#1365)
 * Fix: Align column headers in show neighbor extensive
 * Fix: Route Refresh messages sent after new updates instead of before
   When flush adj-rib out and a new announce arrived in the same reactor
   cycle, the new route UPDATE was sent before the ROUTE_REFRESH start
   marker, violating the Enhanced Route Refresh sequence.
 * Fix: pytest collecting tests from wrong exabgp installation
   Added pythonpath to pyproject.toml so tests use local src/.

Version 5.0.4:
 * Fix: Flaky test on slow CI runners (Alpine Linux) (#1359)
   Race condition in test_connection_lifecycle where client-side TCP
   handshake completes before server thread calls accept(). Added
   retry loop instead of bare assertion.
 * Fix: Release script no longer generates debian/changelog

Version 5.0.3:
 * Fix: CLI hang on failing async commands
   ASYNC error handler now sends error response when callback fails,
   preventing the CLI from hanging indefinitely.
 * Fix: peer-id field in show neighbor extensive
   cli_data() now correctly uses peer['peer-id'] instead of peer['router-id'].
 * Fix: timedelta formatting error on Python 3.12+
   Python 3.12+ timedelta.__format__ rejects alignment specs like :>15.
   Wrapping in str() before formatting fixes the TypeError.

Version 5.0.2:
 * Fix: healthcheck (and other subcommands) not working when api.cli is enabled
   When exabgp.api.cli is true, the exabgp_cli_pipe environment variable was
   inherited by all child processes, causing 'python -m exabgp healthcheck'
   to run the CLI pipe code instead of the healthcheck subcommand.
   Only the internal CLI process now receives this variable.

Version 5.0.1:
 * Fix: ImportError when running exabgp commands (--help, version, etc.)
   Missing get_root() and get_zipapp() functions in version.py that were
   removed during 5.0.0 release but still imported by application/version.py.
   This bug prevented the 5.0.0 container from starting.
 * Fix: Critical RIB iterator crash in delete_cached_family() (cache.py:37)
   Modified dictionary during iteration causing RuntimeError on configuration reload.
   Fixed by adding list() wrapper to snapshot keys before iteration.
   The list() wrapper prevents race condition when removing families from cache.
 * Fix: Critical RIB iterator safety in cached_changes() (cache.py:51)
   No snapshot of dictionary values during iteration could corrupt iterator state.
   Fixed by wrapping values() with list() to create snapshot before iteration.
   Prevents corruption when cache is modified during concurrent access.
 * Fix: Critical race condition in RIB updates() generator (outgoing.py:220-270)
   resend() could modify _refresh_changes and _refresh_families during iteration,
   causing missing or duplicate route updates when API flush commands arrive
   during peer sending. Fixed by snapshotting both lists at function start and
   clearing immediately before yielding. The list() wrapper creates atomic snapshot,
   preventing race conditions when resend() is called mid-iteration.
 * Feature: Added comprehensive RIB stress test suite (tests/unit/test_rib_stress.py)
   18 tests covering critical bugs, race conditions, edge cases, and performance.
   Tests concurrent access patterns, empty/large RIBs, and validates that resend()
   during updates() doesn't interfere with current iteration.

Version 5.0.0:
 * Compatibility: The text encoding of AS-SEQUENCE in the AS-PATH has changed
 * Compatibility: The AS-PATH JSON format has changed
 * Compatibility: The BGP-LS Adjacency SID JSON format has changed
 * Compatibility: The command line format has changed
   whilst trying to keep backward compatibility for most usual commands
 * Feature: drop support for python2, well it is classed as feature, your opinion may vary
 * Fix: support for more than one BGP-LS Adjacency SID per link
   patch: tomjshine
 * reported: the RIB code so withdraw message before any announce are sent
   this does change the RIB behaviour sending withdrawal when it was not previously
 * Fix: parsing of SID in BGP-LS
 * Change: do not include attribute infos in updates if only sending withdrawals
   patch: Denis Krienbühl
 * Fix: Flowspec fragment (issue 1027)
 * Fix: left-over process (issue 1029 - can not be backported as python3 only)
   patch: Vincent Bernat
 * Feature: allow Ipv6 redirect
   patch: rzalamena
 * Fix: AddPath parsing issue (issue 1041)
 * Feature: Added show neighbor json to the CLI
 * Feature: use as-path with a series of [] () [{}]({}) : [] sequence, () set, {} for confed
 * Feature: support for Poetry
   patch: Ahmet Demir
 * Feature: drop support for deprecated Prefix-SID Sub-type (type-2, type-4)
   patch: proelbtn
 * Feature: add support for Prefix-SID Sub-type
   defined in draft-ietf-bess-srv6-services-11 (type-5, type-6)
   patch: proelbtn
 * Compatibility: Generic LSID are now returning lists (otherwise keys are not unique in JSON)
 * Compatibitily: Many TLV could be returned many times and were not given as list
   local-node-descriptors, remote-node-descriptors, interface-address, neighbor-address
 * Compatibility: General use of plural for the following keys
   interface-address -> interface-addresses, neighbor-address -> neighbor-addresses
 * Compatibility: change JSON for sr_capability_flags to be sr-capability-flags and data format
 * Compatibility: change node-descriptors to be list
 * Compatibility: remove L from target in JSON extended communities
 * Fix: issue with extended community generation (still not supporting ASN)
 * Feature: add support for setting BGP path ID for healthcheck.py advertised routes
 * Feature: allow routes advertised by healthcheck.py to be filtered to specific neighbors
 * Compatibility: now using 'daemon' instead of 'syslog' as syslog facility
 * Feature: Support for BGP-MUP SAFI and Extended Community
   defined in draft-mpmz-bess-mup-safi-02
   patch: Takeru Hayasaka
 * Feature: Support for the 'ipv4' and 'ipv6' options in the Announce statement to exabgp-cli
   patch: Takeru Hayasaka
 * Compatibility: remove "alias" not-a-fragment which should be not expressed as !is-fragment
 * Compatibility: the JSON string changed
 * Compatibility: "route refresh" is now "route-refresh"
 * Compatibility: Hostname capability (FQDN) is no longer sent by default - must be explicitly enabled
 * Compatibility: Python 3.13.x is now supported
 * Feature: Complete SRv6 (Segment Routing over IPv6) support for BGP-LS
   - SRv6 Capabilities TLV and SRv6 Locator TLV
   - SRv6 End.X SID TLV and SRv6 LAN End.X SID
   - SRv6 Endpoint Behavior TLV
   - SRv6 SID NLRI
   patch: multiple contributors
 * Feature: RFC 9072 Extended Optional Parameters Length for BGP OPEN
 * Feature: Software version capability for BGP (draft-abraitis-bgp-version-capability)
 * Feature: RFC 6514 MCAST-VPN Route Types 5, 6, 7 support
 * Feature: MUP (Mobile User Plane) improvements
   - Add Source Address to MUP Type 1 ST Route
   - Improved MUP Type2SessionTransformedRoute encoding and parsing
 * Feature: Add 'source-interface' parameter to peer configuration for binding TCP connections
 * Feature: Add '--ip-ifname' argument to healthcheck for setting IP addresses on physical interfaces
 * Feature: Add '--debounce' flag to healthcheck.py
 * Feature: Add 'processes-match' keyword for regex-based process matching in configuration
 * Feature: Add 'neighbor <*>' support in API for bulk route announcements to all neighbors
 * Feature: Refactor 'tcp.once' to 'tcp.attempts' for configurable connection retry limits
 * Feature: Add ACK control API commands: 'disable-ack', 'enable-ack', 'silence-ack' for per-connection ACK management
 * Feature: Add API debug command for troubleshooting
 * Feature: Add '--pipename' CLI option to allow multiple CLI instances with different named pipes
 * Feature: Add '--label-exact-match' support for exact loopback interface label matching in healthcheck
 * Feature: Announce user-defined loopback IPs when '--ip' not configured in healthcheck
 * Feature: Official container support via GitHub Container Registry (ghcr.io/exa-networks/exabgp)
 * Fix: TOCTOU (Time-of-Check-Time-of-Use) race condition in configuration parser
   Added comprehensive validation for process executables (setuid/setgid checks, file type validation)
 * Fix: Multiple bugs in EVPN implementation discovered during test coverage improvements
 * Fix: ADM/ASM unpacking issue (bytes vs string type mismatch) in operational messages
 * Fix: Shutdown communication bug (bytes/string formatting in RFC 8203 handling) in NOTIFICATION
 * Fix: Route-refresh handling (data type mismatch between reactor and API)
 * Fix: IPv6 route-target flowspec redirect encoding per RFC 8956/RFC 5701
 * Fix: Handling of non-encapsulated IPv6 in flowspec
 * Fix: RIB injection with 'neighbor <*>' - only fail if NO peer can accept route
 * Fix: Allow 'withdraw' attribute in API announcements
 * Fix: Accept 'no_export' and 'no_advertise' community names as specified in RFCs
 * Fix: Do not fail on missing nexthop in JSON API responses
 * Fix: Do not JSON-encode ACK messages without explicit option
 * Fix: Version reporting when using zipapp
 * Fix: Parser.py to allow symlinks and correct executable permission checks
 * Fix: Provide warning when closing connection causes issues
 * Fix: Critical logging bugs that could affect error reporting
 * Fix: Various Python 3.8 compatibility issues

Version 4.2.25
 * Fix: regression in 4.2.23 introduced by doctopt changes

Version 4.2.24
 * Fix: remove unused vendored code breaking 4.2.23

Version 4.2.23
 * Fix: update doctopt to master to fix issues with python3.13
 * Fix: issue with code with python 3.13
 * Fix: workaround for deprecated asyncore

Version 4.2.22
 * Fix: route reload for offline neighbors #1126
   patch: Malcolm Dodds
 * Fix: make sure we compare next-hop self and next-hop IP correctly (#1153)
   reported: gitneep
 * Compatibility: remove "not-a-fragment" "!is-fragment" should be used instead
 * Upgrade six to the latest version

Version 4.2.21
 * Fix: regressing on announcing routes from the API #1108

Version 4.2.20
 * Fix: correctly filter routes announced by the API to the right peer #1005
 * Feature: healthcheck neighbor filtering and path-information backport of #1098 and #1099
 * Fix: backport #1101 fix parsing of FlowSpec TCPFlags with NS
 * Fix: backport #1102 fix parsing of Fragment with IPv6 destinations/sources
 * Fix: bug in CLI when failing to read data

Version 4.2.19
 * Feature: force PGP signing of tags
 * Feature: backport ICMP types
 * Fix: backport healthcheck setup_ips requiring a label
   backport by: Steven Honson

Version 4.2.18
 * Feature: add ICMP experimental codes
   reported: enag11
 * Feature: PGP signing releases

Version 4.2.17
 * Feature: add flags ECE, CW and NS to TCP, (not sure if any flowspec implementation uses them) #1053
   reported by: enag11
 * Fix: bug with IGP Metric #1056
   patch by: hkml2000

Version 4.2.16
 * Fix: bacckport of fix for #1051 tcp-flag operators != and &!= return syntax error
   reported by: enag11

Version 4.2.15
 * Fix: #1035 Socket remains in CLOSED state after the interface goes down
   patch: borjam
 * Fix: #1041 backport

Version 4.2.14
 * Fix: issue reading data from the peer
   reported by: isjerryxiao
 * Feature: allow IPv6 redirect
   patch by: rzalamena
 * Fix: fix decoding of path information (inbound vs outbound)
   reported by: isjerryxiao

Version 4.2.13
 * Fix: issue when there is no route to the peer and the connection looked like it established with the API
   reported by: iddq
 * Fix: healthcheck was not ending if/when exabgp did
   reported by: mzealey
 * Fix: issue with poller
   reported by: emilstahl97

Version 4.2.12
 * Fix: issue with flow fragment (issue #1027)

Version 4.2.11
 * Feature: new release code allowing the creation of zipapp

 Version 4.2.10:
 * Fix: cache invalidation on clear command
 patch by: Boris Murashov

Version 4.2.9
 * Fix: healthcheck --sudo, --debug and --no-ack are not exclusive
   reported by: sincerywaing

Version 4.2.8:
 * Fix: restore python -m exabgp

Version 4.2.7:
 * Feature: logging parsing in debug mode will now print the JSON of updates
 * Fix: issue during restart
 * Fix: add ipv6 mpls to add-path
   patch by: adrian62
 * Fix: aggregator parsing when no space are used around ()
   reported by: thomas955
 * Fix: high CPU load to do sleeptime in second and not ms
   reported by: Gary Buhrmaster
 * Change: BGP-LS TE-RIDs are now reported as a list (as Arista reports more than one)
   patch: tomjshine
 * Fix: bad parsing in some case when capability next-hop was used
   reported: alexejli

Version 4.2.6:
 * Fix: prevent the deletion of IP addresses not added by the healthchecker

Version 4.2.5:
 * Fix: Fix loopback detection without label issue
   patch by: Ruben Herold

Version 4.2.4:
 * Change: display next-hop in flow redirect (fixes a bug with route generation too)
   reported by: Cathal Mooney

Version 4.2.3:
 * Fix: issue with sending data toward API
   reported by: jkldgoefgkljefogeg
 * Fix: bug in spin prevention (true vs True)
 * Fix: peer and local ID for show neighbor commands

Version 4.2.2:
 * Fix: issue with new respawn feature breaking the API

Version 4.2.1:
 * Feature: use vendored ip_address module for healthcheck
 * Feature: respawn option under the process (disable re-starting the api program on failure)
 * Feature: support for single announcement for the healthcheck

Version 4.2.0:
 * Feature: Support additional sub-type of BGP-Prefix-SID for SRv6-VPN
   patch by: Hiroki SHIROKURA
 * Fix: issue with pypi release (can not pip install)
   reported by: Thomas Faivre
 * Fix: on 'restart' config could improperly interference with current config which leads to inconsystent state and crash
   patch by: Alexander Petrovsky
 * Feature: "rate-limit" (per neighbor) limit the number of BGP message(s) handled per second
 * Feature: support draft-ietf-idr-flowspec-redirect-02 (previously only simpson was supported)
   patch by: Eli Lindsey
 * Feature: BGP LS IPv6 parsing support
   patch by: Tinus Flagstad
 * Feature: healthcheck handle loopback for non-Linux machines
 * Fix: use local IP for router-id when the peer is auto-deteted (and not the remote IP)
 * Fix: potential python3/python2 bytes vs string issues when generating updates
 * Fix: label is mandatory when using RD, force it, and perform better checks on the configuration
 * Fix: sending route-refresh message via the API was broken
   reported by: Konrad Zemek
 * Fix: make sure exabgpcli does not hang when exabgp.api.ack is set to False
   patch by: basyron
 * Fix: not correctly recording AFI for next-hop self use
 * Fix: removal of ip address by healthcheck
   patch by: wavezhang
 * Fix: healthcheck on ^C during time.sleep, exit gracefully
 * Fix: healthcheck do not fail if the IP address exist when we are trying to add it
 * Fix: healthcheck correctly remove the IP address on going down if it was added
 * Fix: bug when parsing passive keyword alone (was false not true)
 * Fix: was not always terminating with error code 0 when all was good
   patch by: badrabubker
 * CHANGE: large change to the configuration code (should not have any effect but the devil is in the details)
 * CHANGE: using next-hop self could lead to route generated with a IPv6 next-hop in the IPv4 next-hop
   This COULD have been accepted by peers. This version does prevent such generation.
 * CHANGE: resolve symlink when reading the file and not when parsing the configuration
   reported by: juise (with alternative patch - thank you)
 * CHANGE: the reactor was changed from using select to poll (removing the 1024 limit on connections)
 * CHANGE: rewrote setup.py, moving release code into another file

Version 4.1.5:
 * Deleted: could not install via pip install

Version 4.1.4:
 * Deleted: could not install via pip install

Version 4.1.3:
 * Deleted: could not install via pip install

Version 4.1.2
 * Feature: exabgpcli autocomplete
 * Fix: exabgpcli was not correctly removing data on the pipe in case of issues

Version 4.1.1
 * CHANGE: some message are now printed using the log routes option and not parser anymore
 * Fix: bug with functional testing code when using python3
   patch by: Cooper Lees
 * Fix: bug with ExaBGP cli not working
   reported by: jlixfeld (thank you to Cooper Lees for providing time and a test env. to reproduce)

Version 4.1.0
 * CHANGE: when redifining a single parameter option using inheritence the value will be replaced
 * CHANGE: FlowSpec TRUE and FALSE value have been updated to use the latest RFC and are therefore inverted from previous versions
 * CHANGE: an invalid netmask for a network will now cause ExaBGP to fail the parsing of the route (it can stop ExaBGP from starting with bad routes)
 * Feature: support for extended next-hop (RFC 5549)
 * Feature: implemented API for "clear adj-rib out" and "flush adj-rib out"
 * Fix: regression pointed in #873
   patch: Malcolm Dodds
 * Fix: do not crash when trying to be helpful in presenting notification message
   reported by: Adam Jacob Muller
 * Fix: issue while handling ranged neighbors
   patch: Wenxin Wang
 * Fix: accumulating families when using multiple peers
   patch: Martin Topholm (reviewed)
 * Fix: could not reload configuration
   reported by: gbock
 * Feature: better RFC5575bis support, better treat as withdraw
   patch: Christoph Loibl
 * Fix: Fix issue when using peer ASN discovery
   patch: Zac Medico
 * Fix: MD5 encoding
   reported by: Adam Jacob Muller (with an initial idea for a patch)
 * Fix: ignore unknown BGP-LS SID
   reported by: MosesN
 * Fix: badly deciding when to send or not AddPath from parsing the Capability
   reported by: ivan-balan


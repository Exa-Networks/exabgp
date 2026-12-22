Version explained:
 - major : codebase increase on incompatible changes
 - minor : increase on risk of code breakage during a major release
 - bug   : increase on bug or incremental changes

Version 6.0.0:
 * Fix: a route announced by a helper is sent at once. One in some hundreds waited 0.1s, and
   was never sent when it was withdrawn in that time.
 * Feature: `exabgp server --api-version <4|5|6|auto>` sets exabgp.api.version from the command
   line. 4, or 5 which is the same, has every helper use the commands and output of ExaBGP 5.x,
   for one which only reads and so never says which it is written for.
 * Fix: where API 4 is asked for, by that option, the environment or `system api version 4`,
   a bare `clear adj-rib` clears the adj-rib-out of every neighbor, as in 5.x, and healthcheck
   writes the commands of API 4, where each of them was refused. A bare `clear adj-rib` stays an
   error for anyone else.
 * Fix: an API 4 `teardown <code>` which names no neighbor closes no session, as in 5.x. It
   closed every one of them.
 * Fix: a route which can not be sent, with no next-hop, or labelled with no label or rd, is
   refused when the configuration is loaded and by the API. Its session was reset at every
   send, for ever. 5.x refused the one line forms too, but loaded a route block with no
   next-hop, and reset its session in the same way.
 * Incompatible: four of those kept their session in 5.x and are refused: "attributes ... nlri"
   with no next-hop and "announce { ipv4 { mpls-vpn } }" with no label, neither ever sent, a route
   block with an rd and no label, which was sent without one, and a route block with no next-hop
   held back by "watchdog" and "withdraw".
 * Fix: `rate-limit` of a neighbor is the messages a second it is sent, and is read from, as in
   5.x. It limited nothing read, and sent ten a second whatever the number.
 * Fix: `clear adj-rib out` typed in `exabgp cli` is sent to the daemon. It cleared the screen,
   which `clear` alone still does.
 * Fix: the routes of an API 4 helper which announces and exits at once are kept, as in 5.x.
   They were withdrawn when it was gone before its first command was read.
 * Fix: the BGP-LS JSON of a LAN Adjacency SID is `sr-adj-lan-sids` again, with the neighbor,
   the weight and the SIDs. It was `sr-adj-lan`, and only its flags.
 * Fix: an attribute flag of more than one octet, an IPv6 address in `extended-community`, and a
   hexadecimal extended community of less than eight octets are refused. The first reset the
   session at every send, the others were sent as other communities than those written.
 * Fix: a helper which asks for `send { refresh; }` is told of the BoRR and EoRR of an enhanced
   route refresh (RFC 7313). They were decoded as an UPDATE once written, which failed: the
   session closed with a NOTIFICATION after the BoRR, and the EoRR was never sent (#1454).
   patch by: jd9091
 * Fix: a signal which arrives while a line of the log is being written is acted on. The handler
   logged before it recorded what was asked for, and could not write in the middle of a write:
   the log said `reentrant call`, and the shutdown, restart or reload asked for was lost.
 * Feature: `exabgpcli` is back, the command line of 4.2 which programs still run: its arguments
   are one command, and the answer is the text of 5.x, where `exabgp run` answers in JSON. It
   is deprecated, says so on stderr, and is not installed unless asked for:
   `exabgp shell install exabgpcli` links that name to the program, which is what exabgp does
   when run by it. It uses the named pipes when there are some, the Unix socket otherwise, takes the
   abbreviations 5.0 took (`show neigh summary`), and exits 0 once the command is sent, refused
   or not.
 * Fix: the Red Hat package makes the `exabgpcli` its spec lists, with
   `exabgp shell install exabgpcli`. Nothing made that file since 5.0.
 * Fix: the table of `show neighbor summary` has the columns of 5.x again. `#pfx_in` had been
   added after `#recvd`, and what finds the state by counting from the right, as Andrisoft
   Wanguard does, read a number of messages instead. API 6 is answered in JSON, which is not
   changed.
 * Fix: a helper which a reload removes, or which a full reload restarts because its process
   section changed, has its routes withdrawn as `on-exit` says, as when it exits on its own.
   They stayed announced with nothing left to withdraw them. The `on-exit` and API version of
   the old helper decide, and the withdraw comes before any command of the new one.
 * Fix: a message written to a helper carries the "negotiated" block of the session only when
   its api asks for `negotiated`, as up to 5.0. Every line carried it, and a line written
   before the OPEN exchange carried an empty session, with no family and a hold time of 0.
 * Fix: what a helper writes is read as UTF-8, so a teardown can give a Shutdown Communication
   (RFC 9003) which is not ASCII; an octet which is not UTF-8 reads as U+FFFD. It was read as
   ASCII: an octet above 127 stopped the helper, every command of the same read was lost with
   it, and the NOTIFICATION was never sent.
 * Fix: a route announced through the API with `watchdog <name>` is the watchdog's, as a route
   of the configuration is: with `withdraw` it waits for `announce watchdog <name>`, and
   `withdraw watchdog <name>` takes it back. Both words were accepted and ignored, the route
   sent at once. The route stays the helper's, and goes when the helper exits.
 * Feature: `configuration validate --json` prints one JSON object per file on stdout: `valid`,
   and for an error its file, line, column, message, the words expected there and the ones which
   may have been meant, so a program does not have to read the `error:` line.
 * Change: `configuration validate -r` says an invalid route on its `error:` line, as other errors
   are said, whatever the log. Only the log said it, so nothing was printed with the log off.
 * Change: a template gives a neighbor its defaults: what the neighbor says itself wins over
   what a template it inherits says, and a template listed first in `inherit` wins over one
   listed after it. The template won, so `hold-time 30;` in a neighbor inheriting a template
   with `hold-time 60;` was 60, and a template's `peer-address`, `local-as` or `router-id`
   replaced the neighbor's own. Lists, the routes for one, still add up.
 * Fix: a neighbor inherits a template written further down the configuration. It was given
   nothing from it.
 * Change: `inherit` of a template which does not exist logs a warning. It was ignored.
 * Change: a statement no longer needs its `;` at the end of a line: the end of the line ends it,
   as does a comment after it, and `hold-time 30 }` is `hold-time 30;` then `}`. A `;` is still
   accepted, and separates two statements on one line. The words before a `}` were ignored, so
   `hold-time 30 }` set nothing and an unknown keyword there was not reported; a line without
   its `;` was refused.
 * Change: a `}` which closes no section is refused, and so is a section left open at the end
   of the configuration. The first ended the configuration, what followed it unread; the
   second was closed as if the configuration said so.
 * Change: a process needs a name, written with letters, digits, `.`, `-` and `_`, as a template
   name already was, and a word after the name of a section, or after a section which takes
   none, is refused. `process {` was a process called `{`, `process a b {` the process `a`, and
   `neighbor 127.0.0.1 extra {` or `capability x {` ignored the word.
 * Change: a boolean statement given alone is true, as `passive;` and `respawn;` always were.
   `adj-rib-in;`, `adj-rib-out;`, `manual-eor;`, `shutdown;`, `software-version;` and
   `md5-base64;` read as false.
 * Change: inside quotes, the other quote character is an ordinary character: `"it's"` and
   `'say "hi"'` are words. It became the quote to close with, so `"it's"` never closed. A quote
   in the middle of a word is refused: `ab"cd"` read as `abcd`.
 * Change: an api naming a process which is not defined, a `processes-match` matching no
   process, or both `processes` and `processes-match` in one api, refuse the configuration, and a
   reload refused for it keeps what was running. The check was made and its answer ignored: the
   neighbor loaded and told no program anything.
 * Change: `add-path { all; }` negotiates ADD-PATH for every family the neighbor negotiates, as
   `family { all; }` is every family; it negotiated it for none. An add-path block naming only
   families the neighbor does not negotiate turns the capability off. `all` given with a family,
   in `family { }` or `add-path { }`, is refused: after a family it was taken as every family.
 * Change: a prefix whose mask is no number, `10.0.0.0/x`, is refused, in the configuration and
   on the API. It was taken as the host route 10.0.0.0/32.
 * Change: a `bgp-prefix-sid` with a word its format does not expect is refused. Such words were
   skipped, a range of three numbers kept the last two, and the word after the closing bracket
   was swallowed when the value held ranges.
 * Change: a prefix of the other address family in `announce { ipv4|ipv6 { ... } }`, or in the
   API command `announce ipv4|ipv6 ...`, is refused. It was taken, and made a route of the block's
   family which could not be shown.
 * Fix: a configuration file ending on a continuation line (`\`) reads its last line once. It was
   read twice.
 * Change: a flow condition ending on `&`, `port 80&`, is refused. It was refused in brackets only,
   and outside them read as `port 80`.
 * Fix: a flow route takes its address family from what it matches. A condition was checked
   against the family of the last prefix read anywhere, a static route's included, so an IPv4 flow
   route after an IPv6 static route was refused, as was an IPv6 flow-label after an IPv4 one.
 * Fix: `route-distinguisher` on a one-line flow route, `flow { route ... route-distinguisher 1:1; }`,
   is its rd, as in a route block and on the `announce ipv4|ipv6 flow-vpn` line. It named no field
   of a flow route and the route was refused.
 * Change: an rd on the `announce ipv4|ipv6 flow` line is refused, with `flow-vpn` given as the
   family to announce it in. It made a flow route carrying an rd, which no statement printed back.
 * Fix: two flow actions to IPv6 addresses are both sent, in one IPv6 Address Specific Extended
   Community attribute. A second `copy` was dropped without a word, and a `copy` with a
   `redirect-to-nexthop-ietf` was refused as `attribute 0x19 is given twice`.
 * Change: an attribute given in the `l2vpn` section, outside a `vpls` route, is refused, as a VPLS
   field there already was. It was added to the last route read, whichever it was: in
   `static { route ...; } l2vpn { origin egp; }` it changed the static route.
 * Fix: the syntax reference and the man page no longer list the keywords which are only there
   to be refused with their reason (`endpoint;` in `l2vpn`, `labeled-unicast;` in an announce
   family, `otc;` in a neighbor): written alone, they read as statements to use.
 * Change: a word after the sub-TLVs of an sr-policy route is refused. What followed them was
   dropped without a word, a `med 5` included.
 * Change: an operational message (`rpcq`, `adm`, ...) reads its values by name, each once and in
   any order, with an optional `router-id <ip>`, and refuses a word it does not name. Two words
   were read per value in order and the rest dropped, so a `router-id` made the message short of
   a value and refused it. A counter above 32 bits is refused when read; it failed when packed.
 * Change: an API advisory is all the text after `advisory`, a pair of quotes around it removed:
   `advisory "hello world"` sent `"hello`, its first word with the quote, and dropped the rest.
 * Change: a second `operational` block adds its messages to the first; they replaced them.
 * Fix: an `md5-ip` given is kept when the local address is discovered (`local-address auto`, or
   none given). It was dropped, so a listening neighbor set its TCP MD5 key on no address.
 * Change: `inherit` takes template names, checked as where a template is named, separated by
   spaces or commas. Any word was taken, and the comma of `[ t, u ]` was looked for as a template.
 * Change: the MPLS SID of an sr-policy segment of type f, g or h is checked as a 20 bit label, as
   for the types c, d and e. Any number was taken.
 * Change: a route given two `next-hop` is refused, as any attribute given twice is; an API command
   keeps the first and logs which it dropped, as for any attribute. The second was dropped
   without a word.
 * Fix: the prefixes of `attributes ... nlri` are of one address family, a prefix of the other is
   refused. Each was made a prefix of the last one's family: `nlri 10.0.0.0/24 2001:db8::/32`
   sent a00::/24.
 * Fix: the prefix limits of two `family` blocks add up, and two different limits for one family
   are refused. The limits of the last block replaced those before it. The prefix limit and the
   add-path limit a neighbor gives win over its template's, as its other values do.
 * Fix: `next-hop self` on a MUP route is of the route's address family. It took the family of the
   last prefix read, which a MUP route does not set, so on an IPv6 route it had no family.
 * Change: with flow-validation, a flow specification sent again which is not feasible
   replaces the one received before it: that one is withdrawn, the API told, and the new
   one is held until it is feasible (RFC 4271 9). The older one stayed in the adj-rib-in,
   and a later revalidation could put it back over the newer one held.
 * Fix: the withdrawn routes of an UPDATE are processed before its NLRI (RFC 4271 9), so a
   peer at its prefix-limit which replaces one prefix by another in one UPDATE is not cut
   off with 6/1.
 * Change: prefix-limit counts address prefixes: with ADD-PATH the paths of one prefix
   count once, until the last of them is withdrawn (RFC 4486 4). Each path counted.
 * Change: with flow-validation, a flow specification held back counts against the
   prefix-limit of its family once it becomes feasible, and the session ends with 6/1 past
   it; one no longer feasible stops counting. Neither was counted nor released.
 * Change: routes which differ only by path-information are one route to a peer which did
   not negotiate ADD-PATH send for the family: it is sent the first, and when that one is
   withdrawn another is sent in its place, the prefix being withdrawn only with the last
   (RFC 4271 9.2). Each was sent, as the same UPDATE, and withdrawing one withdrew the
   prefix while another was still announced.
 * Change: a peer of a passive range is not sent a route whose next-hop is its own address,
   with a warning (RFC 4271 5.1.3). Only the first address of the range was checked.
 * Fix: after a Graceful Restart, the stale routes of a family the new session did not
   negotiate are removed when it is established (RFC 4724 4.2). They were kept, as the
   End-of-RIB which would have removed them is ignored for such a family.
 * Change: a VPLS NLRI shorter than 17 octets resets the session with 3/10, unless it is a
   12 octet BGP-AD NLRI, which is still skipped (RFC 7606 5.3, RFC 6074 7). Every length
   below 17 was skipped.
 * Fix: a Software Version capability value whose first character equals the number of
   octets after it ("0" then 48 more) is shown whole. It was read as the length octet of
   draft revision 00, which is now recognised only below 32.
 * Fix: an RT-Constraint membership of type 0x80 or 0x82, sub-type 2, which is no Route
   Target, no longer admits the Route Target of type 0x00 or 0x02 it resembles (RFC 4684,
   RFC 4360 2).
 * Change: on FreeBSD, which keeps no SYN to check, a listening socket carries the
   incoming-ttl minimum when every neighbor able to connect to it asks for the same one, so
   the handshake is checked; when they differ it carries none, with a warning (RFC 5082 3).
 * Change: sending an UPDATE restarts the keepalive timer (RFC 4271 8.2.2). A KEEPALIVE was
   sent every interval, however many UPDATEs had been sent.
 * Fix: a flow "fragment" or "tcp-flags" naming a bit twice is that bit. The bits were
   added: "syn+syn" was sent as rst, "is-fragment+is-fragment" as first-fragment.
 * Change: an empty MP_REACH_NLRI or MP_UNREACH_NLRI, or one whose length runs past the
   attributes or whose header is cut short, resets the session with 3/9 Optional Attribute
   Error, the attribute as its Data field (RFC 7606 3 (j) and 5.3, RFC 4760 7). Beside an
   IPv4 NLRI field it was treated as withdraw and the session stayed up; alone it was 3/1.
 * Change: an AS_PATH with AS_CONFED_SEQUENCE or AS_CONFED_SET segments from an external
   (EBGP) neighbour withdraws its routes when no confederation is configured too (RFC 5065
   5). It was accepted. Internal neighbours are unchanged.
 * Change: a malformed NEXT_HOP in an UPDATE whose only routes are in MP_REACH_NLRI is
   ignored (RFC 4760 3). It withdrew those routes, which carry their own next hop.
 * Change: an UPDATE with a malformed attribute treated as withdraw, discarded or ignored,
   or whose routes are withdrawn for a missing mandatory attribute or a rejected AS_PATH, is
   logged once as an error naming the reason, its NLRI and the UPDATE in hex (RFC 7606 6).
   Some of these logged at debug or not at all, and none named the routes or the message.
 * Incompatible: a link-local next hop is refused, in the configuration and from the API,
   for a neighbor with outgoing-ttl above one (draft-ietf-idr-linklocal-capability 4).
   When the peer did not advertise the Link-Local Next Hop capability, a route with a
   link-local next hop is not sent, with a warning. Both raised an error when the route was
   encoded, which reset the session in a loop, and "configuration validate" with a traceback.
 * Change: the local-link-local address is added to an IPv6 next hop only when that next
   hop is the local-address of the session (next-hop self, or written out) and outgoing-ttl
   is not above one (RFC 2545 3). It was added to every global next hop, a third party's too.
 * Change: an IPv4 route with a link-local next hop is sent as 32 octets, the unspecified
   address then the link-local one, unless the Link-Local Next Hop capability was
   negotiated as well as the Extended Next Hop Encoding (draft-ietf-idr-linklocal-capability
   5). It was sent as 16 octets, to a multihop peer too, where it is now not sent.
 * Change: an IPv4 route with an IPv6 next hop is accepted when our OPEN offered the
   Extended Next Hop Encoding for its family, whatever the peer's offered (RFC 8950 4). It
   needed both, and was refused with a NOTIFICATION otherwise. What we send still needs both.
 * Change: the Extended Next Hop Encoding capability is not sent when it has no family to
   list (RFC 8950 4). It was sent empty, with "nexthop" enabled and no entry for an IPv4
   family, or on the session of a multisession family without one.
 * Change: an OPEN with octets after its Optional Parameters is refused with an OPEN
   Message Error (2/0, RFC 4271 4.1: no padding after the message). They were ignored.
 * Incompatible: a MUP ISD or Type 1 Session Transformed route whose prefix is longer than
   the address of its AFI (32 bits for ipv4, 128 for ipv6), or of the other family, is
   refused (draft-mpmz-bess-mup-safi-05 3.1.1 and 3.1.3). "mup-isd 10.0.1.0/255" on an
   ipv4 route was sent.
 * Incompatible: a flow "fragment" given as a number is refused when it sets a bit the
   family does not define (RFC 8955 4.2.2.12, RFC 8956 3.6): 1, 2, 4 and 8 for ipv4, the
   same without dont-fragment for ipv6. "fragment 255" was sent with reserved bits set,
   and "fragment 256" as two octets where the bitmask is one.
 * Incompatible: an SR Policy route with a second preference, binding-sid, enlp, priority,
   policy-name or candidate-path-name is refused (RFC 9830 2.4, each at most once); only
   enlp was. A "binding-sid mpls" label of 0 to 15 is refused (reserved, RFC 9830 2.4.2),
   and so is an "endpoint-behavior" whose four lengths total more than 128 bits (RFC 9830
   2.4.4.2.4).
 * Change: a labelled unicast or VPN route (SAFI 4, 128) is withdrawn with one
   Compatibility field of 0x800000 in place of its labels, whatever the Multiple Labels
   Capability (RFC 8277 2.4). It was withdrawn with its labels, all of them once the
   capability was negotiated, which a receiver read as part of the prefix.
 * Change: a flow redirect community in the four-octet AS encoding (0x8208) whose AS is
   below 65536 is printed, and reported to the API, as "redirect:<asn>L:<number>". It was
   printed as the two-octet AS form, and read back as that encoding (0x8008). The flow
   "redirect <asn>L:<number>" action takes the trailing L too.
 * Incompatible: an SR Policy route is refused unless it carries the NO_ADVERTISE community
   or a Route Target in IPv4-address format, and a Tunnel Encapsulation (RFC 9830 4.2.1).
   The sr-policy statement now takes "community [ ... ]" and "extended-community [ ... ]";
   it ignored them before. A received SR Policy update missing either is treat-as-withdraw.
   Over eBGP, the default "tunnel-encapsulation auto" drops the attribute on receipt (RFC
   9012 11), so set "tunnel-encapsulation accept" to receive SR Policy from an external peer.
 * Incompatible: a flow route naming a second destination or a second source prefix is
   refused, in the configuration and from the API, 5.0 commands included (RFC 8955 4.2:
   each component type at most once). It was sent with the component twice, and a received
   one is now treat-as-withdraw.
 * Incompatible: a route whose next hop is an address of the peer it is sent to is refused
   by the configuration (RFC 4271 5.1.3). From the API, that peer is skipped with a warning
   and the other peers selected still get the route; the command fails only when no
   selected peer can take it.
 * Incompatible: "attribute [ ... ]" refuses codes 14, 15, 17 and 18 (MP_REACH_NLRI,
   MP_UNREACH_NLRI, AS4_PATH, AS4_AGGREGATOR). exabgp generates them, so a raw copy was
   sent twice, or sent between four-octet speakers where RFC 6793 4.1 forbids it.
 * Incompatible: "aigp 18446744073709551615" is refused: RFC 7311 3.2 has a receiver
   discard the maximum value, and exabgp now discards it on receipt.
 * Incompatible: an l2info extended community with a control flag other than C or S is
   refused (RFC 4761 3.2.4, the other bits must be zero).
 * Incompatible: a MUP Type 1 Session Transformed route with TEID 0, and a Type 2 with a
   TEID of 0 and a non-zero length, are refused; the draft makes TEID 0 malformed.
 * Change: AIGP is enabled by default on iBGP sessions and towards members of our
   confederation, sent and accepted (RFC 7311 3.3). It was sent there but discarded on
   receipt. "aigp disable" now stops it being sent too, and an AIGP received on a disabled
   session is logged. An unset aigp is no longer printed as "aigp disable".
 * Change: a MUP Type 1 Session Transformed route is sent with its Source Address Length
   octet, 0 when it has no source, as draft-mpmz-bess-mup-safi-05 encodes it. The -02 form
   without it is still accepted. Route types and architectures the draft does not define are
   ignored rather than passed to the API, and a malformed MUP route is skipped or withdrawn
   instead of resetting the session.
 * Change: the Software Version capability is sent in the current draft format, the
   version string with no length octet of its own. Both formats are accepted; an empty or
   undecodable value is ignored instead of refusing the session.
 * Change: an SR Policy route with an IPv4 next hop under AFI 2 is sent with a 4 octet next
   hop, and either AFI accepts a 4, 16 or 32 octet next hop (RFC 9830 2.1).
 * Change: a peer which advertised Graceful Restart and connects again while its session
   is established replaces that session once the new connection has sent a valid OPEN: the
   old one is closed without a NOTIFICATION and its routes kept as stale (RFC 4724 4.2). It
   was refused. A connection which sends no valid OPEN changes nothing. Our OPEN is sent
   first on such a connection, and on one held in a collision.
 * Change: a collision in OpenSent is decided once the OPEN of the new connection is read,
   comparing BGP Identifiers and then AS numbers (RFC 4271 6.8, RFC 6286 2.3). Every new
   connection used to replace ours.
 * Change: "teardown" and "disable" send their Cease when Graceful Restart is negotiated.
   The session was closed silently, and the peer kept our routes as stale.
 * Change: incoming-ttl (GTSM) is checked on each accepted connection, against the
   neighbor it belongs to, and is now applied to connections reaching the global listener.
   It was set on the listening socket, shared by every neighbor using it, so the last one
   configured decided for all of them (RFC 5082 3).
 * Change: ROUTE-REFRESH, OPERATIONAL and a manual End-of-RIB are only sent to a peer which
   negotiated them, a ROUTE-REFRESH or an End-of-RIB only for its negotiated families; the
   API answers error when no selected peer can take one. A ROUTE-REFRESH, BoRR, EoRR or End-of-RIB received for a family we
   did not negotiate is ignored.
 * Change: routes an Enhanced Route Refresh EoRR removes are withdrawn to the API. Routes
   kept for a Graceful Restart and routes marked by a BoRR are tracked apart, so neither
   end marker removes the other's.
 * Change: a warning is logged when a route sent to an external peer has an AS_PATH which
   does not start with our AS, "as-path [ ]" included (RFC 4271 5.1.2). What is sent is
   unchanged: exabgp sends the AS_PATH it is given.
 * Change: an OTC naming a member AS of our confederation is sent as the confederation
   identifier to peers outside it (RFC 9234 5).
 * Change: non-transitive IPv6 address specific extended communities (attribute 25) are
   removed towards external peers, as non-transitive extended communities already were.
 * Change: path attributes are sent in ascending type order, MP_REACH_NLRI and
   MP_UNREACH_NLRI first. The Partial bit is ignored on receipt (RFC 7606 3(c)): an ORIGIN
   with it set was treat-as-withdraw.
 * Change: the keepalive interval and the connection retry delay are jittered, by a factor
   between 0.75 and 1 (RFC 4271 10).
 * Change: extended communities are decoded by their whole type, ignoring only the
   transitive bit. Types which shared a class with an unrelated one (Source AS, BGP Data
   Collection, L2VPN Identifier, Route Aggregation) are shown as hex instead of as a
   traffic mark, redirect or rate, and a value one of those classes could not read no
   longer withdraws the route. Redirect to an IPv4 address (0x8108) is decoded, and
   "redirect:<ipv4>:<n>" and "redirect:<large asn>:<n>" build the 0x8108 and 0x8208 forms.
 * Change: BGP-LS Protocol-ID 4 is Direct and 5 Static configuration (RFC 9552); 227, which
   exabgp used for Static, is kept for freertr. A malformed NLRI inside a correctly framed
   one is skipped instead of resetting the session, in MP_UNREACH_NLRI as well. Several
   TLVs show different values: the SRv6 Capabilities O flag (0 or 1, from the right bit),
   the Link Protection Type flags (bit order), a one octet IGP metric (top two bits
   ignored), three octet labels (20 bits), an OSPF Adj-SID's SID, and an empty
   SR-Algorithm ([] where [0] was invented).
 * Change: more malformed input is handled the way its RFC asks instead of resetting the
   session or being accepted: a malformed SRv6 Service TLV, a PMSI Tunnel of an undefined
   type or identifier size, more labels than we announced, and an AIGP at its maximum value
   withdraw the route or discard the attribute; a 12 octet VPLS NLRI (BGP-AD, RFC 6074) is
   skipped; an MCAST-VPN route whose Originating Router's IP is neither 4 nor 16 octets is
   refused (RFC 6515).
 * Change: End-of-RIB is recognised from the message as sent, so an UPDATE left empty by
   discarded content no longer ends a Graceful Restart early.
 * Fix: exabgp starts without looking up the host's FQDN. It timed a reverse lookup to warn
   that the resolver was slow, and that lookup was the slow part: where it is not answered
   (mDNS on macOS without a reverse DNS entry) the daemon hung before its first log line.
   Nothing in the daemon uses the name; a neighbor's host-name and domain-name come from
   the configuration.
 * Fix: each peer of a ranged neighbor (`neighbor 10.0.0.0/24 { passive; }`) has a session
   and a RIB of its own. They shared the configured neighbor's, so the first peer to connect
   moved the range to start at its own address, later peers overwrote the addresses of the
   ones up, and a peer going away dropped the range's RIB.
 * Fix: a connection a configured peer refuses is sent the NOTIFICATION the peer chose:
   (6, 3) for a removed neighbor, (6, 5) for a disabled one, (6, 7) for an established
   session or a collision. None was sent; the connection was closed with no reason.
 * Fix: started as root, exabgp refuses to drop to a user who can not read its own package,
   naming the directory (`daemon.privileges.unreadable`). Installed in a 0700 directory, it
   dropped to nobody anyway and reset every session as soon as it came up, logging nothing.
 * Fix: in a group, the next-hop of an attributes line with no nlri is given to the routes
   which give none of their own. It was dropped, and each such route refused.
 * Fix: a peer selector which matches no peer is refused. `peer 192.0.2.1 announce ...`,
   with no such neighbor, announced to every peer of the helper, and `peer <ip> peer-as 1
   teardown`, with the AS wrong, tore every established session down.
 * Fix: `rib show`, `rib flush` and `rib clear` (`show`, `flush` and `clear adj-rib`) act on
   the neighbor they name and no other: show matched 10.0.0.10 for 10.0.0.1 and showed
   nothing for the documented `neighbor <ip>` form, and flush and clear ignored the
   neighbor and acted on all of them. Naming a neighbor which is not there is refused.
 * Fix: `show neighbor <ip>` shows that neighbor only: extensive and configuration matched
   any neighbor whose name contained the address, its local address or router-id included,
   and the JSON of `peer <ip> show` described every neighbor.
 * Fix: `routes list`, `routes add` and `routes remove` end their answer with done, or with
   error when a route was not added or removed, as every other command does; a client
   waited for the end of the answer until its timeout. Their JSON is written with ack
   disabled too.
 * Fix: `announce operational` refuses a message of no known kind, and one which does not
   parse, instead of answering done; `neighbor <ip> announce operational ...` is sent.
 * Fix: a group ends with error when one of its commands could not be applied. An API 6
   `peer <selector> announce|withdraw ...` written between `group start` and `group end`
   waits for the end, and an inline group with no selector, `group announce ... ; ...` as
   `exabgp decode` writes it, is taken for every peer of the helper.
 * Fix: `system crash` is answered once, with error; `session reset` closes the commands
   it drops; with exabgp.api.chunk above 1, `rib show` in JSON gives each route once.
 * Fix: a helper using API 4 is written what 5.x wrote it, checked line by line against what
   4.2 and 5.0 wrote for every configuration they accept (qa/bin/test_old_responses). The
   API 4 encoders were built on the API 6 ones and had taken their changes: the
   capabilities of an OPEN filed under their name, a label shown with its raw value
   ("label": [[100, 1601]]), a flow route's "string" without its next-hop, and text routes
   written with "next-hop no-nexthop" for flow, a next-hop for MUP and MVPN, the raw label
   value, and the next-hop after the route distinguisher. A cluster list is written in
   brackets again when it holds one cluster. The values 6.0 corrected stay corrected for
   API 4: the Graceful Restart flag names, the route origin community, the AS_SET brackets.
 * Fix: the "message" of a NOTIFICATION in the JSON API is the Data field made readable, an
   RFC 9003 Shutdown Communication decoded: a helper was given "\u0007testing", the length
   octet in the text, where 5.0 gave Shutdown Communication: "testing". API 4 is given the
   readable form as "data" too, as 5.x did.
 * Note: a helper is held to API 4 or 6 by the first command it writes. A 5.x helper which
   only reads, never writing a command, is written API 6 JSON: start ExaBGP with
   exabgp_api_version=4, or `exabgp server --api-version 4`, for it.
 * Fix: a neighbor with a flow block holds each of its routes once. The flow block kept the
   list of the routes read so far, which the neighbor took as well, so every route of the
   neighbor, static ones included, was there twice: "exabgp configuration export" listed
   each twice and "configuration validate" inserted each twice. A peer was always sent it
   once. Found by qa/bin/test_old_configs.
 * Fix: `exabgp run` and `exabgp cli` take the commands of 5.x again: `show neighbor`,
   `shutdown`, `reload`, `reset` and the shortcuts which expand to them were refused as
   unknown, the daemon holding its own CLI helper to API v6. The helper still answers in
   v6 JSON. `exabgp run reset` now waits for the daemon's answer, as 6.0 gives one, so 0
   means the queue was cleared; it exited 0 at once, while the daemon refused the command.
 * Fix: `exabgp run` reports a command it could not write, over the socket as over the
   pipe, in one line and with exit code 1. The socket raised a traceback, and the pipe left
   both its descriptors open.
 * Fix: healthcheck sets up its addresses on macOS and the BSDs: it read them from
   `ifconfig lo`, where the loopback is lo0, and added them with `ip`, which is not there.
   It now uses `ifconfig lo0 ... alias` outside Linux.
 * Fix: healthcheck stops, saying why, when it can not add an address it is to announce.
   `ip` exits 2 for an address already present and for one it was not allowed to add, and
   the checker took both as present: run without root, it announced an address the host
   did not have. Whether the address is there is now checked instead.
 * Fix: shell completion offers the subcommands exabgp accepts (configuration, migrate,
   schema, not validate), the healthcheck options it has, read from its parser (it offered
   --nexthop, --daemonize and others it never had), and in fish no file names where none
   belong.
 * Fix: an invalid environment value is reported in one line naming the variable, the value
   and the reason, rather than a traceback which dropped the reason.
 * Fix: `announce ipv4|ipv6 <family>` takes atomic-aggregate, originator-id, cluster-list,
   aigp, attribute, name, split, watchdog, withdraw and path-information, as a static route
   does. They were refused, while 5.0 accepted them and sent them.
 * Fix: a labelled or VPN route withdrawn without a label is sent with a label field, the
   Compatibility field 0x800000 of RFC 8277 2.4. It had none, so the receiver read the
   first octets of the route distinguisher, or of the prefix, as the label.
 * Fix: every announce command refuses a route which can not be sent before announcing any:
   a VPN route with no label, or a link-local next-hop without the link-local next-hop
   capability. Only `announce route` checked; the others answered done and the route
   failed when the RIB packed it.
 * Change: an IPv4 or VPNv4 route with an IPv6 next-hop and no `nexthop { <afi> <safi> ipv6; }`
   for its family adds that entry, with a warning, and so advertises the Extended Next Hop
   Encoding capability. 4.2 and 5.x sent the route to a peer which had not agreed to an IPv6
   next-hop, which RFC 8950 4 forbids; it is now sent only if the peer agrees, and dropped
   with a warning otherwise. `capability { nexthop disable; }` refuses such a route.
 * Fix: `nexthop { ipv4 unicast ipv6; }` is kept when the family block has no `ipv6
   unicast`, which RFC 8950 does not need. It was dropped without a word.
 * Fix: a route given `next-hop` twice takes the first, address and attribute alike. The
   attribute kept the first and the address the last, and `next-hop self next-hop <ip>`
   could not be packed.
 * Fix: a withdrawal with `next-hop self` of the other address family than the session is
   withdrawn; resolving self raised, the helper was answered an error and the route stayed.
 * Feature: qa/bin/test_old_commands gives every API command 4.2 and 5.0 accept to this
   tree and compares what it announces and withdraws with what the release did, as
   recorded by qa/bin/record_old_commands from the release's own grammar and code.
 * Fix: an End-of-RIB is told to the API as its own message, "message": { "eor": {...} },
   as 4.2 and 5.x told it. It was filed as an announced route with a "null" next-hop, so
   a helper written for them never saw one, and one waiting for it stopped.
 * Feature: qa/bin/test_old_scripts runs the configurations and helpers of the 4.2 and 5.0
   functional tests, copied in qa/old/, against this tree, and compares what the peer is
   announced and withdrawn. It is part of test_everything and of CI.
 * Fix: an UPDATE sent to the peer is told to the helpers subscribed to send { update; }
   as it was sent. It was decoded with the checks made on received routes, so on an EBGP
   session, whose AS_PATH starts with our AS, every announce was reported as a withdraw.
 * Fix: configuration validate no longer fails with a traceback on a route whose AS_PATH
   holds an AS_SET; the route is checked as sent rather than as RFC 9774 receives it.
 * Fix: an as-path with an AS number above 65535 is read; it raised struct.error.
 * Incompatible: a word a configuration value does not use is refused. It was ignored,
   so md5-password include "secret"; set the password to "include".
 * Incompatible: a multi-session neighbor with several families opens one session per
   family, each advertising its own family alone, as draft-ietf-idr-bgp-multisession
   intends. 5.0 meant to, but its copies of the neighbor kept every family and one name, so
   one session carried them all and sent the draft capability twice, naming no capability.
   The peer now sees as many sessions from the same address as there are families.
 * Incompatible: "router-id <ip> local-as <asn>;" written on one line is refused. 5.0 read
   the router-id and ignored the rest of the line, so the local-as was lost. Write one
   statement per line.
 * Incompatible: a source-interface name longer than 15 characters is refused, no
   interface can have one (IFNAMSIZ). 5.0 took any name, the placeholder of the
   documentation included.
 * Incompatible: "attributes ... nlri ..." in a static block announces its prefixes, as the
   API command of the same words does. 5.0 announced nothing for it, 4.2 sent each prefix as
   a withdrawal, so a line which did nothing until now starts announcing.
 * Incompatible: "announce ipv4 mpls-vpn" and "announce ipv6 mpls-vpn" from the API send
   the route as SAFI 128, as "announce route ... rd ... label" does. 5.0 packed it in the
   unicast NLRI field, where the peer read the label and the route distinguisher as the
   prefix.
 * Incompatible: "split /<len>" in "announce ipv4|ipv6 <family>" announces the more
   specifics, as "announce route ... split" always did. 5.0 took it and sent the prefix
   whole; remove "split" to keep sending it whole.
 * Incompatible: "path-information" with no value is refused, in the configuration and on
   the API. 5.0 ignored it. Give it an identifier, or remove it.
 * Change: an API 6 helper is told why a command failed in JSON, {"error": "<why>"}, before
   the error line, from every command. Most wrote "error: <why>" as text while group and api
   version wrote JSON. API 4 helpers keep the text 5.x wrote.
 * Incompatible: an API route, EOR or route-refresh for a family no selected peer carries is
   answered error, naming the family. 4.x and 5.0 answered done and sent nothing. When one
   selected peer carries it, it is sent to that peer and answered done, as before.
 * Incompatible: a flow route with no match is refused on one line too, as the "route { }"
   block already refused it: "announce flow route discard", "announce ipv4 flow discard"
   and "flow { route discard; }". 4.2 and 5.0 sent it, and a flow route with no component
   matches every packet, so its discard or rate-limit applied to all the traffic.
 * Fix: the text encoder writes the message of an operational advisory as text. 5.0 wrote
   the representation of Python bytes, advisory "b'a message'".
 * Fix: a comment after a value in the environment file is ignored. parser = true  # x
   was read as the value "true  # x", which turned the option off.
 * Fix: family { ipv6 multicast; } is accepted, as all; already asked for it.
 * Incompatible: the Route Origin extended community with a two octet AS prints its
   value as a number, origin:65001:100, and no longer as an IPv4 address.
 * Incompatible: in the JSON of the Graceful Restart capability, the Forwarding State of
   a family is "forwarding" and the Restart State is "restart"; the names were swapped.
 * Fix: group start and group end are accepted from an API 4 helper. A helper writing
   group start then announce ... was held to API 4, and its group end refused.
 * Fix: sending or receiving OPERATIONAL messages no longer fails with missing statistics
   counters; the counters are initialized and cleared with the session.
 * Fix: compiled peers observe teardown requests made during an await, and exceptions
   raised in the main loop retain their type so a Notify sends its NOTIFICATION.
 * Fix: RouterID.from_string returns a RouterID rather than a plain IPv4 address.
 * Fix: neighbor displays preserve unknown capabilities and add-path state before an OPEN,
   convert TriState values at the JSON/text boundary, and report send/receive consistently.
 * Fix: wheel build metadata reads its version from pyproject.toml rather than executing
   a runtime module outside its package.
 * Fix: compiled process configuration preserves missing/inaccessible executable errors;
   descriptor cleanup only runs after the file has been opened.
 * Fix: the retained Cumulus ACL helper parses CUMULUS_FLOW_RIB as a boolean, accepting
   1, yes, on, enable and true case-insensitively. Other values, including false, 0 and
   off, disable dry-run; previously every nonempty value enabled it.
 * Feature: the experimental mypyc build compiles the whole implementation, except the
   import-time fallback in util/mypyc.py and package initializers. Compiled wheels and
   one-file executables use the same module selection; see doc/user/compiled-build.md.
   Memory introspection with server --memory remains limited by a mypyc GC-traversal bug.
 * Incompatible: in the JSON of API 6, the capabilities of an OPEN are filed under their
   name ("multiprotocol", "asn4", ...), with the capability code inside as "code". A received
   OPEN used to file them under the code ("1", "65", ...) and a sent one under the name,
   without the code. API 4 files them under the code, as 5.x did.
 * Fix: the configuration syntax in exabgp.conf(5) is printed from the parser. The page
   written by hand said "rate-limit <enable | disable>" where a number of UPDATE messages
   per second is read, and "encoding" for the statement called "encoder".
 * Change: "exabgp configuration syntax --json" declares a section which comes out the
   same in several places once, under $defs, and refers to it: the route values of every
   announce family were repeated, and the schema was 509 KB (now 174 KB). "--yang" does the
   same with groupings (261 KB, now 97 KB).
 * Fix: a ROUTE-REFRESH which is not 23 octets, from a peer which sent the Enhanced Route
   Refresh capability, is answered with ROUTE-REFRESH Message Error / Invalid Message Length
   (7/1) and the whole message as its data, as RFC 7313 section 5 asks. The header check
   answered first with Bad Message Length (1/2), so the 7/1 was never sent. Without the
   capability the answer is still 1/2.
 * Change: the AS of a peer which sent the four-octet AS capability is the capability's value
   whatever the OPEN's My Autonomous System field holds (RFC 6793 4.1), not only when that
   field is AS_TRANS. A peer whose two fields disagree is now judged by the capability.
 * Feature: a peer refusing our OPEN with Unsupported Optional Parameter (2/4) is sent OPENs
   with no capabilities from then on (RFC 5492 3), rather than the same refused OPEN again.
 * Fix: a BGP-LS NLRI breaking an ordering rule inside an honest length (a Link NLRI's TLVs
   or a Node Descriptor's sub-TLVs not ascending, or repeated) is discarded and the rest of
   the UPDATE kept (RFC 9552 8.2.2), instead of the session being reset.
 * Incompatible: a sub-TLV repeated inside a BGP-LS SRv6 End.X or LAN End.X SID is an array
   of every occurrence in the JSON API; the first used to be lost.
 * Feature: the EVPN ESI Label (0x06/0x01) and ES-Import Route Target (0x06/0x02) extended
   communities of RFC 7432 are decoded, printed ("esi-label:<label>:<mode>",
   "es-import:<mac>") and re-encoded; they were a hex blob.
 * Change: a BGP Prefix-SID with no Label-Index TLV received on a labelled unicast route
   is discarded, the route kept (RFC 8669 3.1, 4.1, 6). Other families are unaffected.
 * Feature: the routes of a neighbor which advertised Graceful Restart are kept in the
   adj-rib-in, stale, when its TCP session is lost (RFC 4724 4.2), instead of being cleared
   when the session comes back. They go, with a withdrawal to the API, at its End-of-RIB,
   when its new OPEN drops the family or its Forwarding State bit, or after its Restart Time.
 * Feature: "flow-validation <enable | relaxed>;" on a neighbor validates the flow routes it
   sends (RFC 8955 6): one without the longest matching unicast route from the same
   neighbor and originator is held back from the API and the adj-rib-in, and announced to
   the API when a unicast route makes it valid; "relaxed" accepts flows with no
   destination. Off by default.
 * Incompatible: a route from an EBGP neighbor whose AS_PATH does not start with the
   neighbor's AS is treated as withdrawn (RFC 8955 6, RFC 4271 6.3). Set
   "enforce-first-as false;" on the neighbor of a route server, which does not prepend.
 * Incompatible: a flow route is sent with a next hop length of 0 (RFC 8955 4) unless it
   carries the draft-simpson redirect-to-nexthop community, and its flow label always in
   four octets (RFC 8956 3.7).
 * Change: a flow route matching an ICMP type or code together with a port is not
   announced, with a warning: no packet can match it (RFC 8955 4.2).
 * Fix: the two high bits of a received flow DSCP octet are ignored (RFC 8955 4.2.2.11),
   so 0xFF reads as 63 rather than 255.
 * Incompatible: a labelled unicast or VPN route configured with more than one label is
   sent with its first label only, unless both ends sent the Multiple Labels Capability,
   and never with more labels than the peer announced (RFC 8277). The stack used to go
   out whole, which a peer without the capability reads as part of the prefix.
 * Feature: "capability { multiple-labels <2-255>; }" sends the Multiple Labels
   Capability (RFC 8277) for every labelled family of the neighbor. Off by default. A
   received one is decoded, a length which is not a multiple of four refused.
 * Feature: "route-target-filter true;" on a neighbor sends its VPN and EVPN routes only for
   the Route Targets the peer advertised membership of (RFC 4684), and offers them again
   when the membership changes. Off by default, as before.
 * Change: a route decoded from one peer and handed to another neighbor honours the
   NO_EXPORT, NO_ADVERTISE and NO_EXPORT_SUBCONFED communities (RFC 1997), loses its
   non-transitive extended communities towards another AS (RFC 4360), and is sent under
   an ADD-PATH identifier of our own (RFC 7911). Routes from the configuration or the API
   are unchanged: a configured "community no-export" still goes to an EBGP neighbor.
 * Incompatible: the "data" of a received notification, in the JSON and text API, is the
   Data field the peer sent, as for one we send. It was a display form for a received one
   only, so a Shutdown Communication showed as 'Shutdown Communication: "..."' rather than
   its length octet and its text.
 * Fix: operational queries sent without a sequence number all went out with sequence 1,
   so a reply could not be matched to its query. Each now takes the next number for the
   router-id it is sent with.
 * Fix: a neighbor with "adj-rib-in false", no role, no API process reading updates and
   route logging off reset the session on the first UPDATE the peer sent. The UPDATE was
   not decoded, so the prefix limit and the RFC 7606 checks were skipped as well.
 * Fix: "rpcq ... sequence -1" was accepted by the configuration and the session failed
   when it tried to send the query. It is refused when the configuration is read.
 * Change: an OPERATIONAL message too short for its own type and length fields is refused
   by the header check with Bad Message Length (1/2), rather than by the decoder with 5/0.
 * Incompatible: LOCAL_PREF, ORIGINATOR_ID and CLUSTER_LIST received from an EBGP
   neighbor are discarded, as RFC 7606 7.5, 7.9 and 7.10 require, and the rest of the
   UPDATE is processed. A neighbor in another Member-AS of our confederation keeps them.
 * Incompatible: the Tunnel Encapsulation attribute is filtered from the UPDATEs an EBGP
   neighbor sends, as RFC 9012 11 requires. "tunnel-encapsulation accept;" on a neighbor
   keeps it, "tunnel-encapsulation filter;" also removes it inside the AS.
 * Feature: a route received from a Provider, a Peer or an RS without an OTC attribute is
   given one with the remote AS, as RFC 9234 5 requires.
 * Fix: an attribute RFC 7606 makes an UPDATE withdrawn or discarded for is logged as an
   error, naming the attribute and why, as RFC 6514 5 requires for the PMSI Tunnel attribute.
   Those routes used to change with nothing in the log.
 * Feature: BGP confederations (RFC 5065), issue #96. A neighbor "confederation {
   identifier <asn>; members [ <asn> ... ]; }" block makes local-as our Member-AS. The
   OPEN carries the identifier to a peer outside the confederation and the Member-AS to a
   peer inside; a route with no as-path gets the AS_PATH RFC 5065 gives an originated
   route; LOCAL_PREF is sent to the other members; confederation segments never reach a
   peer outside; and confederation segments from outside, or a path from another member
   not starting with an AS_CONFED_SEQUENCE, are treated as withdrawn.
 * Fix: an AS path printed by exabgp reads back as the same path. A sequence was printed
   in "( )" and a set in "[ ]", the other way round from the configuration, so a route
   shown by exabgp and given back to it swapped them. Confederation segments are written
   "confed-sequence [ ... ]" and "confed-set [ ... ]": the "{ }" form the parser claimed
   to read could never be used, as braces delimit sections of the configuration.
 * Incompatible: a route received with an AS_SET or AS_CONFED_SET in its AS_PATH is
   treated as withdrawn, as RFC 9774 requires, and an AS4_PATH from a two octet peer is
   checked the same way. They used to be accepted and passed to the API as announcements.
   "as-set accept;" on a neighbor keeps the old behaviour, for route collectors.
 * Incompatible: the routes an API 6 process announced are withdrawn when it exits, issue
   #304. They used to stay announced with nothing left to withdraw them, so a crashed
   DDoS detector kept its blackholes up. A route which replaced one from the configuration
   gives the configured route back. A respawned process starts with nothing announced and
   has to announce its routes again. A process using API 4, the commands of 4.x and 5.x,
   keeps its routes as before, so an old helper which announces and exits works unchanged.
   "on-exit keep;" or "on-exit withdraw;" in the process block decides for either API.
   "exabgp migrate conf" writes "on-exit keep;" in every process block, as "--wrap-api"
   moves the helper to API 6. Routes sent from the CLI are never withdrawn this way.
 * Fix: "api.terminate" stops exabgp when a helper process dies, issue #304. It had stopped
   working with the move to asyncio, and a helper which exited, rather than failing a write,
   was never noticed at all, so its routes stayed announced with nobody left to withdraw
   them. exabgp now shuts down, closing every session, and exits with 1. A helper which
   dies is no longer respawned when "api.terminate" is set.
 * Incompatible: "teardown" takes a code as well as a subcode. The documentation said the
   number was the error code, while the code always sent Cease with the number as the
   subcode, so "teardown 6" sent Cease / Other Configuration Change. One number keeps that
   meaning, so existing scripts send what they sent before. Two numbers are the code and
   the subcode, any value from 0 to 255, for anyone testing how another implementation
   reacts; a value IANA does not assign is logged as a warning. Text after the numbers is
   sent too: for Administrative Shutdown and Administrative Reset it is the RFC 9003
   Shutdown Communication, for anything else the Data field. "teardown" alone now sends
   Administrative Shutdown where it answered with an error, and "teardown 300" is refused
   where it raised inside the peer and closed the session without a NOTIFICATION.
 * Fix: a BoRR or EoRR received from a peer is handled as RFC 7313 section 4 describes. Both
   were taken for a refresh request and answered by replaying every route we send. A BoRR
   now marks the peer's routes for that family stale in the adj-rib-in, and the EoRR
   removes those it did not send again. With Graceful Restart from the peer, a BoRR before
   its End-of-RIB is ignored, and we no longer send a BoRR before our own End-of-RIB. "rib
   flush out" only brackets the refresh with BoRR and EoRR when the peer advertised
   Enhanced Route Refresh, where it went by our own configuration.
 * Fix: the Data field of the NOTIFICATIONs we send holds what the RFCs define. A Bad
   Message Type carries the type octet, an Unsupported Version Number carries the version
   we support, an Invalid Message Length for a ROUTE-REFRESH carries the whole message, and
   an UPDATE error about an attribute carries the attribute as it was received. They all
   carried an English sentence, which is now only in our log. When no RFC
   defines the field, the peer still gets the sentence. With no sentence the field is
   empty, where it used to repeat the name of the subcode the peer had just read.
 * Fix: a ROUTE-REFRESH with a Message Subtype other than 0, 1 or 2 is ignored and logged,
   as RFC 7313 section 5 requires. It was answered with subcode 2 of error code 7, which
   came from an expired draft, was never assigned by IANA, and closed the session.
 * Fix: a connection from a peer no neighbour matches is refused with Cease / Connection
   Rejected, the subcode RFC 4486 section 4 gives for a peer "not configured locally". It
   was sent Peer De-configured, which is for a peering which existed and was removed.
 * Fix: waiting too long for the OPEN sends Hold Timer Expired, which is what RFC 4271
   section 8 asks for in OpenSent. It sent the RFC 6608 subcode for an unexpected message,
   when no message had arrived at all.
 * Fix: a Shutdown Communication of up to 255 octets is read. RFC 9003 raised the limit
   from the 128 octets of RFC 8203 and anything longer was reported as invalid. The one we
   send is UTF-8, cut to 128 octets on a character boundary; one accented letter made it
   raise instead of being sent.
 * Fix: when the API process cannot be told a session is up, the session is closed with
   Cease / Out of Resources. It used Cease subcode 0, which IANA lists as reserved.
 * Change: the names of NOTIFICATION codes and subcodes in the log and the API follow the
   IANA registry, e.g. "Finite State Machine Error" rather than "State machine error", and
   the codes and subcodes added since RFC 4486 are named.
 * Feature: ADD-PATH (RFC 7911) for FlowSpec, issue #1140. "add-path { ipv4 flow; }" and the
   other flow families were accepted and then left out of the capability, so it was never
   negotiated. A flow route now takes "path-information <id>", in a route block, in the one
   line form and on the API, and sends it in front of the NLRI once ADD-PATH is negotiated.
   Two routes with the same match and different identifiers are two paths, where one used
   to replace the other. With "add-path send/receive" and no "add-path { }" block every
   family of the neighbor is offered, which now includes its flow families: list the
   families wanted in an "add-path { }" block to keep flow without ADD-PATH.
 * Feature: a neighbour can be disabled and enabled, issue #1013. "neighbor <ip> disable
   [<text>]" closes the session with Cease / Administrative Shutdown, the text being the
   RFC 9003 Shutdown Communication, and ExaBGP does not open another until "neighbor <ip>
   enable". A connection from the peer meanwhile is refused with Connection Rejected. The
   peer keeps its routes, and what the API announces to it while it is down is sent when
   it comes back. "shutdown true;" in the neighbor section starts it disabled, so an API
   process can load its routes before the session exists. A reload only acts on
   "shutdown" when its value changed, so it does not undo what the API did.
 * Feature: "require" as the value of a capability refuses a peer which does not advertise
   it. "asn4 require;" advertises ASN4 and closes the session with Unsupported Capability,
   as RFC 5492 describes, when the peer's OPEN does not carry it; the Data field lists our
   own capabilities the peer left out. It is accepted by asn4, route-refresh,
   extended-message, operational, software-version, nexthop and link-local-nexthop. A peer
   refused this way is not reconnected until the configuration is reloaded, as RFC 5492
   asks. Without "require", a missing capability is logged and the session runs without
   it, as before.
 * Feature: "prefix-limit N" after a family, e.g. "ipv4 unicast prefix-limit 10000;", caps
   how many routes the peer may hold with us in that family. The route which takes it past
   the limit closes the session with Cease / Maximum Number of Prefixes Reached (RFC 4486),
   carrying the family and the limit. The limit is local, so a reload changes it without
   dropping the session.
 * Incompatible: a family line accepted anything after the SAFI and ignored it. Only
   "prefix-limit N" may follow now, so "ipv4 unicast foo;" is a configuration error.
 * Incompatible: a flow route which redirects to an address now sends the community of
   draft-ietf-idr-flowspec-redirect-ip, which carries the address itself, instead of the
   one from draft-simpson-idr-flowspec-redirect-ip, which carries none and takes the target
   from the MP_REACH_NLRI next hop. The IETF document formally replaces the Simpson one and
   is in the RFC Editor queue, and the older encoding is against RFC 8955 section 4, "the
   Length of the Next-Hop Network Address MUST be set to 0". "redirect <ip>" and
   "copy <ip>" therefore put different bytes on the wire than in 5.0, and say so once in
   the log; write "redirect-simpson <ip>" or "copy-simpson <ip>" to keep the old encoding.
   "copy" also reaches the C bit of the IETF community, which was implemented and
   unreachable from any configuration before.
 * Fix: the JSON "string" of a redirect-to-IP extended community is valid configuration
   again. The copy variant rendered "copy-to-nexthop-ietf 1.2.3.4 (with copy)", which
   cannot be read back, and neither variant could be written inside
   "extended-community [ ... ]" at all. The suffix is gone, the keyword already saying it is
   a copy, and both "redirect-to-nexthop-ietf <ip>" and "copy-to-nexthop-ietf <ip>" now
   parse there. A community which can be written and not read is one the API round trip
   cannot carry.
 * Feature: "redirect-to-nexthop" takes an optional address. With one it is the IETF
   community above, which is what "redirect-to-nexthop-ietf <ip>" already did and still
   does. Without one it is unchanged, the Simpson community with the target taken from the
   route's own "next-hop", now also spelled "redirect-to-nexthop-simpson". Nothing written
   before this release changes meaning.
 * Compatibility: an UPDATE whose only routes are in an MP_REACH_NLRI no longer also
   carries a NEXT_HOP path attribute. RFC 4760 section 3 says such a message "SHOULD NOT
   carry the NEXT_HOP attribute", and that a speaker receiving one "SHOULD ignore this
   attribute", and we sent it anyway for every multiprotocol family whose next hop is an
   IPv4 address: mpls-vpn, labelled-unicast, mcast-vpn, mup, and an IPv6 route given an
   IPv4 next hop. It carried the same address as the MP_REACH_NLRI in every case we have
   recorded, so what changes is seven octets per UPDATE and one fewer place for a peer to
   read a next hop from. An MP_UNREACH_NLRI message drops it too, which RFC 4760 section 4
   allows: such a message "is not required to carry any other path attributes".
 * Fix: the end of RIB marker reported to an API process was not JSON. Every other NLRI
   renders an object, and the caller puts the result in a list, so a bare '"eor": {...}'
   made the whole line unparseable and a process reading sent updates could not decode it.
   It is now '{ "eor": {...} }'. Nothing recorded that line, which is why it went unseen.
 * Fix: a message reported to an API process as sent is now reported after it has been
   written to the socket rather than before. A process waiting on a send-update to know a
   route has left gets an answer which is true, and a write which raised is no longer
   reported as a message we sent.
 * Incompatible: the "role { otc send|disable; }" sub-option and the route-level
   "otc none" instruction are removed. RFC 9234 section 5 ends with "The operator
   MUST NOT have the ability to modify the procedures defined in this section",
   and both existed to do exactly that: with the marking off, a route handed to a
   customer carries nothing to say it was ours to give away, which is the leak the
   RFC exists to stop. Outbound marking is now unconditional for IPv4 and IPv6
   unicast, and still applies to no other family. A configuration containing either
   option is refused at parse time with a message naming the RFC, rather than
   accepted and quietly ignored; delete the line.
 * Feature: Parse and generate Only to Customer attributes (RFC 9234) on static,
   API, IP, labelled and VPN routes. Support numeric/dotted ASNs, per-session
   "otc self" and role assertions.
   Add role configuration and OPEN negotiation, unicast outbound marking/refusal,
   withdrawal of refused replacements, and ingress leak annotations and warnings.
   Configuration checks account for automatic marking and export refusal.
   This is partial RFC 9234 support: helpers still own ingress OTC insertion
   and ineligible-route exclusion.
 * Feature: RTC, route target membership (RFC 4684, AFI 1 SAFI 132), issue #1109.
   "family { ipv4 rtc; }" selects it, and membership is announced and withdrawn from
   the announce and static sections and from the API:
   "announce ipv4 rtc origin-as 65001 route-target 65001:100 next-hop self", or
   "rtc default" for the zero-length default route target. The field is origin-as,
   because every RTC UPDATE also carries the ORIGIN attribute and "origin igp" keeps
   its meaning. Received membership reaches the API as JSON, unchanged in shape for a
   full route target. ExaBGP signals membership only: it does not filter the VPN routes
   it sends by the membership its peer advertises, which section 5 allows and
   discourages, and which is recorded as a gap in qa/rfc/rfc4684.toml.
 * Compatibility: a neighbor with no family block no longer negotiates RTC (ipv4 rtc).
   It did, because the default set was every family ExaBGP decodes, and RFC 4684
   section 6 has a route reflector send VPN routes only to a peer which announced a
   matching membership: with RTC negotiated and nothing announced, a reflector which
   follows it sends no VPN routes at all, and the session looks healthy. RTC is now
   negotiated only when asked for, with "ipv4 rtc" or with "family { all; }", which
   still means every family ExaBGP knows. A program reading a peer's membership from
   the API without a family block has to add "ipv4 rtc".
 * Fix: an RTC prefix shorter than 96 bits is read as the prefix it is. RFC 4684
   section 4 carries membership as a prefix of 32 to 96 bits in as many octets as the
   length needs; the decoder took 13 octets for any of them, so the NLRI after a
   short prefix was read from the wrong place, or the UPDATE refused as truncated. A
   short prefix is reported with "prefix-length" and "route-target-prefix" and a null
   "route-target", as half a route target is not one.
 * Incompatible: an extended community "target:" or "origin:" whose global
   administrator is an AS above 65535, or is written with a trailing L, is encoded as
   the Four-Octet AS Specific type of RFC 5668 (0x02). It was encoded as the IPv4
   address type (0x01), so "target:4200000000:100" went out as the address
   250.86.234.0 and etc/exabgp/parse-community.conf's "target:120000L:123" as
   "target:0.1.212.192:123". A peer sees a different community on the wire; a dotted
   address and an AS below 65536 are unchanged.
 * Compatibility: MP_REACH_NLRI is now the first path attribute of the UPDATEs we send,
   and one UPDATE carries one NLRI field only. RFC 7606 section 5.1 asks for both: it
   SHALL be first, and a message MUST NOT hold more than one of a non-empty Withdrawn
   Routes field, a non-empty NLRI field, MP_REACH_NLRI or MP_UNREACH_NLRI. An IPv4
   announce and an IPv4 withdraw used to share one message and are two now, the
   withdrawal first, which keeps the withdraw-before-reannounce ordering the shared
   message gave. Batching is untouched: 200 prefixes are still exactly two messages.
   100 recorded wire captures moved with this, every one of them by the MP attribute
   changing position, and the JSON they are checked against did not change at all.
 * Compatibility: an OPEN carries one Capabilities Optional Parameter holding every
   capability TLV, where each capability used to be wrapped in a parameter of its own,
   so a two-family neighbour with asn4 and route-refresh sent six. RFC 5492 section 4.
   Past 253 octets the RFC 9072 extended form widens the one parameter rather than
   splitting the set, and a session with no capability to send still sends no parameter.
 * Compatibility: the Graceful Restart "Restart State" bit is set on the first OPEN a
   process sends and on no reconnection after a session has been established. RFC 4724
   section 4.2 forbids setting it unless the speaker has restarted, and we claimed a
   restart on every reconnection for the life of the process. The first OPEN still sets
   it, because ExaBGP persists nothing between runs and cannot know which case it is in,
   and asking a peer not to wait for our End-of-RIB is the cheaper way to be wrong. The
   "restart" command and a reload which changed the neighbour still set it.
 * Compatibility: several NOTIFICATION answers a peer could not act on are corrected.
   An unrecognised message type is 1/3 Bad Message Type where it was 1/0 Unspecific
   (RFC 4271 6.1). A Bad Message Length carries the erroneous Length field as its data,
   as 6.1 requires, rather than an English sentence. An unrecognised OPEN Optional
   Parameter is 2/4, which leaves 2/0 for one which is recognised and malformed so a
   peer can tell the two apart (6.2). Every error in MP_REACH_NLRI or MP_UNREACH_NLRI
   is 3/9 Optional Attribute Error rather than 3/0, as RFC 4760 section 7 asks.
 * Fix: the reserved octet of MP_REACH_NLRI is ignored on receipt, as RFC 4760 section 3
   says it should be. We answered a non-zero value with a NOTIFICATION, so one byte a
   later document may give meaning to cost the peer every route it had in every family.
 * Fix: a label stack ends where the NLRI length says it ends rather than on a sentinel
   value. RFC 8277 section 2.4 makes the Compatibility field meaningless and says it MUST
   be ignored on reception; we read those three octets as a label and stopped only on the
   bottom-of-stack bit, 0x800000 or 0x000000, so a conforming peer's withdraw carrying
   any other value was answered with "the label stack of the NLRI never ends" and a
   NOTIFICATION. True for SAFI 4 and SAFI 128. A single label with the bottom-of-stack
   bit clear is accepted too, which section 2.2 requires of a session without the
   Multiple Labels capability, and ExaBGP has never had that capability.
 * Fix: a malformed attribute no longer takes the session down where the RFC prescribes
   something else. Every one of these was a peer, sometimes several hops away, choosing
   when our adjacency dropped.
   - COMMUNITIES, EXTENDED COMMUNITIES and IPv6 Address Specific Extended Communities
     are treat-as-withdraw (RFC 7606 7.8, 7.14 and 7.15). A non-finite FlowSpec
     traffic-rate is therefore answered with a withdrawal rather than a NOTIFICATION.
   - a BGP Prefix-SID which cannot be processed is discarded and the route kept (RFC 8669
     section 6), an empty one included. An SRGB TLV of the wrong size used to leave the
     decoder as a Python exception and was reported to the peer as 1/0, a Message Header
     Error for an attribute fault.
   - a Tunnel Encapsulation attribute holding a sub-TLV which does not end where its TLV
     ends, or arriving without the transitive bit, is treat-as-withdraw (RFC 9012 section
     13). Five bytes ended the session.
   - a NEXT_HOP path attribute of any length but four is treat-as-withdraw (RFC 7606
     7.3). MP_REACH still accepts sixteen, which is where that length belongs.
   - an AS_PATH segment declaring no AS numbers is malformed (7.2), and a malformed
     AS4_PATH discards the attribute rather than withdrawing every prefix in the UPDATE.
   - an MP_REACH_NLRI or MP_UNREACH_NLRI whose flags claim transitive resets the session
     (RFC 7606 5.3 and 3(j)). The routes used to vanish with no withdrawal, no
     NOTIFICATION and one debug line, which is the outcome worse than a reset.
   - an attribute arriving with any of the four unused low bits of the Attribute Flags
     octet set is recognised. RFC 4271 4.3 says they MUST be ignored on receipt and we
     keyed the attribute registry on them, so an ORIGIN with flags 0x41 was not
     recognised and the route was withdrawn.
 * Fix: peer input which read past its own payload. An MVPN Source-AD, Shared-Join or
   Source-Join route compared a Multicast Source Length divided by eight against 4 and
   16, so a length of 129 to 135 passed the IPv6 arm, walked off the payload and raised
   an IndexError, which is not a decoder result and reached the reactor. Two octets. The
   quiet half of the same arithmetic read a length of 33 to 39 as a 32 bit address the
   peer never sent.
 * Fix: a MAC/IP Advertisement route is accepted only with a MAC Address Length of 48,
   which is what RFC 7432 9.2.1 allows. A route declaring 0, 24 or 47 was accepted, the
   six octets were read from their fixed offset anyway, and every API client was handed
   "00:11:22:33:44:55/24", a MAC prefix length nobody had sent.
 * Fix: a FlowSpec NLRI of 240 octets or more is read back. RFC 8955 4.1 puts the length
   in the low twelve bits of two octets and we shifted by sixteen, so a 300 octet NLRI,
   on the wire as f12c, was read as needing 65580 bytes and refused. pack_nlri has always
   written the correct form, so ExaBGP failed this against itself, and the refusal is
   raised where a well formed UPDATE from a conforming peer closed the adjacency instead
   of invalidating one NLRI.
 * Fix: an empty FlowSpec NLRI is treat-as-withdraw. A filter with no component matches
   every packet, so a zero length NLRI from a peer was a rule against all traffic.
 * Compatibility: FlowSpec operators no longer carry their reserved and AND bits into
   what we report. "03 89 06" rendered as "protocol 09tcp", "0C 8D 05" as "fragment
   0Ddont-fragment+first-fragment" and "03 C1 06" as "&=tcp", an AND against a pair which
   does not exist. Numeric and bitmask operators reserve different bits, so each
   component takes its own mask, and AND is cleared on the first operation of a component
   where it has no meaning. The DSCP of "mark" is masked to six bits where the whole
   octet was being reported as "mark 193".
 * Compatibility: a negative FlowSpec traffic-rate is read as zero, which is discard all
   traffic, and refused on encoding. RFC 8955 section 7.1 requires both.
   traffic-rate-packets has always done it and traffic-rate, thirty lines above it, did
   neither: a peer asking for a flow to be discarded entirely was reported as
   "rate-limit:-100", and nothing programming hardware from that reads it as discard.
 * Compatibility: an IPv6 FlowSpec prefix component sizes its pattern from the length
   minus the offset, in both directions, as RFC 8956 3.1 requires. Example 1 of that
   document decoded to an invalid NLRI before, and the packing side wrote a pattern the
   decoder could not read back. Packing now also zeroes the bits below the component's
   own mask, so "fe80::1/1" goes out as "80" where it used to go out as "fe": a prefix
   presenting bits it does not match describes something which does not exist.
 * Compatibility: a FlowSpec component type which repeats, or which arrives before a
   lower type, is treat-as-withdraw, as section 10 asks for through RFC 7606. The wire
   order was discarded and the filter re-rendered in RFC order, so the API reported a
   filter the peer had not sent, and two type 3 components, which section 4.2 ANDs and
   which can therefore never both match, were merged into "protocol [ =tcp =udp ]",
   turning a rule matching nothing into a rule matching both. Several source or
   destination prefixes are still accepted, because vendors send them and ExaBGP writes
   them, so refusing them would stop it reading back what it had written.
 * Compatibility: the fragment bitmask is split per family, so an IPv6 flow no longer
   reports a Don't Fragment bit IPv6 does not have. RFC 8955 figure 4 has DF, IsF, FF and
   LF where RFC 8956 figure 1 has only LF, FF and IsF.
 * Incompatible: a flow route whose source and destination prefixes are not all of one
   address family is refused, in the configuration and on the API, where it used to be
   accepted and changed (issue #1188). "source 10.0.0.0/24; destination 2001:db8::/32;"
   loaded as "source 10.0.0.0/24" alone, so a rule meant for one destination matched
   every destination; two destinations of different families went out as one rule; and
   "announce ipv4 flow" packed an IPv6 prefix into an IPv4 flow NLRI. A configuration
   holding such a rule now fails to load, naming the line and both prefixes, and an API
   command sending one gets an error back instead of a success. Split the rule in two,
   one per family.
 * Incompatible: the same goes for the other components of a flow route which mean
   something else, or nothing, in the other family. "flow-label" in an IPv4 rule is
   type 13, which IPv4 does not have, so the peer treated the whole NLRI as malformed;
   "dscp" in an IPv6 rule matched the 8 bit traffic class with the value meant for the
   6 bit DSCP, and "traffic-class" in an IPv4 rule the reverse; "fragment
   dont-fragment" in an IPv6 rule asked for a bit IPv6 does not define. Each is refused
   now, in whichever order the rule lists its components. "protocol" and "next-header"
   are the same type 3 in both families and are still accepted either way, as is a
   fragment component which does not ask for dont-fragment. A rule whose only family
   specific component is IPv6 (flow-label, traffic-class) is an IPv6 flow route; it was
   packed as an IPv4 one.
 * Compatibility: the IPv6 route-target redirect of RFC 8956 6.1 works (issue #927).
   "redirect [2001:db8::1]:100;" was a syntax error, the community was encoded as type
   0x0002, a plain RFC 5701 route-target rather than 0x000d, in the eight octet extended
   community attribute rather than attribute 25, and the address was installed as the
   route's next-hop. All four are fixed. What an API program receives changes twice: a
   0x000d community, until now an empty JSON "string" and hex in the text encoder, reads
   "redirect [2001:db8::1]:100" in both, and the pre-RFC draft value 0x800b, until now
   "redirect 2001:db8::1:100" in the text encoder, is hex there as it already was in
   JSON. A program matching the old text, where the number could not be told apart from
   the last group of the address, needs the brackets.
 * Fix: BGP-LS no longer refuses input RFC 9552 protects. An unrecognised Protocol-ID
   closed the session, and IANA has assigned 7, 8 and 9 since RFC 7752, so a peer doing
   BGP-LS with Segment Routing was answered with a NOTIFICATION. The gate is removed from
   all four NLRI types rather than widened, because 8.2.2 forbids judging an NLRI on the
   contents of a TLV field at all and a longer whitelist only moves the cliff to the next
   IANA assignment. An unknown Node Descriptor sub-TLV was fatal the same way, so 516 BGP
   Router Identifier closed the session; it is kept whole now and rendered under a name
   carrying its code, so it propagates byte for byte and two unknown codes do not
   collide.
 * Compatibility: a Node Descriptor sub-TLV may appear once, and the sub-TLVs of one
   descriptor must be in ascending order of type code (RFC 9552 5.2.1, 5.1 and 8.2.2). A
   peer repeating one, or sending them out of order, is answered with a NOTIFICATION. The
   check compares type codes and reads no value and no registry, so an unrecognised
   sub-TLV is still kept and propagated. Known deviation: 8.2.2 asks for the NLRI to be
   discarded where we reset the session, and that is recorded as a gap in the ledger.
 * Compatibility: a TLV three RFCs forbid to repeat now gets the answer its own document
   asks for, and they do not agree with each other. A repeated Label-Index or Originator
   SRGB inside a Prefix-SID keeps the first and drops the rest from both the parsed
   attribute and the bytes we re-advertise (RFC 8669 section 6), leaving unknown TLV types
   alone because the same section grants them propagation. A repeated Preference sub-TLV
   in a Tunnel TLV is disregarded in the JSON only, because RFC 9012 section 13 asks in
   the same breath for every sub-TLV to be propagated (RFC 9830 2.4.1 supplies the MUST
   NOT). Two SR Policy TLVs in one attribute are treat-as-withdraw (RFC 9830 2.4). A
   malformed sub-TLV is kept as an unrecognised one, with its bytes, rather than
   inventing a Preference of zero out of a short value.
 * Fix: a tunnel TLV's framing is checked even for a tunnel type we cannot decode. RFC
   9012 section 13 requires the final octet of a TLV to be the final octet of its final
   sub-TLV, and we checked it only where a decoder for the tunnel type existed, which is
   type 15 and nothing else. Nothing is interpreted by the check, which the same section
   also requires.
 * Compatibility: the JSON output gains two keys, and nothing in it is renamed or
   retyped. The question a consumer has is whether its parser still works, and the answer
   is that it does.
   - "link-local-next-hop" appears on an announce whose MP_REACH carried a 32 octet IPv6
     Next Hop, which RFC 2545 section 3 makes a global address followed by a link-local
     one. The second address was decoded and thrown away, so that JSON could not be told
     from the JSON for a plain 16 octet field, which is the one thing a 32 octet next hop
     needs to say. "next-hop" keeps meaning the global address, which is what RFC 2545
     has always said it means. An RFC 8950 pair reports its link-local too.
   - "enlp-name" appears beside the numeric "enlp" of an SR Policy tunnel encapsulation,
     which rendered as 4 where __str__ said "no-push" from a table in the same file.
     "enlp" is still an integer, and a test holds it to that.
 * Fix: a withdrawal is sent even when the announcement's attributes do not fit. One
   budget was computed from the announce attributes and the method returned outright when
   it reached zero, so roughly 4060 octets of path attributes made a 27 octet
   withdraw-only UPDATE disappear: nothing on the wire, no log an operator would connect
   to it, and a stale route left on the peer pointing at a prefix we had stopped
   advertising. With MP families the same return sat ahead of that family's MP_UNREACH
   and ahead of every later family, so one family whose attributes did not fit took the
   withdrawals of all of them. RFC 4271 4.3 makes the Path Attributes field optional and
   RFC 4760 section 3 says an UPDATE carrying MP_UNREACH_NLRI need not carry any other
   attribute, so the announce budget cannot bear on a withdrawal. Only the announcement
   is refused now, and its log no longer says "attributes_too_large" about a withdrawal.
 * Fix: the AS path is reconstructed the way RFC 6793 counts it. An AS4_PATH whose only
   segment was an AS_SET deleted the entire AS_SEQUENCE of the AS_PATH it was merged into,
   because "all but the last len4" was written as a slice which empties the list when len4
   is zero: "(65001 23456)" with an AS4_PATH of "[100000]" came out as "[ 100000 ]" with
   65001 gone, and a peer chooses what it puts in its AS4_PATH. The reconstruction now
   counts AS numbers as RFC 4271 9.1.2.2 counts them, takes whole leading segments from
   the AS_PATH until the count is reached, and coalesces adjacent sequences afterwards.
   Four-octet AS handling is corrected with it: the AS4_PATH we build drops confederation
   segments and is omitted entirely when nothing is left, since an empty one is malformed
   under section 6; a received AS4_PATH no longer folds a confederation segment into what
   we publish; an AGGREGATOR which is not AS_TRANS drops both AS4_ attributes and one
   which is AS_TRANS drops itself, as 4.2.3 requires; and AS4_PATH and AS4_AGGREGATOR
   from a four-octet peer are discarded rather than merged, as 4.1 requires.
 * Fix: each half of a "community <asn>:<value>" is bounded at sixteen bits, and each
   field of a "large-community" at thirty-two. Both halves were checked against the
   ceiling of the "0x..." form instead, so "community 1:65536" was accepted and carried
   out of the value into the AS field: ExaBGP announced 2:0 to every peer and reported
   2:0 back through the API, a community belonging to an AS the operator never named,
   with nothing anywhere saying a number had been changed. "community 65536:1" and
   "large-community 1:2:4294967296" passed the same check and left the parser as a struct
   error, so a typo in a configuration file came out as a traceback with no line named.
   The message now says which half was wrong and what its range is.
 * Fix: a neighbor holding an operational section loads again. It failed with "'tuple'
   object has no attribute 'afi_safi'", on a configuration shipped in this repository.
 * Fix: incoming-ttl and outgoing-ttl each do their one job, in both directions. GTSM
   (RFC 5082) is a minimum TTL accepted from the peer and a TTL we send with, and neither
   knob was applied to both kinds of session. A session we opened got outgoing-ttl and no
   inbound check at all, so every session this side initiated ran without the half which
   rejects a forged packet from off-link, whatever was configured. A session the peer
   opened never got outgoing-ttl, and inherited from the listening socket a sending TTL
   equal to the minimum we accept, where RFC 5082 section 3 has a GTSM sender use 255. An
   accepted connection now takes the sending TTL of the neighbour it matched: outgoing-ttl
   when configured, else 255 when incoming-ttl is, else the kernel default. For the usual
   "incoming-ttl 255" that is what passive sessions already sent, so no working GTSM pair
   changes behaviour on the wire.
 * Fix: the IPv4 inbound TTL check is installed on Linux and FreeBSD. CPython exports
   socket.IP_MINTTL on no platform at all, so the lookup failed everywhere and the check
   had never been installed on any host, while the warning which reported it named the
   platform as the reason. The option number now comes from the kernel headers, 21 on
   Linux and 66 on FreeBSD, which is what the IPv6 side has always done. macOS has no
   equivalent option and says so, rather than quietly setting the outgoing TTL instead
   and leaving an operator who configured ttl-security with a session, no warning and no
   inbound protection. Still open, and recorded: the listening socket is shared per
   address and port, so neighbours behind it with different incoming-ttl values get
   whichever was set last.
 * Fix: "exabgp cli reset" says when it reset nothing. No socket in any search location,
   no fifo, a connection refused because the daemon is not running, and a write which
   failed part way through all printed nothing and exited 0, so a script or a CI job
   checking the status was told the reset had succeeded when no byte had left the process.
   Each of the four names what went wrong on stderr and exits 1. There is still no
   acknowledgement to wait for, so 0 means the command reached the transport.
 * Fix: an unusable "exabgp_api_socketpath" is reported rather than ignored. The search
   fell through to the standard locations, where it can attach to a different daemon's
   socket than the one the operator named.
 * Fix: the API and the CLI report failures they used to swallow. A failed ack, which
   stops the reactor sending "done" and times out every CLI command with nothing saying
   why; a socket file which could not be removed and then outlives the process; a pipe
   whose reader has gone, which returned 0 and had the caller retry the same line for
   ever; the relay thread of "exabgp migrate" giving up and dropping every line after it;
   a history file which could not be read and was then overwritten at exit. The CLI also
   no longer prints its "the daemon has restarted" warning for a truncated pong, says so
   when a shutdown signal could not be delivered rather than reporting the session over
   while it carries on, and no longer caches an empty neighbour list for five minutes
   after one failed query, which left "peer <TAB>" offering no neighbours at all.
 * Fix: a listening socket sets SO_REUSEADDR and IPV6_V6ONLY independently. They were set
   inside one try, so a platform refusing the first skipped the second and the listener
   accepted IPv4-mapped connections matching no configured neighbour.
 * Fix: the configuration schema names a section whose import failed instead of answering
   as though the section did not exist, which sent the operator hunting a typo rather
   than a broken install.
 * Fix: the flow helper reloads the switch policy when it removes a rule. ACL.remove
   deleted the rule file and stopped, where insert and clear both run "cl-acltool -i", so
   a DROP rule stayed programmed after ExaBGP had withdrawn the route and kept dropping
   traffic for a flow ExaBGP had forgotten, until the next announce or a session reset
   happened to reload the policy directory.
 * Fix: the ADD-PATH path identifier is taken off the wire for EVPN, BGP-LS, MVPN, MUP,
   SR-Policy, FlowSpec, VPLS and RTC. Each read its first field from the identifier's
   first byte and left the four octets in the buffer, so every NLRI after the first in the
   same UPDATE was read from the wrong offset (RFC 7911 section 3). No live session
   reaches this, because the capability is offered only for unicast, labelled unicast and
   VPN, but the offline tools build the capability from the configured families
   unfiltered, so "exabgp decode", "exabgp encode" and "configuration validate" did.
   The encoders still write no path identifier for those families, which is why they are
   not offered.
 * Feature: doc/RFC_COMPLIANCE.md, a generated table of what ExaBGP does about every
   normative sentence of the RFCs it implements, published with the code. 24 RFCs and 213
   binding requirements, of which 207 are proven by tests driving real wire bytes,
   positive and negative, and 40 requirements we do not meet, each carrying a reason and
   several of them demonstrated by a test which fails on purpose rather than described in
   a plan file. Every quote in the table is checked against the RFC as published, held in
   qa/rfc/text/, on every run, so a requirement a document does not contain cannot appear
   in it. Generated by "./qa/bin/check_rfc_compliance --markdown" from the ledgers under
   qa/rfc/, which qa/rfc/README.md explains, and the count of untested requirements per
   RFC can only fall.
 * Fix: Compare every message in route validation roundtrips.
 * Fix: Report configured encoding errors without a traceback.
 * Fix: Reject failed and empty route serialization during validation.
 * Fix: Refresh established handler context after neighbor reload.
 * Fix: Fold route replacements into deduplicated refresh snapshots.
 * Fix: Admit outgoing paths only at yielded update boundaries.
 * Fix: Preserve path admissions across live RIB resets.
 * Fix: Budget MP UPDATE fragments independently and withdraw first.
 * Fix: Suppress empty UPDATEs when MP withdrawals are disabled.
 * Fix: Clear native NLRI after emitting its UPDATE.
 * Fix: Preserve IPv4 multicast SAFI in UPDATE messages.
 * Fix: Construct schema IP announcements through NLRI settings.
 * Fix: Preserve ASN identities in offline negotiation.
 * Fix: Preserve four-octet ASNs when building and merging paths.
 * Fix: Recover negotiated ASNs from numeric ASN4 capabilities.
 * Fix: Advertise the effective local ASN in OPEN capabilities.
 * Fix: ADD-PATH is no longer offered for "ipv4 mup" and "ipv6 mup". MUP NLRI carry no
   path identifier on the wire, so a peer which accepted ADD-PATH for MUP was told to
   expect four octets ahead of every MUP NLRI which ExaBGP never sent, and mis-framed
   the rest of the NLRI field. RFC 7911 section 3. MUP returns to the ADD-PATH families
   when its encoder writes a path identifier.
 * Fix: An NLRI queued twice under different attributes and then withdrawn no longer sends
   the replaced announce after the withdraw, which left the peer holding a route ExaBGP had
   just withdrawn. Announcing the same NLRI twice without withdrawing it still sends both,
   as before.
 * Fix: Complete PATHS-LIMIT enforcement for existing ADD-PATH families.
   - Keep peer limits across update batches, replacements, and route refreshes.
   - Retain suppressed candidates and promote them when an advertised path is withdrawn.
   - Group promoted paths the way announced ones are grouped.
   - Log a path the peer's limit keeps off the wire, and log it again when it is promoted.
   - Ignore later duplicate capability tuples even when the first limit is zero.
   - Reject trailing tokens after an ADD-PATH family limit.
   - Ignore, without closing the session, PATHS-LIMIT families past what one capability can carry.
   - Bound the incoming audit at one path per prefix beyond the advertised limit.
   - Keep only the withheld paths for enforcement, so a limit no longer makes
     "adj-rib-out false" replay and withdraw routes for that family alone.
   - Backfill the prefixes a batch of withdrawals touched in the order they were
     withdrawn, rather than in the order their hashes fell.
 * Compatibility: BGP-LS ip-reachability-tlv JSON key changed from "ip" to "prefix"
   - Now includes prefix length in CIDR notation (e.g., "10.134.2.88/30")
 * Compatibility: BGP-LS Adjacency SID JSON key changed from "sr-adj" to "sr-adjs"
   - Now outputs as array of objects instead of duplicate keys
 * Compatibility: BGP-LS Remote Router ID JSON key changed to "remote-router-ids"
   - Now outputs as array of strings instead of duplicate keys
   - IPv4 and IPv6 router IDs properly merged into single array
 * Compatibility: three more BGP-LS members become arrays, completing what 5.0.13
   left to this release. Each repeated its JSON key when the peer sent the TLV more
   than once, and a JSON parser keeps only one of a duplicate pair.
   - "area-id" becomes "area-ids" (RFC 9552 5.3.1.2, a node may be in several areas)
   - "sr-prefix-sid" becomes "sr-prefix-sids" (RFC 9085 2.3.1, one per algorithm)
   - "srv6-locator" becomes "srv6-locators" (RFC 9514 7.1, one per algorithm)
   - Each is an array whether one TLV arrives or several, so the member keeps one type
   - Prefix-SID also emitted four loose members with no object around them
 * Fix: BGP-LS reserved bits are ignored on receipt rather than refused or read.
   RFC 8667 2.2.1, which RFC 9085 defers to: "Other bits: MUST be zero when originated
   and ignored when received".
   - Thirteen flag TLVs refused any octet whose reserved bits were not all zero, and
     LinkState carries DISCARD, so a peer setting one lost its whole BGP-LS attribute.
     That is the forward compatibility failure reserving bits exists to prevent: every
     ExaBGP peer would discard the attribute on the day a later RFC assigns one.
   - The Multi-Topology descriptor (TLV 263) read all sixteen bits of a field which is
     four reserved bits and a 12 bit MT-ID (RFC 9552 5.2.2.1), so a peer setting them
     reported MT-ID 2 as 61442. Identity is the wire bytes, so the same link in the
     same topology also indexed twice; that half is unchanged and is noted in the test.
   - Nothing accepted before renders differently: a reserved bit could only ever have
     been zero to get through.
 * Compatibility: BGP-LS renders a byte string by what RFC 9552 says it carries, and
   the two kinds were being rendered as one.
   - The opaque envelopes (1025, 1097, 1157) carry IGP TLVs this decoder does not look
     into, so they render hex. 1097 and 1157 decoded them as text with replacement
     characters, so anything not valid UTF-8 reached the API as U+FFFD and the value the
     peer sent could not be recovered. 1025 already rendered hex, so the three did not
     agree with each other either.
   - The names (1026 Node Name, 1098 Link Name) are read leniently. RFC 9552 5.3.1.3 and
     5.3.2.7 both say the field "is encoded in 7-bit ASCII" and make RFC 5890 ToASCII the
     sender's job, so a peer putting raw UTF-8 on the wire is not conformant. ExaBGP
     accepted only ASCII and discarded the whole BGP-LS attribute otherwise, which is a
     router losing its router-ids, metrics and SIDs over a descriptive field. Non-ASCII
     names now render as UTF-8, best effort. A conformant name is unaffected, since
     UTF-8 is a superset of ASCII.
 * Compatibility: a BGP-LS attribute TLV which repeats where the RFC does not allow it to
   is rendered as an array under its own key, and the attribute survives. Measured before
   any of this work: 33 of the 38 non-repeating TLVs collided, and the member was silently
   overwritten, so a consumer read one of the two and could not tell. An earlier state of
   this release answered that by discarding the whole attribute, citing RFC 9552 5.3.2.
   That section is a table of Link Attribute TLVs and holds no such rule, 5.3.2.1 says the
   opposite for auxiliary Router-IDs, and the three syntactic checks of 8.2.2 are all
   lengths, so the refusal threw away every TLV a peer had sent to avoid one ambiguous
   JSON key. The ambiguity is real and the answer is a rendering one: a key more than one
   TLV wants is written once, as an array. A TLV arriving alone renders exactly as before,
   and a TLV ExaBGP does not implement is neither refused nor merged away.
 * Compatibility: a relative program path in a "run" command resolves to the first
   candidate which exists, not the last. The search order is /etc/exabgp, then the
   directory holding the configuration file, then $PATH in order, and the scan used
   to continue past a match and keep whichever candidate it found last. A helper
   sitting next to the configuration was therefore shadowed by any same-named
   executable further down $PATH. Anyone relying on that shadowing needs an absolute
   path now.
 * Fix: an IPv4 route-distinguisher written with the wrong number of octets says so.
   '1.2.3:100' and '1.2.3.4.5:100' were already refused, but by RouteDistinguisher
   counting the bytes it was handed, so the operator was told "requires exactly 8
   bytes, got 7" and never which token caused it.
 * Compatibility: Drop support for Python 3.7
 * Feature: Add type annotations to the codebase for better type safety
 * Change: the engine runs on asyncio, Python's event loop, in place of ExaBGP's own, with no
   way back. Nothing changes for a user: the configuration, the API and the behaviour are the
   same, API callbacks written as generators still work, and the full unit and functional
   test suites pass on the asyncio engine.
 * Feature: Dynamic shell completion generation for Bash, Zsh, and Fish
   - Install with: `exabgp shell install [bash|zsh|fish]`
   - Auto-detects current shell if not specified
   - Complete subcommands, options, and .conf files
 * Feature: Enhanced interactive CLI (exabgpcli, or exabgp cli)
   - Intelligent tab completion for commands and neighbors
   - JSON pretty-printing for responses
   - Command descriptions and help text
   - Dual transport support (Unix sockets + named pipes)
   - '?' key for inline help
   - Graceful signal handling (Ctrl+C)
 * Feature: Health monitoring API commands (ping and status)
 * Fix: Python 3.12+ compatibility improvements
 * Fix: Split concatenated SAFI values in AFI.implemented_safi()
 * Fix: CLI graceful exit via signal-based shutdown
 * Fix: RIB race conditions and iterator bugs in async mode
 * Add: Complete test suite runner (qa/bin/test_everything)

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


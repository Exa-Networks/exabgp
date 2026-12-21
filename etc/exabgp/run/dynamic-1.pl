#!/usr/bin/perl

use strict;
use warnings;

# Ignore Control C
# allow exabgp to send us a SIGTERM when it is time
$SIG{'INT'} = sub {};

# make STDOUT unbuffered
select STDOUT; $| = 1;

while (1) {
    # commands are case sensitive
    print "announce flow route { match { source 10.0.0.1/32; destination 1.2.3.4/32; } then { discard; } }\n";
    sleep 10;
    print "announce route 192.0.2.1 next-hop 10.0.0.1\n";
    sleep 10;
    print "withdraw route 192.0.2.1 next-hop 10.0.0.1\n";
    sleep 10;
    print "withdraw flow route { match { source 10.0.0.1/32; destination 1.2.3.4/32; } then { discard; } }\n";
    sleep 10;
}

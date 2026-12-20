# A failed name lookup is a lost Measurement

A ping Probe resolves its target name asynchronously before every ping and counts a failed lookup as a lost Measurement; the log tells the two causes apart. The lookup and the ping share the Probe's timeout, so a lookup that outlasts it is lost too, and a Measurement never takes longer than the timeout. A user who configures a name is measuring whether that name is reachable, and a target that changes IP address is followed. A user who wants to measure ICMP alone configures an IP address. Resolving ourselves also keeps icmplib from doing a blocking lookup on the event loop.

## Considered Options

- Resolve once at startup and reuse the address: hides DNS outages from the Probe, but misses address changes.
- Treat a failed lookup as "no Measurement": loss statistics would then silently exclude DNS outages.

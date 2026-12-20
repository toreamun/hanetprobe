# hanetprobe

A network uptime monitor that measures reachability of network targets and reports the results to Home Assistant over MQTT.

## Language

**Service**:
One running hanetprobe with its **Probes** and **Compound probes**, shown in Home Assistant as one device.
_Avoid_: Instance, app, device

**Probe**:
A repeating check of one network target (by DNS query or ICMP ping) that produces a **Measurement** at each interval.
_Avoid_: Check, monitor, test

**Measurement**:
The result of one attempt by a **Probe**: either a round-trip time, or lost when the target's name could not be resolved or no reply arrived within the timeout.
_Avoid_: Sample, result, ping

**Compound probe**:
A connectivity state derived from several **Probes**: disconnected when the latest **Measurement** of every one of its **Probes** was lost, otherwise connected. It has no state until each of its **Probes** has made a **Measurement**.
_Avoid_: All-down, all connected, composite

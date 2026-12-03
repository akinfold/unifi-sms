"""Read LTE interface counters and the serving cell's signal metrics."""

import re


TRAFFIC_COMMAND = """
set -- /sys/class/usbmisc/cdc-wdm0/device/net/*
[ "$#" -eq 1 ] && [ -d "$1" ] || exit 1
interface=$1
[ "$(basename "$(readlink "$interface/device/driver")")" = qmi_wwan ] || exit 1
uname -rm || exit 1
cat /proc/sys/kernel/random/boot_id "$interface/ifindex" \\
    "$interface/statistics/rx_bytes" "$interface/statistics/tx_bytes"
"""
_COUNTERS = re.compile(
    rb"([^ \n]+) ([^ \n]+)\n"
    rb"([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\n"
    rb"([1-9][0-9]{0,9})\n([0-9]{1,19})\n([0-9]{1,19})\n?"
)
_SYSTEM_MODE = re.compile(r"^System mode:\s+(\S+)")
_PACKET_STATE = re.compile(r"(?:^|\s)PS state:\s+(\S+)")
_METRIC = re.compile(
    r"(?:^|\t+| {2,})(RSRP \(dBm\)|RSRQ \(dB\)|SINR \(dB\)):\s*"
    r"([+-]?\d+(?:\.\d+)?)(?=\s|$)"
)
_METRIC_RANGES = {"rsrp": (-160, -30), "rsrq": (-40, 0), "sinr": (-30, 50)}


def parse_traffic_counters(raw: bytes) -> tuple[str, int, int] | None:
    match = _COUNTERS.fullmatch(raw)
    if match is None:
        return None
    kernel, machine, boot_id, interface_index, rx, tx = match.groups()
    # Linux 4.4 usbnet uses unsigned long for the byte counters on MIPS.
    bits = 32 if machine == b"mips" and kernel.startswith(b"4.4.") else 64
    rx_bytes, tx_bytes = int(rx), int(tx)
    if max(rx_bytes, tx_bytes) >= 1 << min(bits, 63):
        return None
    source_id = f"{boot_id.decode('ascii')}:{interface_index.decode('ascii')}:{bits}"
    return source_id, rx_bytes, tx_bytes


def parse_signal_quality(lines: list[str]) -> dict[str, float]:
    modes = {match[1] for line in lines if (match := _SYSTEM_MODE.search(line))}
    states = {match[1] for line in lines if (match := _PACKET_STATE.search(line))}
    if modes != {"LTE"} or states != {"Attached"}:
        return {}

    values = {}
    for line in lines:
        if line.startswith(("PCC RxD ", "SCC ", "RxD ")):
            continue
        for field, raw_value in _METRIC.findall(line):
            metric = field.partition(" ")[0].lower()
            value = float(raw_value)
            minimum, maximum = _METRIC_RANGES[metric]
            if minimum <= value <= maximum:
                values.setdefault(metric, set()).add(value)
    return {metric: readings.pop() for metric, readings in values.items() if len(readings) == 1}

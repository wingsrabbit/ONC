"""主机资源采集（psutil）。绝不抛异常，出错的字段填 None。"""

import os
import time

import psutil


_SYS_CLASS_NET = "/sys/class/net"
_last_reported_net_interfaces = None


def _up_hardware_interface_names(counters, stats, sys_class_net=_SYS_CLASS_NET):
    """Return UP interfaces backed by a kernel device.

    Linux exposes hardware-backed NICs at ``/sys/class/net/<name>/device``.
    This includes bare-metal NICs and a VM guest's device NIC (for example
    virtio), while excluding software-only bridge, bond master, TAP, veth,
    Docker, loopback and tunnel interfaces.  Physical members of a bridge or
    bond still have a device entry and are therefore counted exactly once.
    """
    names = []
    for name in counters:
        stat = stats.get(name)
        device = os.path.join(sys_class_net, name, "device")
        if stat is not None and stat.isup and os.path.exists(device):
            names.append(name)
    return tuple(sorted(names))


def _network_snapshot(sys_class_net=_SYS_CLASS_NET):
    """Read per-interface counters for all currently UP hardware NICs."""
    # Raw counters let us detect an interface reset and fail closed for that
    # sample instead of having psutil smooth the rollback via nowrap caching.
    counters = psutil.net_io_counters(pernic=True, nowrap=False) or {}
    stats = psutil.net_if_stats() or {}
    names = _up_hardware_interface_names(counters, stats, sys_class_net)
    return {name: counters[name] for name in names}


def _network_rate_from_snapshots(before, after, dt):
    """Calculate aggregate MiB/s when the hardware interface set is stable.

    Hotplug/state changes and counter rollback make a sample ambiguous.
    Returning no data is safer than publishing a partial or negative rate.
    """
    before_names = set(before)
    after_names = set(after)
    names = tuple(sorted(after_names))
    if dt <= 0 or not names or before_names != after_names:
        return None, None, names

    recv_delta = 0
    sent_delta = 0
    for name in names:
        recv = after[name].bytes_recv - before[name].bytes_recv
        sent = after[name].bytes_sent - before[name].bytes_sent
        if recv < 0 or sent < 0:
            return None, None, names
        recv_delta += recv
        sent_delta += sent

    mib = 1024 * 1024
    return recv_delta / dt / mib, sent_delta / dt / mib, names


def _report_network_interfaces(names):
    """Log the selected interface set only when it changes."""
    global _last_reported_net_interfaces
    if names == _last_reported_net_interfaces:
        return
    _last_reported_net_interfaces = names
    if names:
        print(f"[resources] network interfaces: {', '.join(names)}")
    else:
        print("[resources] network warning: no UP hardware-backed interfaces; rate unavailable")


def _collect_network_rate(sample_seconds=1, sys_class_net=_SYS_CLASS_NET):
    """Sample aggregate RX/TX over UP hardware-backed NICs only."""
    before = _network_snapshot(sys_class_net)
    t1 = time.perf_counter()
    time.sleep(sample_seconds)
    after = _network_snapshot(sys_class_net)
    t2 = time.perf_counter()
    interfaces_changed = set(before) != set(after)
    net_in, net_out, names = _network_rate_from_snapshots(before, after, t2 - t1)
    _report_network_interfaces(names)
    if interfaces_changed:
        print("[resources] network warning: interface set changed during sampling; rate unavailable")
    elif names and net_in is None:
        print("[resources] network warning: interface counters changed during sampling; rate unavailable")
    return net_in, net_out


def collect() -> dict:
    """采集一次主机资源快照。

    返回 dict:
      cpu          CPU 使用率 %（约 0.5s 采样窗口）
      mem          内存使用率 %
      disk         根分区 "/" 使用率 %
      load         1 分钟平均负载
      net_in       入向速率 MiB/s（采样约 1s；前端换算为 SI bit rate）
      net_out      出向速率 MiB/s
      uptime_days  开机天数（自 psutil.boot_time()）
    """
    result = {
        "cpu": None,
        "mem": None,
        "disk": None,
        "load": None,
        "net_in": None,
        "net_out": None,
        "uptime_days": None,
    }

    # CPU：阻塞约 0.5s 取这段时间内的平均使用率
    try:
        result["cpu"] = psutil.cpu_percent(interval=0.5)
    except Exception as e:
        print(f"[resources] cpu error: {e}")

    # 内存使用率
    try:
        result["mem"] = psutil.virtual_memory().percent
    except Exception as e:
        print(f"[resources] mem error: {e}")

    # 根分区磁盘使用率
    try:
        result["disk"] = psutil.disk_usage("/").percent
    except Exception as e:
        print(f"[resources] disk error: {e}")

    # 1 分钟平均负载
    try:
        result["load"] = os.getloadavg()[0]
    except Exception as e:
        print(f"[resources] load error: {e}")

    # 网络速率：仅聚合 UP 的硬件设备网卡，避免 bridge/TAP/veth 等重复计数。
    try:
        result["net_in"], result["net_out"] = _collect_network_rate()
    except Exception as e:
        print(f"[resources] net error: {e}")

    # 开机天数
    try:
        uptime_seconds = time.time() - psutil.boot_time()
        result["uptime_days"] = uptime_seconds / 86400
    except Exception as e:
        print(f"[resources] uptime error: {e}")

    return result


if __name__ == "__main__":
    print(collect())

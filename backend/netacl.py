"""Network ACL helpers for agent ingress allowlists."""
import ipaddress
import re


def split_cidr_values(raw):
    if raw is None:
        return []
    return [v for v in re.split(r"[\s,]+", str(raw).strip()) if v]


def normalize_agent_allowed_cidrs(raw, required=False):
    """Validate and normalize a comma/newline separated IP/CIDR list.

    Single IPs are normalized to /32 or /128 so Caddy can consume one
    canonical list for its remote_ip matcher.
    """
    values = split_cidr_values(raw)
    if required and not values:
        raise ValueError("允许上报来源 IP/CIDR 必填")

    out = []
    seen = set()
    invalid = []
    for value in values:
        try:
            cidr = str(ipaddress.ip_network(value, strict=False))
        except ValueError:
            invalid.append(value)
            continue
        if cidr not in seen:
            seen.add(cidr)
            out.append(cidr)

    if invalid:
        raise ValueError("允许上报来源 IP/CIDR 格式错误: " + ", ".join(invalid))
    return "\n".join(out)


def cidr_list(raw):
    normalized = normalize_agent_allowed_cidrs(raw, required=False)
    return normalized.splitlines() if normalized else []


def merge_cidr_lists(*items):
    out = []
    seen = set()
    for item in items:
        for cidr in cidr_list(item):
            if cidr not in seen:
                seen.add(cidr)
                out.append(cidr)
    return out


def public_ip_matches_allowed(public_ip, allowed_cidrs):
    """Return True/False when both values are present, otherwise None."""
    if not public_ip or not split_cidr_values(allowed_cidrs):
        return None
    try:
        ip = ipaddress.ip_address(str(public_ip).strip())
    except ValueError:
        return False
    for cidr in cidr_list(allowed_cidrs):
        if ip in ipaddress.ip_network(cidr, strict=False):
            return True
    return False

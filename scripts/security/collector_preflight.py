"""Read effective cgroup filters before running the nonprivileged collector."""

import ipaddress
import json
import os
import subprocess
import sys
from pathlib import Path

POLICY = json.loads(Path(__file__).with_name("collector-policy.json").read_bytes())


class IsolationError(ValueError):
    pass


def require(condition, code="policy_check"):
    if not condition:
        raise IsolationError(code)


def command(*args):
    env = {
        "PATH": os.environ["PATH"], "HOME": "/var/empty", "XDG_CONFIG_HOME": "/var/empty",
        "NIX_USER_CONF_FILES": "/dev/null", "LANG": "C",
    }
    return subprocess.check_output(args, text=True, stderr=subprocess.DEVNULL, env=env).strip()


def networks(value):
    return {str(ipaddress.ip_network(token)) for token in value.split()}


def check(config, read=command):
    for unit in ("system.slice", "-.slice", "nixos-security-scan.service", "nix-daemon.service"):
        require(not read("systemctl", "show", "--property=IPAddressAllow", "--value", "--", unit), "allow_override")
    for unit in ("nixos-security-scan.service", "nix-daemon.service"):
        group = read("systemctl", "show", "--property=ControlGroup", "--value", "--", unit)
        require(group == "/system.slice/" + unit, "unexpected_cgroup")
        actual = read("systemctl", "show", "--property=IPAddressDeny", "--value", "--", unit)
        require(networks(actual) == set(POLICY["deniedNetworks"]), "address_policy")
        interfaces = read("systemctl", "show", "--property=RestrictNetworkInterfaces", "--value", "--", unit)
        require(set(interfaces.split()) == set(config["allowedInterfaces"]), "interface_policy")
        programs = json.loads(read("bpftool", "-j", "cgroup", "show", "/sys/fs/cgroup" + group, "effective"))
        require(isinstance(programs, list))
        aliases = {
            "ingress": "ingress", "egress": "egress",
            "cgroup_inet_ingress": "ingress", "cgroup_inet_egress": "egress",
        }
        require({"ingress", "egress"} <= {aliases.get(p["attach_type"]) for p in programs}, "filters_missing")
    user = read("id", "-nG", "nixos-security").split()
    require(set(user) == {"nixos-security"}, "unexpected_groups")
    require(read("id", "-u", "nixos-security") != "0")
    trusted = read("nix", "config", "show", "trusted-users").split()
    require(not {"*", "nixos-security", "@nixos-security"}.intersection(trusted))
    require(read("nix", "config", "show", "sandbox") == "true")
    for binding in read("nix", "config", "show", "sandbox-paths").split():
        source = Path(binding.split("=", 1)[-1].removesuffix("?"))
        require(source.is_relative_to("/nix/store") and ".." not in source.parts,
                "host_sandbox_path")
    require(not read("nix", "config", "show", "post-build-hook"))


def main():
    try:
        require(os.geteuid() == 0)
        config_path = Path(sys.argv[1])
        require(config_path.resolve().is_relative_to("/nix/store"))
        check(json.loads(config_path.read_bytes()))
        print("Collector cgroup filters present; packet-level qualification remains required.")
        return 0
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        code = str(error) if isinstance(error, IsolationError) else type(error).__name__
        print("Collector isolation preflight failed: " + code, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

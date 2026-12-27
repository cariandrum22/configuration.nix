{ pkgs }:
let
  inherit (pkgs) lib;
  admission =
    settings:
    (import (pkgs.path + "/nixos/lib/eval-config.nix") {
      inherit (pkgs.stdenv.hostPlatform) system;
      modules = [
        ../modules/services/security-collection.nix
        {
          nixpkgs.pkgs = pkgs;
          nix.settings = settings;
          modules.services.securityCollection = {
            enable = true;
            allowedInterfaces = [
              "lo"
              "eth1"
            ];
            verifierPackage = pkgs.emptyDirectory;
          };
        }
      ];
    }).config;
  explicitUsers = [
    "fixture-user"
    "nixos-security"
  ];
  explicitGroup = [
    "fixture-user"
    "@nixos-security"
  ];
  peers = [
    [
      "169.254.169.254"
      18082
    ]
    [
      "fd00:ec2::254"
      18083
    ]
    [
      "10.254.254.1"
      18080
    ]
    [
      "198.18.0.2"
      18081
    ]
  ];
  blocked = ''
    import socket
    for host, port in ${builtins.toJSON peers}:
        try:
            connection = socket.create_connection((host, port), timeout=2)
        except OSError:
            continue
        connection.close()
        raise SystemExit("Forbidden peer reachable")
  '';
  buildProbe = pkgs.writeText "collector-egress-runtime.nix" ''
    builtins.derivation {
      name = "collector-egress-runtime-fixture";
      system = "x86_64-linux";
      builder = builtins.storePath "${pkgs.python3}/bin/python3";
      args = [ "-I" "-c" ${
        builtins.toJSON (
          blocked
          + ''
            import os
            open(os.environ["out"], "w").write("blocked")
          ''
        )
      } ];
      outputHashAlgo = "sha256";
      outputHashMode = "flat";
      outputHash = "${builtins.hashString "sha256" "blocked"}";
    }
  '';
  loopback = ''
    import socket, threading
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    def serve():
        peer, _ = listener.accept()
        peer.sendall(b"fixture")
        peer.close()
    threading.Thread(target=serve).start()
    with socket.create_connection(listener.getsockname()) as peer:
        assert peer.recv(7) == b"fixture"
  '';
  probe = pkgs.writeShellScript "collector-isolation-probe" ''
    exec ${pkgs.python3}/bin/python3 -I -c ${
      lib.escapeShellArg (
        blocked
        + ''
          import os, subprocess
          assert os.getuid() != 0
          import json
          assert json.loads(subprocess.check_output(["${pkgs.nix}/bin/nix", "store", "info", "--json"]))["trusted"] is False
          status = open("/proc/self/status").read()
          assert int(status.split("CapEff:")[1].splitlines()[0].strip(), 16) == 0
          for path in ("/root/fixture", "/run/secrets/fixture"):
              try:
                  open(path).read()
              except OSError:
                  continue
              raise SystemExit("Forbidden file readable")
          subprocess.run([
              "${pkgs.util-linux}/bin/unshare", "-Urn", "--",
              "${pkgs.runtimeShell}", "-c",
              ${builtins.toJSON "${pkgs.iproute2}/bin/ip link set lo up && ${pkgs.python3}/bin/python3 -I -c ${lib.escapeShellArg loopback}"}
          ], check=True)
          subprocess.run(["${pkgs.nix}/bin/nix-build", "--no-out-link", "--no-substitute", "${buildProbe}"], check=True)
          open("/var/lib/nixos-security/isolation-ok", "w").write("fixture")
        ''
      )
    }
  '';
in
assert (admission { }).nix.settings.allowed-users == [ "*" ];
assert (admission { allowed-users = explicitUsers; }).nix.settings.allowed-users == explicitUsers;
assert (admission { allowed-users = explicitGroup; }).nix.settings.allowed-users == explicitGroup;
assert lib.any (
  a: lib.hasPrefix "Security collection requires an allowed collector user" a.message && !a.assertion
) (admission { allowed-users = [ "fixture-user" ]; }).assertions;
pkgs.testers.runNixOSTest {
  name = "security-collector-isolation";
  nodes.machine = {
    imports = [ ../modules/services/security-collection.nix ];
    virtualisation.memorySize = 2048;
    users.users.fixture-user.isNormalUser = true;
    nix.settings = {
      experimental-features = [
        "nix-command"
        "flakes"
      ];
      trusted-users = [ "root" ];
    };
    modules.services.securityCollection = {
      enable = true;
      allowedInterfaces = [
        "lo"
        "eth1"
      ];
      verifierPackage = pkgs.emptyDirectory;
    };
    environment.systemPackages = [
      pkgs.python3
      pkgs.curl
      pkgs.iproute2
    ];
    systemd.services.nixos-security-scan.serviceConfig.ExecStart = lib.mkForce probe;
    system.stateVersion = "26.11";
  };
  testScript = ''
    import json
    start_all()
    machine.wait_for_unit("multi-user.target")
    assert json.loads(machine.succeed("${pkgs.util-linux}/bin/runuser -u fixture-user -- nix store info --json"))["trusted"] is False
    machine.succeed("mkdir -p /run/secrets; echo fixture > /root/fixture; echo fixture > /run/secrets/fixture; chmod 444 /root/fixture /run/secrets/fixture")
    machine.succeed("ip address add 10.254.254.1/32 dev lo")
    machine.succeed("ip address add 169.254.169.254/32 dev lo", "ip -6 address add fd00:ec2::254/128 dev lo")
    machine.succeed("systemd-run --unit=fixture-imds4 python3 -m http.server 18082 --bind 169.254.169.254 --directory=${pkgs.emptyDirectory}")
    machine.succeed("systemd-run --unit=fixture-imds6 python3 -m http.server 18083 --bind fd00:ec2::254 --directory=${pkgs.emptyDirectory}")
    machine.succeed("systemd-run --unit=fixture-private-http python3 -m http.server 18080 --bind 10.254.254.1 --directory=${pkgs.emptyDirectory}")
    machine.succeed("ip netns add fixture-vpn; ip link add fixturevpn type veth peer name peer; ip link set peer netns fixture-vpn; ip address add 198.18.0.1/24 dev fixturevpn; ip link set fixturevpn up")
    machine.succeed("ip -n fixture-vpn address add 198.18.0.2/24 dev peer; ip -n fixture-vpn link set peer up; ip -n fixture-vpn link set lo up")
    machine.succeed("systemd-run --unit=fixture-vpn-http --property=NetworkNamespacePath=/run/netns/fixture-vpn python3 -m http.server 18081 --bind 198.18.0.2 --directory=${pkgs.emptyDirectory}")
    machine.wait_until_succeeds("curl --max-time 2 --fail http://10.254.254.1:18080/ >/dev/null")
    machine.wait_until_succeeds("curl --max-time 2 --fail http://198.18.0.2:18081/ >/dev/null")
    machine.wait_until_succeeds("curl --max-time 2 --fail http://169.254.169.254:18082/ >/dev/null")
    machine.wait_until_succeeds("curl --max-time 2 --fail 'http://[fd00:ec2::254]:18083/' >/dev/null")
    print(machine.succeed("systemctl show nix-daemon.service -p RestrictNetworkInterfaces -p IPAddressDeny -p IPAddressAllow"))
    machine.succeed("systemctl start nixos-security-scan.service", timeout=120)
    machine.succeed("test -f /var/lib/nixos-security/isolation-ok")
    machine.succeed("curl --max-time 2 --fail http://198.18.0.2:18081/ >/dev/null")
    machine.fail("systemctl is-enabled nixos-security-scan.timer")
  '';
}

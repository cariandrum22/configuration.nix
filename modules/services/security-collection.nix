{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.modules.services.securityCollection;
  policy = builtins.fromJSON (builtins.readFile ../../scripts/security/collector-policy.json);
  verifier = import ../../scripts/security/verifier.nix { inherit pkgs; };
  runner = pkgs.runCommand "nixos-security-collector" { } ''
    mkdir -p $out
    cp ${../../scripts/security/daily.py} $out/daily.py
    cp ${../../scripts/security/provenance.py} $out/provenance.py
    cp ${../../scripts/security/collector_preflight.py} $out/collector_preflight.py
    cp ${../../scripts/security/collector-policy.json} $out/collector-policy.json
  '';
  settings = pkgs.writeText "nixos-security-collector.json" (
    builtins.toJSON {
      state = "/var/lib/nixos-security";
      repository = "cariandrum22/configuration.nix";
      verifier = toString cfg.verifierPackage;
      inherit (cfg)
        verifierRevision
        allowedInterfaces
        bootDelaySeconds
        minFreeGiB
        keepSnapshots
        staleHours
        ;
    }
  );
  path = lib.makeBinPath [
    pkgs.python3
    pkgs.gitMinimal
    pkgs.curl
    config.nix.package
    pkgs.iproute2
    pkgs.util-linux
    pkgs.coreutils
    pkgs.systemd
    pkgs.bpftools
  ];
  command =
    action:
    pkgs.writeShellScript "nixos-security-${action}" ''
      exec ${pkgs.coreutils}/bin/env -i \
        PATH=${path} HOME=/var/lib/nixos-security \
        XDG_CONFIG_HOME=/var/lib/nixos-security/config \
        XDG_CACHE_HOME=/var/lib/nixos-security/cache \
        LC_ALL=C.UTF-8 TZ=UTC TMPDIR=/tmp \
        GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_TERMINAL_PROMPT=0 \
        GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=safe.directory \
        GIT_CONFIG_VALUE_0=${cfg.verifierPackage} \
        NIX_CONFIG='experimental-features = nix-command flakes
      accept-flake-config = false
      max-jobs = 1
      cores = 2' \
        ${pkgs.python3}/bin/python3 -I -B ${runner}/daily.py ${action} --config ${settings} "$@"
    '';
  network = {
    IPAddressDeny = policy.deniedNetworks;
    RestrictNetworkInterfaces = cfg.allowedInterfaces;
    BindReadOnlyPaths = [ "${resolver}:/etc/resolv.conf" ];
  };
  resolver = pkgs.writeText "security-collector-resolv.conf" ''
    nameserver 1.1.1.1
    nameserver 9.9.9.9
    options timeout:3 attempts:2
  '';
in
{
  options.modules.services.securityCollection = {
    enable = lib.mkEnableOption "private collection with shared Nix daemon network restrictions";
    timer.enable = lib.mkEnableOption "daily scheduling after isolation qualification";
    allowedInterfaces = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = "Explicit public uplink interfaces plus lo. VPN interfaces must be omitted.";
    };
    verifierPackage = lib.mkOption {
      type = lib.types.package;
      default = verifier;
      description = "Immutable reviewed source package, pinned independently of the target main.";
    };
    verifierRevision = lib.mkOption {
      type = lib.types.strMatching "[0-9a-f]{40}";
      default = cfg.verifierPackage.revision or verifier.revision;
      description = "Expected source revision, defaulting to the selected verifier package's pin.";
    };
    calendar = lib.mkOption {
      type = lib.types.str;
      default = "*-*-* 03:00:00";
      description = "Daily calendar in the system timezone.";
    };
    bootDelaySeconds = lib.mkOption {
      type = lib.types.ints.positive;
      default = 900;
      description = "Minimum host uptime before any collection, including persistent catch-up.";
    };
    minFreeGiB = lib.mkOption {
      type = lib.types.ints.positive;
      default = 64;
      description = "Required free space on both state and Nix store filesystems.";
    };
    keepSnapshots = lib.mkOption {
      type = lib.types.ints.between 2 100;
      default = 2;
      description = "Completed unpinned database generations retained. Evidence JSON is never pruned.";
    };
    staleHours = lib.mkOption {
      type = lib.types.ints.positive;
      default = 36;
      description = "Age at which the last completed collection is visibly stale.";
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = builtins.length cfg.allowedInterfaces >= 2 && lib.elem "lo" cfg.allowedInterfaces;
        message = "Security collection requires lo and an explicit public uplink; omit VPN interfaces.";
      }
      {
        assertion = lib.all (x: builtins.match "[A-Za-z0-9_.:-]{1,15}" x != null) cfg.allowedInterfaces;
        message = "Security collector interfaces must be literal interface names.";
      }
      {
        assertion = lib.any (x: lib.elem x config.nix.settings.allowed-users) [
          "*"
          "nixos-security"
          "@nixos-security"
        ];
        message = "Security collection requires an allowed collector user; explicitly admit nixos-security when allowed-users is restricted.";
      }
      {
        assertion =
          !lib.any (
            x:
            lib.elem x [
              "*"
              "nixos-security"
              "@nixos-security"
            ]
          ) config.nix.settings.trusted-users;
        message = "The collector must not be a trusted Nix user.";
      }
      {
        assertion = (config.nix.settings.extra-sandbox-paths or [ ]) == [ ];
        message = "Review extra sandbox paths before enabling security collection.";
      }
      {
        assertion = (config.nix.settings.post-build-hook or "") == "";
        message = "The collector requires a shared Nix daemon without an upload hook.";
      }
      {
        assertion = pkgs.stdenv.hostPlatform.system == "x86_64-linux";
        message = "The pinned scanner tools require x86_64 Linux.";
      }
    ];
    users.groups.nixos-security = { };
    users.users.nixos-security = {
      isSystemUser = true;
      group = "nixos-security";
      home = "/var/lib/nixos-security";
      extraGroups = [ ];
    };
    nix.settings = {
      sandbox = true;
      experimental-features = lib.mkAfter [
        "nix-command"
        "flakes"
      ];
    };

    # The daemon and its builders are outside the collector cgroup.
    systemd = {
      services = {
        nix-daemon.serviceConfig = network;
        nixos-security-scan = {
          description = "Collect private NixOS repository vulnerability observations";
          wants = [ "network-online.target" ];
          requires = [ "nix-daemon.service" ];
          after = [
            "network-online.target"
            "nix-daemon.service"
          ];
          path = [
            pkgs.systemd
            pkgs.bpftools
            config.nix.package
            pkgs.coreutils
          ];
          serviceConfig = network // {
            Type = "oneshot";
            User = "nixos-security";
            Group = "nixos-security";
            StateDirectory = "nixos-security";
            StateDirectoryMode = "0700";
            UMask = "0077";
            ExecStartPre = "+${pkgs.python3}/bin/python3 -I -B ${runner}/collector_preflight.py ${settings}";
            ExecStart = command "collect";
            SuccessExitStatus = "3";
            TimeoutStartSec = "6h";
            TimeoutStopSec = "2min";
            ProtectHome = true;
            ProtectSystem = "strict";
            PrivateTmp = true;
            PrivateDevices = true;
            NoNewPrivileges = true;
            CapabilityBoundingSet = [ "CAP_NET_ADMIN" ];
            RestrictNamespaces = [
              "user"
              "net"
            ];
            RestrictAddressFamilies = [
              "AF_UNIX"
              "AF_INET"
              "AF_INET6"
              "AF_NETLINK"
            ];
            ProtectKernelTunables = true;
            ProtectKernelModules = true;
            ProtectControlGroups = true;
            InaccessiblePaths = [
              "-/run/secrets"
              "-/var/lib/sops-nix"
              "-/var/lib/nixos-security-review"
            ];
            MemoryMax = "8G";
            Nice = 10;
            CPUWeight = 10;
            IOWeight = 10;
          };
        };
      };
      timers.nixos-security-scan = lib.mkIf cfg.timer.enable {
        wantedBy = [ "timers.target" ];
        timerConfig = {
          OnCalendar = cfg.calendar;
          Persistent = true;
          RandomizedDelaySec = "30min";
        };
      };
    };
    environment.systemPackages = [
      (pkgs.writeShellScriptBin "nixos-security-status" ''
        exec ${command "status"} "$@"
      '')
    ];
  };
}

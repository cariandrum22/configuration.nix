# Base configuration for all hosts
# This module contains settings common to all machines
{
  config,
  lib,
  pkgs,
  inputs,
  hostName,
  hostType ? "physical",
  hostRoles ? [ ],
  ...
}:

let
  # Linux 7.4 removed snd_card_free_on_error. Drop this backport after NixOS/nixpkgs#606604.
  xoneCompat = final: prev: {
    xone =
      if prev.xone.version == "0.5.8" && final.kernel.kernelAtLeast "7.4" then
        prev.xone.overrideAttrs (old: {
          patches = (old.patches or [ ]) ++ [
            (pkgs.fetchpatch {
              name = "xone-linux-7.4.patch";
              url = "https://github.com/dlundqvist/xone/commit/5c25ad899d239549cbcecb2569425faf9d84a5e1.patch";
              hash = "sha256-7GOOeDZ1pHhiHT5ufAhUtjuQfnA9V9H1z3TSgYUeCIk=";
            })
          ];
        })
      else
        prev.xone;
  };
in
{
  imports = [
    ../system/nix.nix
    ../services/ssh.nix
    ../services/security-collection.nix
    ../profiles/japanese.nix
  ];

  # Host identification
  networking.hostName = hostName;

  # WSL uses the kernel supplied by Windows.
  boot.kernelPackages = lib.mkIf (hostType != "wsl") (
    lib.mkDefault (pkgs.unstable.linuxPackages_latest.extend xoneCompat)
  );

  # Base modules configuration
  modules = {
    system.nix = {
      enable = true;
      trustedUsers = [
        "root"
        "claude"
      ];
      maxJobs = lib.mkDefault 4; # Can be overridden per host
      allowUnfree = true;
    };

    services.ssh = {
      enable = true;
      extraConfig = ''
        StreamLocalBindUnlink yes
        UseDNS no
      '';
    };

    profiles.japanese = {
      enable = true;
      defaultLocale = "en_US.UTF-8";
      timezone = "Asia/Tokyo";
    };
  };

  # Unstable overlay (common to all hosts)
  nixpkgs.overlays = [
    (_final: _prev: {
      unstable = import inputs.nixpkgs-unstable {
        inherit (pkgs.stdenv.hostPlatform) system;
        inherit (config.nixpkgs) config;
      };
    })
  ];

  # Base system packages common to all hosts
  environment.systemPackages = with pkgs; [
    # NixOS specific
    home-manager

    # System monitoring
    lm_sensors
    pciutils

    # File management
    p7zip
    unzip

    # System utilities
    dool
    file
    htop
    tree

    # Terminal multiplexers
    tmux
    screen

    # Shells
    elvish

    # Network utilities
    wget
    curl
    nettools
  ];

  # System state version
  system.stateVersion = "26.11";
}

# Build the upstream helper directly. Never evaluate a host or read a SOPS manifest here.
let
  lock = builtins.fromJSON (builtins.readFile ../../flake.lock);
  inputs = lock.nodes.${lock.root}.inputs;
  source =
    expectedOwner: expectedRepo: node:
    let
      inherit (node) locked;
    in
    assert locked.type == "github";
    assert locked.owner == expectedOwner && locked.repo == expectedRepo;
    assert builtins.match "[0-9a-f]{40}" locked.rev != null;
    assert builtins.match "sha256-[a-zA-Z0-9+/]{43}=" locked.narHash != null;
    builtins.fetchTree {
      inherit (locked)
        type
        owner
        repo
        rev
        narHash
        ;
    };
  nixpkgs = lock.nodes.${inputs.nixpkgs};
  sops = lock.nodes.${inputs.sops-nix};
  pkgs = import (source "NixOS" "nixpkgs" nixpkgs) {
    system = "x86_64-linux";
    config = { };
    overlays = [ ];
  };
in
assert sops.inputs.nixpkgs == [ "nixpkgs" ];
(import (source "Mic92" "sops-nix" sops) { inherit pkgs; }).sops-install-secrets

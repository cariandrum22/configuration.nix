{ pkgs }:
let
  matches = import ../scripts/security/verifier-revision.nix;
  revision = builtins.concatStringsSep "" (builtins.genList (_: "a") 40);
  other = builtins.concatStringsSep "" (builtins.genList (_: "b") 40);
  package = pkgs.runCommand "verifier-fixture" { passthru = { inherit revision; }; } "touch $out";
  evaluate =
    settings:
    (import (pkgs.path + "/nixos/lib/eval-config.nix") {
      inherit (pkgs.stdenv.hostPlatform) system;
      modules = [
        ../modules/services/security-collection.nix
        {
          nixpkgs.pkgs = pkgs;
          modules.services.securityCollection = settings;
        }
      ];
    }).config.modules.services.securityCollection;
  selected = evaluate { verifierPackage = package; };
  explicit = evaluate {
    verifierPackage = pkgs.emptyDirectory;
    verifierRevision = other;
  };
  mismatched = evaluate {
    verifierPackage = package;
    verifierRevision = other;
  };
in
assert selected.verifierRevision == revision && matches selected;
assert explicit.verifierRevision == other && matches explicit;
assert !(matches mismatched);
true

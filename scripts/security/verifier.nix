{ pkgs }:
let
  # Keep Git metadata serialization independent of later system lock updates.
  builderPkgs =
    import
      (builtins.fetchTree {
        type = "github";
        owner = "NixOS";
        repo = "nixpkgs";
        rev = "6aa7b2cef3e53e8098d6f01a7dc8f54b350f4957";
        narHash = "sha256-HyxoX4B6qSi9OVwY6Pu7vbnonVWqjkEUvfUGelIZ3W8=";
      })
      {
        inherit (pkgs.stdenv.hostPlatform) system;
        config = { };
        overlays = [ ];
      };
  source = builderPkgs.fetchgit {
    url = "https://github.com/cariandrum22/configuration.nix.git";
    rev = "75a72f54ade42d6b1252b5cbe0d624b40afdffb5";
    hash = "sha256-UBPwaVdEtnET3H+PM7Ev2qBWpl6OIlI8kppSJ+0n5jw=";
    leaveDotGit = true;
  };
in
builderPkgs.runCommand "nixos-security-verifier-75a72f5"
  { nativeBuildInputs = [ builderPkgs.gitMinimal ]; }
  ''
    cp -r ${source} $out
    chmod -R u+w $out/.git
    # fetchgit removes the index. Restore it without embedding filesystem stat data.
    git -C $out read-tree HEAD
  ''

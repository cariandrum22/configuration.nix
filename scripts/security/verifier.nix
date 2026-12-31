{ pkgs }:
let
  pin = builtins.fromJSON (builtins.readFile ./verifier-source.json);
  source = builtins.fetchTree {
    type = "github";
    owner = "cariandrum22";
    repo = "configuration.nix";
    rev = pin.revision;
    inherit (pin) narHash;
  };
in
pkgs.runCommand "nixos-security-verifier-${builtins.substring 0 7 pin.revision}"
  {
    nativeBuildInputs = [ pkgs.python3 ];
    passthru = {
      inherit (pin) revision;
      sourceNarHash = pin.narHash;
    };
  }
  ''
    mkdir -p $out/scripts
    cp -r ${source}/scripts/security $out/scripts/security
    ${pkgs.python3}/bin/python3 -I -B ${source}/scripts/security/provenance.py \
      "$out" ${pkgs.lib.escapeShellArg pin.revision} ${pkgs.lib.escapeShellArg pin.narHash}
  ''

# Keep the scanners independent of the system revision under test.
let
  source = {
    type = "github";
    owner = "NixOS";
    repo = "nixpkgs";
    rev = "a349d4b3ce421fa2a68b233bf13609665ebf0884";
    narHash = "sha256-CiN1yJeCXmymj87irCF6TEvUCqZU7dRwN0C91bQ5t/Y=";
  };
  pkgs = import (builtins.fetchTree source) {
    system = "x86_64-linux";
    config = { };
    overlays = [ ];
  };
in
{
  inherit source;
  smoke = pkgs.hello;
  packages = {
    inherit (pkgs)
      grype
      sbomnix
      vulnix
      ;
  };
}
